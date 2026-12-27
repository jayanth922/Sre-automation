"""A hypothesis the reflector cannot source is one nobody can check.

The 2026-09-22 ``inventory_slow_queries`` trial returned five causal links and
an empty ``evidence`` list. That cost two structured criteria at once:
``evidence_support`` reads the list directly, and ``temporal_reasoning`` is
derived from the entries carrying ``observed_at``. The same analysis answered
``fault_mode`` as "injected_query_latency_runtime_config" -- the right
mechanism under a name the closed taxonomy does not contain -- and FAILed
``diagnosis`` for it while naming exactly the right service.

So two contracts are held here: the reflector is *offered* the vocabulary it
is graded against, and it is asked again when it hands back a hypothesis with
no sources behind it.
"""

import asyncio

import pytest

from sre_agent import graph_builder, model_router
from sre_agent.agent_state import (
    AFFECTED_SERVICE_RULE,
    FAULT_MODE_CHOICE_RULE,
    HARMLESS_SIGNAL_RULE,
    FAULT_MODES,
    ReflectorAnalysis,
)

SOURCED = [
    {
        "source": "prometheus",
        "reference": "histogram_quantile(0.90, sum by (le) (rate(...)))",
        "claim": "db p90 peaked at 1.591s",
        "observed_at": "2026-09-22T22:10:45+00:00",
    },
    {
        "source": "loki",
        "reference": '{job="inventory-service"} |= "Slow DB query"',
        "claim": "delay_seconds=2.35 on list_all_items",
        "observed_at": "2026-09-22T22:09:41+00:00",
    },
]


def _analysis(*, evidence=None, hypothesis="inventory-service queries are slow"):
    return ReflectorAnalysis(
        hypothesis=hypothesis,
        affected_service="inventory-service",
        fault_mode="slow_query",
        confidence=0.62,
        reasoning="db p90 is above the 1.0s action threshold",
        causal_chain=[
            {"cause": "injected query delay", "effect": "db p90 rose to 1.591s"}
        ],
        evidence=evidence or [],
    )


@pytest.fixture
def reflector(monkeypatch):
    """Drive _reflector_node against a scripted structured-output model."""
    answers: list = []
    prompts: list = []

    class FakeStructured:
        async def ainvoke(self, messages):
            prompts.append([str(getattr(m, "content", m)) for m in messages])
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    class FakeLLM:
        def with_structured_output(self, schema, method=None, **kwargs):
            return FakeStructured()

    monkeypatch.setattr(model_router, "route_llm", lambda *a, **k: FakeLLM())
    return answers, prompts


def _run():
    return asyncio.run(
        graph_builder._reflector_node(
            {
                "agent_results": {"metrics_agent": "db p90 measured at 1.591s"},
                "alert_context": None,
                "metadata": {"llm_provider": "openai"},
                "thought_traces": {},
                "investigation_count": 0,
            }
        )
    )


def test_an_unsourced_hypothesis_is_asked_again_for_its_sources(reflector):
    answers, prompts = reflector
    answers.extend([_analysis(), _analysis(evidence=SOURCED)])

    result = _run()

    assert len(prompts) == 2, "the reflector was not asked again"
    assert any("empty `evidence` list" in message for message in prompts[1])
    assert len(result["reflector_analysis"].evidence) == 2


def test_a_sourced_analysis_is_never_asked_twice(reflector):
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    result = _run()

    assert len(prompts) == 1
    assert len(result["reflector_analysis"].evidence) == 2


def test_a_second_empty_answer_keeps_the_first_analysis(reflector):
    """A re-ask that adds nothing must not cost the analysis already in hand."""
    answers, _ = reflector
    answers.extend(
        [
            _analysis(hypothesis="the first reading"),
            _analysis(hypothesis="an equally unsourced second reading"),
        ]
    )

    result = _run()

    assert result["reflector_analysis"].hypothesis == "the first reading"


def test_a_failed_re_ask_keeps_the_unsourced_analysis(reflector):
    answers, _ = reflector
    answers.extend([_analysis(hypothesis="the only reading"), RuntimeError("529")])

    result = _run()

    assert result["reflector_analysis"].hypothesis == "the only reading"
    assert result["next"] == "planner"


def test_the_reflection_prompt_names_the_closed_fault_mode_vocabulary(reflector):
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run()

    prompt = "\n".join(prompts[0])
    for mode in FAULT_MODES:
        assert mode in prompt, mode
    # The prompt is an indented f-string, so it wraps mid-sentence; assert on
    # a fragment that survives the wrap rather than on the whole clause.
    assert "fault_mode outside that list" in prompt


def test_the_prompt_demands_sources_and_their_timestamps(reflector):
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run()

    prompt = "\n".join(prompts[0])
    assert "non-empty evidence list" in prompt
    assert "observed_at" in prompt


def test_the_schema_offers_the_agent_the_whole_vocabulary():
    """The description reaches the model as the function-calling schema."""
    description = ReflectorAnalysis.model_fields["fault_mode"].description or ""

    for mode in FAULT_MODES:
        assert mode in description, mode


def test_overlapping_labels_have_one_rule_in_both_places_the_model_reads(reflector):
    """The same diagnosis took a different label on two runs (2026-12-20)."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run()

    description = ReflectorAnalysis.model_fields["fault_mode"].description or ""
    assert FAULT_MODE_CHOICE_RULE in "\n".join(prompts[0])
    assert FAULT_MODE_CHOICE_RULE in description


def test_the_prompt_asks_for_the_sender_of_abnormal_traffic(reflector):
    """The words "a client" were the whole root cause of fae9a83b (2026-12-20)."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run()

    prompt = "\n".join(prompts[0])
    assert AFFECTED_SERVICE_RULE in prompt
    assert "Until a reading names the sender, it is a decisive unknown" in prompt


def test_a_harmless_signal_is_told_apart_from_a_second_fault(reflector):
    """The prompt called every left-over reading a second fault, so a slowdown
    that raised no alert would have taken the label for two faults and paid for
    a round to explain it. The label rule must draw the same line."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run()

    prompt = " ".join("\n".join(prompts[0]).split())
    assert HARMLESS_SIGNAL_RULE in FAULT_MODE_CHOICE_RULE
    assert "is a second, separate fault unless it is a harmless signal" in prompt
    assert "is not a decisive unknown" in prompt


def test_the_choice_rule_names_no_label():
    """A rule that named one would hint at a benchmark's own answer."""
    for mode in FAULT_MODES:
        assert mode not in FAULT_MODE_CHOICE_RULE, mode


def test_the_vocabulary_is_a_closed_deduplicated_list():
    assert len(set(FAULT_MODES)) == len(FAULT_MODES)
    assert all(mode == mode.strip().lower() for mode in FAULT_MODES)


def _run_with(agent_results, metadata=None):
    return asyncio.run(
        graph_builder._reflector_node(
            {
                "agent_results": agent_results,
                "alert_context": None,
                "metadata": {"llm_provider": "openai", **(metadata or {})},
                "thought_traces": {},
                "investigation_count": 0,
            }
        )
    )


def test_metrics_findings_survive_the_infra_prescan(reflector):
    """E2E Run 4: the prescan's cluster read hid every Prometheus measurement."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run_with(
        {
            "kubernetes_agent": "all payment-service pods Running, 0 restarts",
            "metrics_agent": "payment error ratio 0.017 against a 0.10 threshold",
            "runbooks_agent": "Branch A: below threshold, record and close",
        }
    )

    prompt = "\n".join(prompts[0])
    assert "all payment-service pods Running" in prompt
    assert "payment error ratio 0.017" in prompt
    assert "Branch A: below threshold" in prompt


def test_a_failed_cluster_read_keeps_the_metrics(reflector):
    """Read from the recorded failures. The old check looked for the words
    "TOOL UNAVAILABLE" in the report, which nothing in the system writes."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run_with(
        {
            "kubernetes_agent": "list_pods timed out, so I could not read the pods",
            "metrics_agent": "payment error ratio 0.017 against a 0.10 threshold",
        },
        metadata={
            "specialist_turn_budgets": {
                "kubernetes_agent": {"turns": 2, "all_tools_failed": True},
                "metrics_agent": {"turns": 3, "all_tools_failed": False},
            }
        },
    )

    prompt = "\n".join(prompts[0])
    assert "payment error ratio 0.017" in prompt
    # What was tried is worth reading too, next to the notice that it failed.
    assert "list_pods timed out" in prompt
    notice = prompt.split("so they read nothing:")[1].splitlines()[0]
    assert notice.strip() == "Infrastructure"


def test_a_long_cluster_report_does_not_hide_the_metrics(reflector):
    """2026-12-19: both reports shared one block capped at 6,000 characters.
    The Kubernetes report was longer than that, so the reflector never saw the
    Prometheus one and twice called a measured reading missing."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run_with(
        {
            "kubernetes_agent": "pod event line\n" * 600 + "END OF THE CLUSTER REPORT",
            "metrics_agent": "x" * 5000 + " payment_provider_up is a constant 1",
            "logs_agent": "y" * 7000 + " END OF THE LOG REPORT",
        }
    )

    prompt = "\n".join(prompts[0])
    assert "payment_provider_up is a constant 1" in prompt
    assert "END OF THE CLUSTER REPORT" in prompt
    assert "END OF THE LOG REPORT" in prompt


def _cut_off(analysis):
    """The shape include_raw returns for a tool call stopped at max_tokens."""
    from langchain_core.messages import AIMessage

    return {
        "raw": AIMessage(content="", response_metadata={"stop_reason": "max_tokens"}),
        "parsed": analysis,
        "parsing_error": None,
    }


def test_a_cut_off_reflection_is_asked_again_to_be_brief(reflector):
    """E2E Runs 4-6: every reflection stopped at 4096 tokens after causal_chain."""
    answers, prompts = reflector
    answers.extend([_cut_off(_analysis()), _analysis(evidence=SOURCED)])

    result = _run()

    assert len(prompts) == 2
    assert any("output-token ceiling" in message for message in prompts[1])
    analysis = result["reflector_analysis"]
    assert len(analysis.evidence) == 2
    assert not any("ceiling" in unknown for unknown in analysis.unknowns)


def test_a_reflection_still_cut_off_says_so_in_its_unknowns(reflector):
    answers, _ = reflector
    answers.extend([_cut_off(_analysis()), _cut_off(_analysis())])

    result = _run()

    assert any("ceiling" in unknown for unknown in result["reflector_analysis"].unknowns)


def test_a_cut_off_answer_with_some_evidence_yields_only_to_a_complete_one(reflector):
    answers, _ = reflector
    partial = _analysis(evidence=SOURCED[:1], hypothesis="partial")
    answers.extend([_cut_off(partial), _cut_off(_analysis(evidence=SOURCED))])

    result = _run()

    assert result["reflector_analysis"].hypothesis == "partial"


def test_the_reflector_gets_its_own_output_ceiling(monkeypatch):
    from sre_agent.investigation_limits import investigation_limits

    seen = {}

    class Structured:
        async def ainvoke(self, messages):
            return _analysis(evidence=SOURCED)

    class LLM:
        def with_structured_output(self, schema, method=None, **kwargs):
            seen["include_raw"] = kwargs.get("include_raw")
            return Structured()

    def route(*args, **kwargs):
        seen["max_tokens"] = kwargs.get("max_tokens")
        return LLM()

    monkeypatch.setattr(model_router, "route_llm", route)
    _run()

    assert seen["max_tokens"] == investigation_limits().reflection_max_output_tokens
    assert seen["max_tokens"] > 4096
    assert seen["include_raw"] is True


def test_the_prompt_demands_a_reading_for_onset_exclusions_and_the_alert_threshold(reflector):
    """Rehearsal labels (2026-12-19): a truncated log query's oldest line taken
    as the onset, saturation called normal with no series behind it, and the
    runbook's 0.45 credited with firing an alert whose rule fires above 0.10."""
    answers, prompts = reflector
    answers.append(_analysis(evidence=SOURCED))

    _run()

    prompt = " ".join(" ".join(prompts[0]).split())
    assert "Take an onset from first_match_in_window" in prompt
    assert "saturation block with measured=false" in prompt
    assert "never in the chain or the evidence as normal" in prompt
    assert "alert_rule is the condition that fired the alert" in prompt

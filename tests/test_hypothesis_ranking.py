"""Every reflection leaves its ranking on the timeline.

`reflector_analysis` holds one hypothesis, is overwritten by a second round
and goes with the checkpoint. The ranking is the model's own; the record says
so, and a reflection that failed is recorded as a failure, not a hypothesis.
"""

import asyncio

import pytest

from sre_agent import graph_builder, incident_timeline, model_router
from sre_agent.agent_state import ReflectorAnalysis

INCIDENT = "4b6f0f0e-6c0c-4a55-9d0e-6a4f7f1f5b11"
EVIDENCE = [
    {"source": "prometheus", "reference": "rate(errors[5m])", "claim": "60% errors"}
]


def _analysis(**overrides):
    fields = {
        "hypothesis": "revision 2 is broken",
        "affected_service": "checkout-service",
        "fault_mode": "bad_deploy",
        "confidence": 0.8,
        "reasoning": "errors began at the rollout",
        "evidence": EVIDENCE,
    }
    return ReflectorAnalysis(**{**fields, **overrides})


@pytest.fixture
def reflect(monkeypatch):
    events: list = []

    async def emit(incident_id, **event):
        events.append({"incident_id": incident_id, **event})

    monkeypatch.setattr(incident_timeline, "emit_timeline_event", emit)

    def run(answer, **state):
        prompts: list = []

        class Structured:
            async def ainvoke(self, messages):
                prompts.append(str(messages[-1].content))
                if isinstance(answer, Exception):
                    raise answer
                return answer

        class LLM:
            def with_structured_output(self, *_args, **_kwargs):
                return Structured()

        monkeypatch.setattr(model_router, "route_llm", lambda *a, **k: LLM())
        result = asyncio.run(
            graph_builder._reflector_node(
                {
                    "agent_results": {"metrics_agent": "60% errors"},
                    "alert_context": None,
                    "metadata": {"llm_provider": "openai", "incident_id": INCIDENT},
                    "thought_traces": {},
                    "investigation_count": 0,
                    **state,
                }
            )
        )
        return result, events, prompts

    return run


def test_the_ranking_is_stored_in_the_models_order(reflect):
    _, events, prompts = reflect(
        _analysis(
            alternative_hypotheses=[
                {
                    "hypothesis": "the database is down",
                    "confidence": 0.2,
                    "why_ranked_lower": "no database errors in the logs",
                },
                {"hypothesis": "a traffic spike"},
            ]
        )
    )
    assert "alternative_hypotheses" in prompts[0]
    [event] = events
    assert event["event_type"] == "hypotheses"
    assert event["incident_id"] == INCIDENT
    payload = event["payload"]
    assert payload["status"] == "ranked"
    assert payload["ranking_basis"] == "model_self_reported"
    assert payload["confidence_calibrated"] is False
    assert payload["alternatives_reported"] is True
    assert [(r["rank"], r["hypothesis"]) for r in payload["ranking"]] == [
        (1, "revision 2 is broken"),
        (2, "the database is down"),
        (3, "a traffic spike"),
    ]
    assert payload["ranking"][1]["why_ranked_lower"] == "no database errors in the logs"
    assert payload["ranking"][2]["confidence"] is None
    assert payload["evidence"][0]["reference"] == "rate(errors[5m])"


def test_no_alternatives_and_no_answer_are_different(reflect):
    _, events, _ = reflect(_analysis(alternative_hypotheses=[]))
    assert events[-1]["payload"]["alternatives_reported"] is True
    _, events, _ = reflect(_analysis())
    assert events[-1]["payload"]["alternatives_reported"] is False
    assert len(events[-1]["payload"]["ranking"]) == 1


def test_a_round_that_goes_back_for_evidence_keeps_its_own_ranking(reflect):
    result, events, _ = reflect(
        _analysis(
            requires_deeper_investigation=True,
            unknowns=["who sends the traffic"],
            decisive_unknowns=["who sends the traffic"],
            recommended_agents=["logs_agent"],
        )
    )
    assert result["next"] == "investigation_swarm"
    assert events[0]["payload"]["reinvestigating"] == ["logs_agent"]
    assert events[0]["payload"]["decisive_unknowns"] == ["who sends the traffic"]


def test_a_failed_reflection_is_not_recorded_as_a_hypothesis(reflect):
    result, events, _ = reflect(RuntimeError("key=hunter2"))
    assert result["next"] == "planner"
    [event] = events
    assert event["payload"]["status"] == "failed"
    assert event["payload"]["ranking"] == []
    assert event["payload"]["error_type"] == "RuntimeError"
    assert "hunter2" not in str(event)


def test_a_run_with_no_findings_says_there_was_nothing_to_rank(reflect):
    _, events, _ = reflect(_analysis(), agent_results={})
    assert events[0]["payload"]["status"] == "no_findings"


def test_a_timeline_that_cannot_be_written_does_not_stop_the_reflection(
    reflect, monkeypatch
):
    async def broken(*_args, **_kwargs):
        raise OSError("down")

    monkeypatch.setattr(incident_timeline, "emit_timeline_event", broken)
    result, _, _ = reflect(_analysis())
    assert result["reflector_analysis"].hypothesis == "revision 2 is broken"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('[{"hypothesis": "a", "confidence": 0.1}]', [("a", 0.1)]),
        ([{"hypothesis": "a", "confidence": 7}], [("a", None)]),
        ([{"hypothesis": "a", "confidence": "high"}], [("a", None)]),
        ([{"confidence": 0.3}, {"hypothesis": "b"}], [("b", None)]),
        ([{"hypothesis": n} for n in "abcde"], [("a", None), ("b", None), ("c", None)]),
        ([], []),
        (["just a string"], None),
        ("not json", None),
        ({"hypothesis": "a"}, None),
    ],
)
def test_a_malformed_alternative_never_costs_the_diagnosis(raw, expected):
    analysis = _analysis(alternative_hypotheses=raw)
    assert analysis.hypothesis == "revision 2 is broken"
    got = analysis.alternative_hypotheses
    assert (
        got if got is None else [(a.hypothesis, a.confidence) for a in got]
    ) == expected

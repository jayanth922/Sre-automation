"""The reflector's deeper-investigation decision is a real bounded graph loop."""

import asyncio
import os
from pathlib import Path

import pytest

from sre_agent import graph_builder
from sre_agent.agent_state import ReflectorAnalysis


def _analysis(*, deeper=True, agents=None, decisive=None):
    unknown = "whether errors continued after the rollout"
    return ReflectorAnalysis(
        hypothesis="metrics and logs disagree",
        confidence=0.4,
        reasoning="one evidence source is incomplete",
        unknowns=[unknown, "the exact onset second"],
        decisive_unknowns=[unknown] if decisive is None and deeper else (decisive or []),
        requires_deeper_investigation=deeper,
        recommended_agents=agents or [],
    )


def test_model_recommendations_are_mapped_to_a_fixed_agent_allowlist():
    assert graph_builder._validated_deeper_agents(
        ["metrics", "logs-agent", "metrics_agent", "planner", "../../shell"]
    ) == ["metrics_agent", "logs_agent"]


def test_deeper_investigation_is_bounded_by_the_durable_counter():
    analysis = _analysis(agents=["metrics_agent"])

    assert graph_builder._deeper_investigation_decision(analysis, 2, 3) == (
        "investigation_swarm",
        ["metrics_agent"],
    )
    assert graph_builder._deeper_investigation_decision(analysis, 3, 3) == (
        "planner",
        [],
    )


def test_invalid_or_unrequested_deeper_work_falls_through_to_planner():
    assert graph_builder._deeper_investigation_decision(
        _analysis(agents=["planner"]), 0, 3
    ) == ("planner", [])
    assert graph_builder._deeper_investigation_decision(
        _analysis(deeper=False, agents=["logs_agent"]), 0, 3
    ) == ("planner", [])
    assert graph_builder._route_reflector({"next": "arbitrary_model_node"}) == "planner"


def test_deeper_investigation_reruns_only_the_reflectors_selected_agents():
    calls = []

    def agent(name):
        async def run(state):
            calls.append((name, state["current_query"]))
            return {
                "agent_results": {name: f"fresh {name} evidence"},
                "thought_traces": state["thought_traces"],
            }

        return run

    node = graph_builder._make_investigation_swarm_node(
        agent("kubernetes_agent"),
        agent("metrics_agent"),
        agent("logs_agent"),
        agent("github_agent"),
    )
    out = asyncio.run(
        node(
            {
                "metadata": {
                    "deeper_investigation_agents": ["logs_agent"],
                    "cluster_namespace": "meridian",
                },
                "reflector_analysis": _analysis(agents=["logs_agent"]),
                "agent_results": {"metrics_agent": "original metrics evidence"},
                "thought_traces": {},
                "investigation_count": 1,
                "current_query": "investigate checkout errors",
            }
        )
    )

    assert [name for name, _query in calls] == ["logs_agent"]
    assert "unknowns this round must resolve" in calls[0][1].lower()
    assert "meridian" in calls[0][1]
    assert out["agent_results"]["metrics_agent"] == "original metrics evidence"
    assert out["agent_results"]["logs_agent"] == "fresh logs_agent evidence"
    assert out["investigation_count"] == 2
    assert out["next"] == "reflector"


def _second_round(first_round, **lanes):
    """Run one more round in which each lane answers as the real node does:
    the whole map it was handed, plus its own entry."""
    briefs = {}

    def agent(name):
        async def run(state):
            briefs[name] = state.get("earlier_round_report")
            report, budget = lanes[name]
            return {
                "agent_results": {**state["agent_results"], name: report},
                "thought_traces": state["thought_traces"],
                "metadata": {
                    **state["metadata"], "specialist_turn_budgets": {name: budget}
                },
            }

        return run

    node = graph_builder._make_investigation_swarm_node(
        *(
            agent(name)
            for name in ("kubernetes_agent", "metrics_agent", "logs_agent", "github_agent")
        )
    )
    out = asyncio.run(
        node(
            {
                "metadata": {"deeper_investigation_agents": sorted(lanes)},
                "reflector_analysis": _analysis(agents=sorted(lanes)),
                "agent_results": first_round,
                "thought_traces": {},
                "investigation_count": 1,
                "current_query": "investigate checkout errors",
            }
        )
    )
    return out["agent_results"], briefs


def test_every_lane_keeps_its_second_round_not_only_the_last_one():
    """Each lane hands back the whole map, with the others as they stood when
    the round began, and the last one to finish used to win. Both 2026-12
    rehearsals paid for second rounds that were thrown away this way."""
    results, briefs = _second_round(
        {"kubernetes_agent": "k8s round one", "metrics_agent": "metrics round one"},
        kubernetes_agent=("k8s round two", {"turns": 3}),
        metrics_agent=("metrics round two", {"turns": 3}),
        logs_agent=("logs, first look", {"turns": 2}),
    )

    assert results["kubernetes_agent"].startswith("k8s round two")
    assert results["metrics_agent"].startswith("metrics round two")
    assert results["logs_agent"] == "logs, first look"
    # The earlier report follows: nobody retracted it.
    assert "metrics round one" in results["metrics_agent"]
    # And each lane was shown its own, so it does not measure it all again.
    assert briefs == {
        "kubernetes_agent": "k8s round one",
        "metrics_agent": "metrics round one",
        "logs_agent": None,
    }


@pytest.mark.parametrize(
    "report, budget",
    [
        ("Still checking the provider.", {"cut_short": "turn_limit"}),
        ("No data, every query failed.", {"all_tools_failed": True}),
        ("Error: the model call failed", {}),
        ("", {}),
    ],
)
def test_a_round_that_did_not_finish_does_not_replace_one_that_did(report, budget):
    results, _ = _second_round(
        {"metrics_agent": "payment_provider_up is a constant 1"},
        metrics_agent=(report, budget),
    )

    assert results["metrics_agent"].startswith("payment_provider_up is a constant 1")
    assert report in results["metrics_agent"]


def _budgets(**all_tools_failed):
    return {
        "specialist_turn_budgets": {
            name: {"turns": 2, "all_tools_failed": failed}
            for name, failed in all_tools_failed.items()
        }
    }


def test_a_specialist_whose_tools_are_all_down_is_not_paid_for_twice():
    """The second rehearsal re-dispatched a GitHub specialist that had no
    working client, at full price, to collect the same errors again."""
    dead = graph_builder._agents_without_working_tools(
        _budgets(github_agent=True, kubernetes_agent=False)
    )
    assert dead == {"github_agent"}
    assert graph_builder._deeper_investigation_decision(
        _analysis(agents=["github", "kubernetes"]), 0, 1, dead
    ) == ("investigation_swarm", ["kubernetes_agent"])
    # Nobody left who can read anything: plan with what there is.
    assert graph_builder._deeper_investigation_decision(
        _analysis(agents=["github"]), 0, 1, dead
    ) == ("planner", [])


def test_a_specialist_with_no_record_of_failure_can_still_be_asked_again():
    for metadata in (None, {}, {"specialist_turn_budgets": {"github_agent": {"turns": 1}}}):
        assert graph_builder._agents_without_working_tools(metadata) == set()


def test_the_second_round_keeps_everything_its_specialists_recorded():
    """It used to merge only the findings, so that round's tool failures,
    measured values and stored-evidence references never reached the planner."""

    def agent(name, failures):
        async def run(state):
            metadata = state["metadata"]
            return {
                "agent_results": {**state["agent_results"], name: f"fresh {name}"},
                "agent_tool_failures": {**state["agent_tool_failures"], name: failures},
                "agents_invoked": state["agents_invoked"] + [name],
                "metadata": {
                    **metadata,
                    "measured_evidence": {
                        **metadata.get("measured_evidence", {}),
                        name: "round two",
                    },
                    "evidence_artifact_refs": {
                        **metadata.get("evidence_artifact_refs", {}),
                        name: f"artifact-{name}",
                    },
                },
            }

        return run

    node = graph_builder._make_investigation_swarm_node(
        agent("kubernetes_agent", []),
        agent("metrics_agent", []),
        agent("logs_agent", [{"tool": "query_loki", "error": "timed out"}]),
        agent("github_agent", []),
    )
    out = asyncio.run(
        node(
            {
                "metadata": {
                    "deeper_investigation_agents": ["kubernetes_agent", "logs_agent"],
                    "measured_evidence": {
                        "metrics_agent": "round one",
                        "kubernetes_agent": "round one",
                    },
                    "evidence_artifact_refs": {"metrics_agent": "artifact-first"},
                },
                "reflector_analysis": _analysis(agents=["kubernetes", "logs"]),
                "agent_results": {"metrics_agent": "original"},
                "agent_tool_failures": {"logs_agent": [], "metrics_agent": []},
                "agents_invoked": ["metrics_agent"],
                "thought_traces": {},
                "investigation_count": 0,
                "current_query": "investigate checkout errors",
            }
        )
    )

    assert out["metadata"]["measured_evidence"] == {
        "metrics_agent": "round one",
        "kubernetes_agent": "round two",
        "logs_agent": "round two",
    }
    assert set(out["metadata"]["evidence_artifact_refs"]) == {
        "metrics_agent",
        "kubernetes_agent",
        "logs_agent",
    }
    assert out["agent_tool_failures"]["logs_agent"] == [
        {"tool": "query_loki", "error": "timed out"}
    ]
    assert out["agents_invoked"] == ["metrics_agent", "kubernetes_agent", "logs_agent"]
    assert out["metadata"]["investigation_complete"] is True


def test_a_specialist_that_crashes_in_the_second_round_is_recorded_as_failed():
    async def crash(_state):
        raise RuntimeError("stream closed")

    node = graph_builder._make_investigation_swarm_node(crash, crash, crash, crash)
    out = asyncio.run(
        node(
            {
                "metadata": {"deeper_investigation_agents": ["logs_agent"]},
                "reflector_analysis": _analysis(agents=["logs"]),
                "agent_results": {},
                "thought_traces": {},
                "investigation_count": 0,
                "current_query": "q",
            }
        )
    )
    assert out["agent_tool_failures"] == {
        "logs_agent": [{"tool": "agent_execution", "error": "stream closed"}]
    }


def test_reflector_emits_only_validated_checkpoint_safe_agent_names(monkeypatch):
    analysis = _analysis(agents=["prometheus", "planner", "logs-agent"])

    class FakeStructuredLlm:
        def with_structured_output(self, *args, **kwargs):
            return self

        async def ainvoke(self, messages):
            return analysis

    from sre_agent import model_router

    monkeypatch.setattr(model_router, "route_llm", lambda *args, **kwargs: FakeStructuredLlm())
    out = asyncio.run(
        graph_builder._reflector_node(
            {
                "agent_results": {"metrics_agent": {"error_rate": 0.2}},
                "metadata": {"llm_provider": "openai"},
                "thought_traces": {},
                "investigation_count": 0,
            }
        )
    )

    assert out["next"] == "investigation_swarm"
    assert out["metadata"]["deeper_investigation_agents"] == [
        "metrics_agent",
        "logs_agent",
    ]


def test_the_reflector_caches_its_prompt_only_while_another_round_can_follow(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    monkeypatch.delenv("MAX_INVESTIGATION_DEPTH", raising=False)
    sent = []

    class FakeStructuredLlm:
        def with_structured_output(self, *args, **kwargs):
            return self

        async def ainvoke(self, messages):
            sent.append(messages[0].content)
            return _analysis(deeper=False)

    from sre_agent import model_router

    monkeypatch.setattr(model_router, "route_llm", lambda *args, **kwargs: FakeStructuredLlm())
    for count in (0, 1):
        asyncio.run(
            graph_builder._reflector_node(
                {
                    "agent_results": {"metrics_agent": {"error_rate": 0.2}},
                    "metadata": {"llm_provider": "anthropic"},
                    "thought_traces": {},
                    "investigation_count": count,
                }
            )
        )

    # One reinvestigation round by default: the first reflection can be
    # followed by another, the second cannot, so its write would never be read.
    # (Each round also re-asks once for the evidence behind its hypothesis.)
    first, last = sent[0], sent[-1]
    assert first[0]["cache_control"] == model_router.cache_control_marker()
    assert isinstance(last, str)


def test_graph_wires_the_reflector_loop_instead_of_claiming_a_dead_branch(monkeypatch):
    # Asserted against the compiled graph rather than the builder's source, so
    # that refactoring the builder cannot break the test while the wiring holds
    # — or, worse, leave it passing on source text after the wiring changes.
    monkeypatch.delenv("SENTINEL_ABLATION_ARM", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", os.getenv("ANTHROPIC_API_KEY", "test"))
    graph = graph_builder.build_multi_agent_graph(
        tools=[], llm_provider="anthropic"
    ).get_graph()
    nodes = set(graph.nodes)
    edges = {(edge.source, edge.target) for edge in graph.edges}

    assert "investigation_swarm" in nodes
    assert ("investigation_swarm", "reflector") in edges
    # The reflector reaches the planner only through its conditional router,
    # never as an unconditional edge that would skip re-investigation.
    reflector_targets = {
        target for source, target in edges if source == "reflector"
    }
    assert {"investigation_swarm", "planner"} <= reflector_targets
    assert all(
        edge.conditional
        for edge in graph.edges
        if edge.source == "reflector" and edge.target == "planner"
    )


def test_nothing_an_operator_reads_calls_this_a_swarm():
    """Architecture honesty: it is a supervisor-routed split, not a swarm.

    A swarm is peer-to-peer handoff with no central router. This graph has a
    supervisor that picks the specialists and a reflector that picks who runs
    again — every transition goes through a router. Calling it a swarm
    oversold the architecture in log lines, in the reflector's thought trace,
    and in the design docs.

    The *node id* `investigation_swarm` is deliberately not renamed: it is
    written into LangGraph checkpoints and Langfuse span names, so changing it
    would break resume of in-flight incidents and silently split the trace
    history. This test draws the line where it belongs — at the strings a
    human actually reads.
    """
    source = Path(graph_builder.__file__).read_text()

    operator_visible = []
    for line in source.splitlines():
        text = line.strip()
        if "swarm" not in text.lower():
            continue
        if "investigation_swarm" in text:
            continue  # the frozen node id, and code that routes on it
        if text.startswith("#"):
            continue  # the comment explaining this very rule
        operator_visible.append(text)

    assert operator_visible == [], (
        "operator-visible text still calls the specialist split a swarm: "
        f"{operator_visible}"
    )


def test_a_deeper_flag_without_a_decisive_unknown_goes_to_the_planner():
    """Rehearsal 7: right hypothesis at 0.82, yet a second round for an exact
    onset second, an exact count and values no tool could read."""
    analysis = _analysis(agents=["logs_agent"], decisive=[])
    assert graph_builder._deeper_investigation_decision(analysis, 0, 3) == ("planner", [])
    blank = _analysis(agents=["logs_agent"], decisive=["  "])
    assert graph_builder._deeper_investigation_decision(blank, 0, 3) == ("planner", [])


def test_the_round_brief_carries_only_the_decisive_unknowns():
    calls = []

    def agent(name):
        async def run(state):
            calls.append(state["current_query"])
            return {"agent_results": {name: "fresh evidence"}}

        return run

    node = graph_builder._make_investigation_swarm_node(
        agent("kubernetes_agent"), agent("metrics_agent"), agent("logs_agent"), agent("github_agent")
    )
    asyncio.run(
        node(
            {
                "current_query": "Investigate",
                "reflector_analysis": _analysis(agents=["logs_agent"]),
                "metadata": {"deeper_investigation_agents": ["logs_agent"]},
                "agent_results": {},
                "thought_traces": {},
                "investigation_count": 0,
            }
        )
    )
    assert len(calls) == 1
    assert "Unknowns this round must resolve" in calls[0]
    assert "whether errors continued after the rollout" in calls[0]
    assert "the exact onset second" not in calls[0]


def test_the_reflector_is_told_each_lanes_tools_and_the_decisive_rule():
    inventory = graph_builder._reflector_lane_tools()
    assert "kubernetes_agent:" in inventory and "get_rollout_history" in inventory
    assert "metrics_agent:" in inventory and "get_golden_signals" in inventory
    assert "runbooks_agent" not in inventory
    source = Path(graph_builder.__file__).read_text()
    assert "decisive_unknowns" in source and "{lane_tools}" in source

"""Metrics, logs and GitHub look at the same time, each at its own evidence."""

import asyncio
from pathlib import Path

import pytest

from sre_agent import graph_builder
from sre_agent.incident_timeline import build_supervisor_decision_content
from sre_agent.narrative import (
    build_specialist_task_brief,
    narrate_supervisor_handoff,
    narrate_supervisor_plan,
    next_specialists,
)

TEAM = ["metrics_agent", "logs_agent", "github_agent"]
PROMPTS = Path(graph_builder.__file__).parent / "config" / "prompts"


def _lane(name, everyone_started=None, seen=None):
    async def run(state):
        if seen is not None:
            seen[name] = dict(state["agent_results"])
        state["thought_traces"].setdefault(name, []).append(f"{name} thought")
        if everyone_started is not None:
            everyone_started[name].set()
            await asyncio.gather(*(event.wait() for event in everyone_started.values()))
        return {
            "agent_results": {**state["agent_results"], name: f"{name} report"},
            "agent_tool_failures": {**state["agent_tool_failures"], name: []},
            "agents_invoked": state["agents_invoked"] + [name],
            "metadata": {
                **state["metadata"],
                f"{name}_trace": [name],
                "measured_evidence": {
                    **state["metadata"].get("measured_evidence", {}),
                    name: 1,
                },
            },
        }

    return run


def _state():
    return {
        "agent_results": {"kubernetes_agent": "cluster facts"},
        "agent_tool_failures": {},
        "agents_invoked": ["kubernetes_agent"],
        "thought_traces": {"supervisor": ["plan"]},
        "metadata": {"next_agents": TEAM, "measured_evidence": {"kubernetes_agent": 1}},
    }


def test_lanes_overlap_and_every_report_survives():
    async def run():
        started = {name: asyncio.Event() for name in TEAM}
        seen = {}
        node = graph_builder._make_evidence_team_node(
            {name: _lane(name, started, seen) for name in TEAM}
        )
        # Each lane waits until all have started: one after another would hang.
        out = await asyncio.wait_for(node(_state()), timeout=5)

        everyone = {"kubernetes_agent", *TEAM}
        assert set(out["agent_results"]) == everyone
        assert set(out["metadata"]["measured_evidence"]) == everyone
        assert all(f"{name}_trace" in out["metadata"] for name in TEAM)
        assert out["agents_invoked"] == ["kubernetes_agent", *TEAM]
        assert set(out["thought_traces"]) == {"supervisor", *TEAM}
        assert out["thought_traces"]["supervisor"] == ["plan"]
        assert all(set(found) == {"kubernetes_agent"} for found in seen.values())

    asyncio.run(run())


def test_one_lane_failing_does_not_cost_the_others():
    async def run():
        async def crash(state):
            raise RuntimeError("no route to Loki")

        lanes = {name: _lane(name) for name in TEAM} | {"logs_agent": crash}
        out = await graph_builder._make_evidence_team_node(lanes)(_state())
        assert out["agent_results"]["logs_agent"] == "Error: no route to Loki"
        assert out["agent_tool_failures"]["logs_agent"][0]["tool"] == "agent_execution"
        assert out["agent_results"]["github_agent"] == "github_agent report"
        assert out["agents_invoked"][1:] == TEAM

    asyncio.run(run())


def test_a_second_look_runs_together_too():
    async def run():
        names = ["metrics_agent", "logs_agent"]
        started = {name: asyncio.Event() for name in names}
        lanes = {name: _lane(name, started) for name in names}
        node = graph_builder._make_investigation_swarm_node(
            None, lanes["metrics_agent"], lanes["logs_agent"], None
        )
        state = _state()
        state["metadata"]["deeper_investigation_agents"] = names
        out = await asyncio.wait_for(node(state), timeout=5)
        assert all(f"{name} report" in out["agent_results"][name] for name in names)
        assert set(out["metadata"]["measured_evidence"]) == {"kubernetes_agent", *names}

    asyncio.run(run())


@pytest.mark.parametrize(
    "queue, invoked, expected",
    [
        ([*TEAM, "runbooks_agent"], [], TEAM),
        ([*TEAM, "runbooks_agent"], TEAM, ["runbooks_agent"]),
        (["metrics_agent", "runbooks_agent"], [], ["metrics_agent"]),
        # A person asked for the runbook first.
        (["runbooks_agent", "logs_agent"], [], ["runbooks_agent"]),
        (TEAM, TEAM, []),
    ],
)
def test_who_starts_now(queue, invoked, expected):
    assert next_specialists(queue, invoked) == expected


def test_the_supervisor_names_everyone_it_starts():
    async def run():
        queue = [*TEAM, "runbooks_agent"]
        plan = await narrate_supervisor_plan(
            None, objective="the alert", alert_context=None, visible_queue=queue
        )
        assert "at the same time" in plan and "Runbooks Specialist will follow" in plan
        ask = await narrate_supervisor_handoff(
            None,
            next_agent=TEAM[0],
            team=TEAM,
            objective="the alert",
            alert_context=None,
            prior_findings={},
        )
        _, payload = build_supervisor_decision_content(
            "evidence_team", "step 1", ["runbooks_agent"], narrative=ask, team=TEAM
        )
        for label in ("Prometheus Specialist", "Loki Specialist", "GitHub Specialist"):
            assert label in ask and label in payload["next_label"]
        assert payload["next_agents"] == TEAM

    asyncio.run(run())


def test_a_specialist_is_never_told_about_the_others():
    brief = build_specialist_task_brief(
        specialist_role="Runbooks Specialist",
        objective="x",
        alert_context={"alert_name": "A"},
        prior_findings={name: "found" for name in ["kubernetes_agent", *TEAM]},
    )
    for label in ("Prometheus Specialist", "Loki Specialist", "GitHub Specialist"):
        assert label not in brief

    own = {
        "metrics": "Prometheus",
        "logs": "Loki",
        "github": "GitHub",
        "runbooks": "Runbooks",
        "kubernetes": "Kubernetes",
    }
    for lane in own:
        text = " ".join((PROMPTS / f"{lane}_agent_prompt.txt").read_text().split())
        for other, label in own.items():
            assert other == lane or f"{label} Specialist" not in text
        assert "other specialist" not in text
    base = " ".join((PROMPTS / "agent_base_prompt.txt").read_text().split())
    assert "I do not have the capability" in base
    assert "Do not mention, address, wait for or recommend another agent" in base

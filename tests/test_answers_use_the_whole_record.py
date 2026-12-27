"""Chat and the wrap-up read what the specialists wrote, all of it.

Each case is a false or missing statement from the 2026-12-27 acceptance run.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend import crud, database, models
from sre_agent import incident_timeline, model_router, narrative
from sre_agent.api.v1 import mission_control

LONG_REPORT = "Opening. " + "Filler sentence about the service. " * 150 + "LAST READING: 41 ms."


@pytest.fixture
def written(monkeypatch):
    prompts = SimpleNamespace(system="", user="")

    async def fake(_llm, system, user):
        prompts.system, prompts.user = system, user
        return "answer"

    monkeypatch.setattr(narrative, "_invoke_llm", fake)
    return prompts


def _chat(**over):
    kwargs = {
        "question": "what now?",
        "objective": "CartErrors",
        "alert_context": {"alert_name": "CartErrors"},
        "agent_results": {"metrics_agent": LONG_REPORT},
        "prior_summary": "",
        "incident_status": "investigated",
        **over,
    }
    return asyncio.run(narrative.narrate_followup_answer(object(), **kwargs))


def _wrap_up(**over):
    kwargs = {
        "objective": "CartErrors",
        "alert_context": {"alert_name": "CartErrors"},
        "agent_results": {"metrics_agent": LONG_REPORT},
        **over,
    }
    return asyncio.run(narrative.narrate_supervisor_summary(object(), **kwargs))


def test_the_end_of_a_long_report_reaches_chat_and_the_wrap_up(written):
    _chat()
    assert "LAST READING: 41 ms." in written.user
    _wrap_up()
    assert "LAST READING: 41 ms." in written.user


def test_chat_is_told_what_happened_and_who_has_not_reported(written):
    _chat(progress=["- 04:49: Approval. granted"], recent_changes="OWN CHANGES BLOCK")
    assert "04:49: Approval. granted" in written.user
    assert "OWN CHANGES BLOCK" in written.user
    unreported = written.user.split("No report yet from: ")[1].split("\n")[0]
    labels = narrative.SPECIALIST_LABELS
    assert labels["logs_agent"] in unreported and labels["github_agent"] in unreported
    assert labels["metrics_agent"] not in unreported


def test_an_unfinished_incident_is_not_presented_as_wrapped_up(written):
    _chat(incident_status="open")
    assert "has NOT finished" in written.system
    assert "already wrapped up" not in written.system
    _chat(incident_status="resolved")
    assert "already wrapped up" in written.system


def test_the_wrap_up_opens_its_next_steps_with_the_plan(written):
    plan = SimpleNamespace(
        actions=[
            SimpleNamespace(
                action_type="restart", target="cart", parameters={"namespace": "shop"},
                safety_check="replicas are ready",
            ),
            SimpleNamespace(action_type="escalate", target="cart-owner", parameters={}),
        ]
    )
    _wrap_up(remediation_plan=plan)
    assert "THE PLAN IS ALREADY WRITTEN" in written.system
    assert "1. restart: cart" in written.user
    assert "2. escalate: cart-owner (a person has to do this one)" in written.user

    _wrap_up()
    assert "No remediation action is planned" in written.system
    assert "PLANNED ACTIONS" not in written.user


def test_the_live_line_never_shows_a_steps_internal_name():
    line = narrative._format_live_execution_line({"status": "RUNNING", "current_node": "reflector"})
    assert "a run is working on this incident" in line and "reflector" not in line
    assert "reflector" not in narrative._fallback_followup(
        "?", "", {"status": "RUNNING", "current_node": "reflector"}
    )


def _event(kind, minute, content="", title="", **payload):
    return SimpleNamespace(
        event_type=kind, title=title, content=content,
        payload_json=json.dumps(payload) if payload else None,
        created_at=datetime(2026, 12, 27, 4, minute, tzinfo=timezone.utc),
    )


@pytest.fixture
def incident(monkeypatch):
    row = SimpleNamespace(
        id=uuid.uuid4(), title="[cart] CartErrors", description="", severity="high",
        status=models.IncidentStatus.INVESTIGATED, summary="", cluster_id=uuid.uuid4(),
    )
    events = [
        _event("finding", 1, agent_name="metrics_agent", raw_response="first: 30%"),
        _event("finding", 2, agent_name="metrics_agent", raw_response="second: 12%",
               tool_failures=[{"tool": "get_metric", "error": "refused"}]),
        _event("thinking", 3, "nobody needs this"),
        _event("approval_granted", 4, "Ana approved the plan", "Approval"),
        _event("assistant_message", 5, "`CartErrors` is no longer firing.", "Resolution"),
    ]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, _model, _key):
            return row

    async def read_events(_db, _id):
        return events

    async def read_turns(_db, _id):
        return []

    async def history(_id, **_kwargs):
        return "HISTORY"

    monkeypatch.setattr(database, "AsyncSessionLocal", Session)
    monkeypatch.setattr(crud, "get_incident_timeline_events", read_events)
    monkeypatch.setattr(crud, "get_recent_timeline_turns", read_turns)
    monkeypatch.setattr(incident_timeline, "incident_history_block", history)
    return row


def test_a_second_report_does_not_erase_the_first(incident):
    context = asyncio.run(incident_timeline.load_incident_chat_context(str(incident.id)))
    report = context["agent_results"]["metrics_agent"]
    assert report.index("first: 30%") < report.index("second: 12%")
    assert "[Report 1 of 2, 2026-12-27 04:01:00 UTC]" in report
    assert context["tool_failures"]["metrics_agent"] == [{"tool": "get_metric", "error": "refused"}]
    assert context["recent_changes"] == "HISTORY"
    assert [line.split(": ", 1)[1] for line in context["progress"]] == [
        "Approval. Ana approved the plan",
        "Resolution. `CartErrors` is no longer firing.",
    ]


def test_a_follow_ups_reading_is_added_to_the_record():
    merged = incident_timeline.merge_follow_up_findings(
        {"metrics_agent": "p99 was 4s"}, {"metrics_agent": "p99 is 1s", "logs_agent": "clean"}
    )
    assert "p99 was 4s" in merged["metrics_agent"] and "p99 is 1s" in merged["metrics_agent"]
    assert merged["logs_agent"] == "clean"
    same = incident_timeline.merge_follow_up_findings({"a": "x y"}, {"a": "x y"})
    assert same == {"a": "x y"}


def test_a_report_is_shown_without_the_tools_it_lacked():
    shown = incident_timeline._readable_report(
        "# Report for cart in shop\n\n## Capability gaps\n\nI cannot run PromQL.\n\n"
        "## Findings\n\n- 2 of 3 pods are ready\n- none restarted"
    )
    assert shown == "### Findings\n\n- 2 of 3 pods are ready\n- none restarted"

    cut = incident_timeline._readable_report("A full sentence here. " * 300)
    assert len(cut) < 2500
    assert cut.endswith("here.\n\n(The full report is kept with this finding.)")


@pytest.mark.parametrize(
    ("status", "asks_for_live_state"),
    [("investigating", True), ("investigated", False), ("resolved", False), ("open", False)],
)
def test_a_finished_run_is_not_reported_as_still_going(
    monkeypatch, incident, status, asks_for_live_state
):
    from sre_agent import redis_state_store

    seen = {}
    incident.status = models.IncidentStatus(status)

    async def answer(_llm, **kwargs):
        seen.update(kwargs)
        return "answer"

    stale = SimpleNamespace(get=lambda _id: {"status": "RUNNING", "current_node": "start"})
    monkeypatch.setattr(redis_state_store, "get_state_store", lambda: stale)
    monkeypatch.setattr(narrative, "narrate_followup_answer", answer)
    monkeypatch.setattr(model_router, "route_llm", lambda *_a, **_k: object())
    cluster = SimpleNamespace(
        id=incident.cluster_id, org_id=uuid.uuid4(), name="c", llm_router_enabled=False
    )
    asyncio.run(mission_control._build_chat_reply("what is happening?", incident, cluster))
    assert bool(seen["live_execution"]) is asks_for_live_state
    assert seen["recent_changes"] == "HISTORY" and seen["progress"]

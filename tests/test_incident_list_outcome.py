"""The incident list says how each run ended, without sending its report."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

from backend import crud, schemas


def _outcomes(rows):
    async def execute(_statement):
        return SimpleNamespace(all=lambda: rows)

    return asyncio.run(crud.get_incident_outcomes(SimpleNamespace(execute=execute), uuid.uuid4()))


def _event(incident, kind, **report):
    return (incident, kind, json.dumps({"act_report": report}))


RAN = {"action_type": "rollback", "target": "cart", "status": "EXECUTED", "command": "secret command"}


def test_the_last_act_report_is_cut_down_to_its_ending():
    a = uuid.uuid4()
    found = _outcomes(
        [
            _event(a, "approval", action_reports=[]),
            _event(a, "act", live_results=[RAN], verification={"status": "RESOLVED", "detail": "x"}),
            (a, "act", json.dumps({"action_type": "escalate"})),
        ]
    )
    assert found == {
        a: {
            "live_results": [{"action_type": "rollback", "target": "cart", "status": "EXECUTED"}],
            "verification": {"status": "RESOLVED"},
        }
    }


def test_a_code_fixs_pull_request_is_part_of_the_ending():
    a, b = uuid.uuid4(), uuid.uuid4()
    opened = json.dumps({"source": "incident_remediation_workflow", "status": "PR_CREATED"})
    escalated = {"action_type": "escalate", "target": "cart", "status": "EXECUTED"}
    found = _outcomes([_event(a, "act", live_results=[escalated]), (a, "act", opened), (b, "act", opened)])
    assert found[a]["pull_request"] and found[a]["live_results"] == [escalated]
    assert schemas.IncidentOutcome(**found[b]).pull_request


def test_a_newer_plan_clears_the_older_ending():
    a = uuid.uuid4()
    assert _outcomes([_event(a, "act", live_results=[RAN]), _event(a, "approval", action_reports=[])]) == {}


def test_unreadable_payloads_are_not_an_outcome():
    a = uuid.uuid4()
    rows = [(a, "act", None), (a, "act", "{"), (a, "act", "[]"), (a, "act", '{"act_report": 3}')]
    assert _outcomes(rows) == {}
    assert _outcomes([_event(a, "act", live_results=None)])[a] == {"live_results": [], "verification": None}


def test_a_rollback_that_found_nothing_to_change_is_not_a_fix():
    a = uuid.uuid4()
    already = {**RAN, "detail": "no write: already on the approved target; checked"}
    assert _outcomes([_event(a, "act", live_results=[already])])[a]["live_results"] == []

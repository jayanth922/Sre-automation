"""An answered approval reaches the dashboard at once, not when the fix ends.

After each of the eight approvals in the 2026-12-27 acceptance run, three to
five minutes passed with no event at all, and the open incident page went on
asking for an approval it already had.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from backend import database, models

from sre_agent import approval_flow, incident_timeline, live_events, mutation_gateway

INCIDENT, CLUSTER, ORG, USER = (uuid.uuid4() for _ in range(4))


@pytest.fixture
def told(monkeypatch):
    rows = {
        models.Incident: SimpleNamespace(title="[shop] HighErrorRate", cluster_id=CLUSTER),
        models.Cluster: SimpleNamespace(org_id=ORG),
        models.User: SimpleNamespace(full_name="Ana Ruiz", email="ana@example.com"),
    }

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, model, _key):
            return rows[model]

    calls = SimpleNamespace(rows=rows, timeline=[], lifecycle=[])

    async def timeline(*args, **kwargs):
        calls.timeline.append((args, kwargs))

    async def lifecycle(kind, **kwargs):
        calls.lifecycle.append((kind, kwargs))

    monkeypatch.setattr(database, "AsyncSessionLocal", Session)
    monkeypatch.setattr(incident_timeline, "emit_timeline_event", timeline)
    monkeypatch.setattr(live_events, "publish_lifecycle_event", lifecycle)
    return calls


def _announce(**over):
    kwargs = {
        "incident_id": INCIDENT,
        "approval_request_id": uuid.uuid4(),
        "approver_user_id": USER,
        **over,
    }
    asyncio.run(approval_flow.announce_approval_decided(**kwargs))


def test_an_approval_is_written_down_with_who_gave_it(told):
    _announce()
    args, _ = told.timeline[0]
    # Not `approval` or `act`: the page times the wait and the fix from those.
    assert args[1] == "approval_granted"
    assert "Approved by Ana Ruiz." in args[4] and "is running" in args[4]
    kind, sent = told.lifecycle[0]
    assert kind == "approval_decided"
    assert (sent["incident_id"], sent["cluster_id"], sent["org_id"]) == (
        str(INCIDENT),
        str(CLUSTER),
        str(ORG),
    )


def test_the_harness_is_not_named_as_a_person(told):
    _announce(decided_by="harness")
    assert "the benchmark harness" in told.timeline[0][0][4]
    assert "Ana" not in told.timeline[0][0][4]


def test_a_decline_clears_the_prompt_without_claiming_a_fix_is_running(told):
    _announce(approved=False)
    assert told.timeline == []
    assert told.lifecycle[0][0] == "approval_decided"


def test_a_failure_to_tell_the_dashboard_never_reaches_the_approval(monkeypatch):
    def broken():
        raise RuntimeError("database is down")

    monkeypatch.setattr(database, "AsyncSessionLocal", broken)
    _announce()


def test_the_first_write_tells_the_open_page(monkeypatch):
    sent = []

    async def publish(incident_id, event_type, payload, **_kwargs):
        sent.append((incident_id, event_type, payload))

    async def nothing(*_args):
        return None

    monkeypatch.setattr(live_events, "publish_incident_event", publish)
    db = SimpleNamespace(execute=nothing, commit=nothing, rollback=nothing)
    incident = SimpleNamespace(id=INCIDENT, status=models.IncidentStatus.AWAITING_APPROVAL)
    asyncio.run(mutation_gateway._mark_remediation_in_progress(db, incident))
    assert sent == [(str(INCIDENT), "status", {"status": "remediation_in_progress"})]

"""A person can say no to a fix in Slack, and the no is recorded as one."""

import asyncio
import uuid
from types import SimpleNamespace as Row

import pytest

from backend import crud, database, models
from sre_agent import approval_flow, war_room
from sre_agent.war_room import (
    ThreadRef,
    WarRoomRegistry,
    is_approval_intent_near_miss,
    is_decline_intent_near_miss,
    is_fix_approval_command,
    is_fix_decline_command,
    parse_gate_command,
    route_fix_decline_command,
)

INCIDENT, CLUSTER, USER = (str(uuid.uuid4()) for _ in range(3))
THREAD = ThreadRef(channel="C1", thread_ts="1.0")


@pytest.mark.parametrize("text", ["cancel fix", "Cancel the fix", "decline fix", "deny  fix", "reject fix"])
def test_the_ways_to_say_no(text):
    assert is_fix_decline_command(text)
    assert not is_fix_approval_command(text)
    assert not parse_gate_command(text)


@pytest.mark.parametrize("text", ["cancel fix please?", "should we cancel fix", "approve fix", "cancel"])
def test_anything_else_is_not_a_no(text):
    assert not is_fix_decline_command(text)


def test_a_bare_no_is_asked_about_and_never_read_as_a_yes():
    for text in ("cancel", "Reject", "don\u2019t approve"):
        assert is_decline_intent_near_miss(text)
        assert not is_approval_intent_near_miss(text)


def test_the_message_asking_for_approval_offers_commands_that_work():
    assert is_fix_approval_command(approval_flow.APPROVAL_COMMAND)
    assert is_fix_decline_command(approval_flow.DECLINE_COMMAND)


def _decline(monkeypatch, *, who=None, result=True):
    calls, said = [], []

    async def decider(incident_id, email, verb):
        return who or (Row(cluster_id=CLUSTER), Row(), Row(id=USER, email="oncall@example.com"))

    async def decline(**kwargs):
        calls.append(kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    async def poster(_thread, text):
        said.append(text)

    monkeypatch.setattr(war_room, "_action_decider", decider)
    monkeypatch.setattr(approval_flow, "decline_action_approval", decline)
    registry = WarRoomRegistry()
    registry.open(INCIDENT, THREAD)
    reply = asyncio.run(
        route_fix_decline_command("cancel fix", THREAD, registry, "oncall@example.com", poster)
    )
    return reply, calls, said


def test_a_no_is_recorded_and_confirmed(monkeypatch):
    reply, calls, said = _decline(monkeypatch)
    assert reply["status"] == "ok"
    assert calls == [
        {
            "incident_id": INCIDENT,
            "cluster_id": CLUSTER,
            "approver_user_id": USER,
            "decided_by": "human",
        }
    ]
    assert "Nothing was run" in said[0]


def test_someone_who_may_not_decide_changes_nothing(monkeypatch):
    refusal = {"mode": "action_decision", "status": "denied", "message": "Only admins can."}
    _, calls, said = _decline(monkeypatch, who=refusal)
    assert calls == [] and said == ["Only admins can."]


@pytest.mark.parametrize(
    "result", [False, approval_flow.ApprovalValidationError("incident_resolved"), RuntimeError("db")]
)
def test_no_cancellation_is_claimed_when_none_happened(monkeypatch, result):
    reply, _, said = _decline(monkeypatch, result=result)
    assert reply["status"] != "ok"
    assert "Fix cancelled" not in said[0]


@pytest.mark.parametrize("pending", [1, 0])
def test_the_no_moves_the_offer_and_the_incident_together(monkeypatch, pending):
    statements, log = [], []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, statement):
            statements.append(statement.compile().params)
            return Row(rowcount=pending)

        async def commit(self):
            log.append("commit")

        async def rollback(self):
            log.append("rollback")

    async def lock(*_args):
        log.append("lock")

    async def event(_db, _incident, **kwargs):
        log.append(kwargs["event_type"])

    monkeypatch.setattr(database, "AsyncSessionLocal", Session)
    monkeypatch.setattr(approval_flow, "_lock_incident_for_remediation", lock)
    monkeypatch.setattr(crud, "create_incident_timeline_event", event)
    done = asyncio.run(
        approval_flow.decline_action_approval(
            incident_id=INCIDENT, cluster_id=CLUSTER, approver_user_id=USER
        )
    )
    assert done is bool(pending)
    assert models.ApprovalStatus.REJECTED in statements[0].values()
    if pending:
        assert log == ["lock", "commit", "approval_declined"]
        assert models.IncidentStatus.INVESTIGATED in statements[1].values()
    else:
        assert log == ["lock", "rollback"] and len(statements) == 1

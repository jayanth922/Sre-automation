#!/usr/bin/env python3
"""#75 -- "nothing is waiting" and "I could not tell" are different answers.

`get_awaiting_approval` wrapped its whole body in a bare `except` and returned
a count of zero on any failure. The checkpointer is *where* "paused for
approval" is stored, so when it is unreachable the honest answer is that the
count is unknown -- but zero is what a healthy, idle cluster reports too, and
the console cannot tell the two apart. The rail then drops the approval cue on
incidents that really are paused, which is the one state that cannot wait to be
noticed: nothing moves until a human approves, and the platform has just
stopped saying so.

This is the same fail-open shape as #35 and #39: an exception swallowed into a
value that reads as a clean result.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend import models
from sre_agent.api.v1 import clusters


class _Incident:
    def __init__(self, status=models.IncidentStatus.INVESTIGATING):
        self.id = uuid.uuid4()
        self.status = status


class _State:
    def __init__(self, interrupted: bool):
        task = type("T", (), {"interrupts": ("approve?",) if interrupted else ()})()
        self.tasks = (task,)


class _Graph:
    """A checkpointer whose per-thread reads can be told to fail."""

    def __init__(self, interrupted=(), failing=()):
        self._interrupted = {str(i) for i in interrupted}
        self._failing = {str(i) for i in failing}

    async def aget_state(self, config):
        thread = config["configurable"]["thread_id"]
        if thread in self._failing:
            raise RuntimeError("checkpointer connection lost")
        return _State(thread in self._interrupted)


def _call(monkeypatch, incidents, graph_factory):
    monkeypatch.setattr(
        clusters.crud,
        "get_incidents_for_cluster",
        lambda db, cluster_id: _async(incidents),
    )
    from sre_agent.api.v1 import mission_control

    monkeypatch.setattr(
        mission_control, "get_agent_graph", lambda cluster_id: graph_factory()
    )
    return asyncio.run(
        clusters.get_awaiting_approval(
            cluster_id=uuid.uuid4(), user=object(), db=object(), owned_cluster=object()
        )
    )


async def _async(value):
    return value


def test_a_paused_incident_is_reported_and_the_answer_is_not_degraded(monkeypatch):
    incidents = [_Incident(), _Incident()]
    paused = incidents[1].id

    result = _call(monkeypatch, incidents, lambda: _async_graph(interrupted=[paused]))

    assert result["incident_ids"] == [str(paused)]
    assert result["count"] == 1
    assert result["degraded"] is False
    assert result["unchecked"] == 0
    assert result["checked"] == 2


def test_an_unreachable_checkpointer_reports_unknown_not_zero(monkeypatch):
    """The defect: this used to be indistinguishable from an idle cluster."""
    incidents = [_Incident(), _Incident()]

    async def _boom(cluster_id):
        raise RuntimeError("no checkpointer configured")

    result = _call(monkeypatch, incidents, lambda: _boom(None))

    assert result["count"] == 0
    assert result["degraded"] is True
    assert result["unchecked"] == 2
    assert result["checked"] == 0


def test_one_unreadable_thread_does_not_pass_as_a_clean_zero(monkeypatch):
    """A partial answer is still partial, and has to say so.

    The endpoint keeps working -- one bad thread must not cost the others --
    but the count it returns is a floor, not the answer.
    """
    incidents = [_Incident(), _Incident(), _Incident()]

    result = _call(
        monkeypatch,
        incidents,
        lambda: _async_graph(
            interrupted=[incidents[0].id], failing=[incidents[2].id]
        ),
    )

    assert result["incident_ids"] == [str(incidents[0].id)]
    assert result["count"] == 1
    assert result["unchecked"] == 1
    assert result["checked"] == 2
    assert result["degraded"] is True


def test_resolved_incidents_are_never_scanned(monkeypatch):
    """Only a non-resolved incident can be paused, and the scan is capped."""
    incidents = [_Incident(models.IncidentStatus.RESOLVED) for _ in range(3)]

    result = _call(monkeypatch, incidents, lambda: _async_graph())

    assert result["count"] == 0
    assert result["checked"] == 0
    assert result["degraded"] is False


async def _async_graph(interrupted=(), failing=()):
    return _Graph(interrupted=interrupted, failing=failing)


def _no_model():
    from fastapi import HTTPException

    from sre_agent.cluster_context import UnauthorizedLLMConfigError

    exc = HTTPException(status_code=503, detail="Agent system unavailable")
    exc.__cause__ = UnauthorizedLLMConfigError("No model is set up for this cluster.")
    return exc


def test_without_a_model_the_recorded_status_says_what_is_waiting(monkeypatch):
    async def _boom():
        raise _no_model()

    waiting = _Incident(models.IncidentStatus.AWAITING_APPROVAL)
    result = _call(monkeypatch, [_Incident(), waiting], _boom)

    assert result["incident_ids"] == [str(waiting.id)]
    assert result["degraded"] is False


def test_with_nothing_open_no_agent_is_built(monkeypatch):
    def _never():
        raise AssertionError("the agent was built with nothing to check")

    result = _call(monkeypatch, [_Incident(models.IncidentStatus.RESOLVED)], _never)

    assert (result["count"], result["degraded"]) == (0, False)


def test_without_a_model_a_recorded_pause_is_still_not_readable(monkeypatch):
    from fastapi import HTTPException

    from sre_agent.api.v1 import mission_control

    async def _boom(cluster_id):
        raise _no_model()

    monkeypatch.setattr(mission_control, "get_agent_graph", _boom)

    def status(row_status):
        incident = _Incident(row_status)
        incident.cluster_id = uuid.uuid4()
        return asyncio.run(
            mission_control.get_incident_status(
                str(incident.id), user=object(), db=AsyncMock(), owned_incident=incident
            )
        )

    assert status(models.IncidentStatus.INVESTIGATING)["status"] == "NOT_STARTED"
    with pytest.raises(HTTPException):
        status(models.IncidentStatus.AWAITING_APPROVAL)


@pytest.mark.parametrize(("steps_left", "expected"), [((), "FINISHED"), (("planner",), "RUNNING")])
def test_a_run_with_no_step_left_is_not_still_running(monkeypatch, steps_left, expected):
    from sre_agent.api.v1 import mission_control

    state = _State(interrupted=False)
    state.values, state.next, state.created_at = {"incident_id": "x"}, steps_left, None

    async def _build(cluster_id):
        return SimpleNamespace(aget_state=AsyncMock(return_value=state))

    monkeypatch.setattr(mission_control, "get_agent_graph", _build)
    incident = _Incident()
    incident.cluster_id = uuid.uuid4()
    answer = asyncio.run(
        mission_control.get_incident_status(
            str(incident.id), user=object(), db=AsyncMock(), owned_incident=incident
        )
    )
    assert answer["status"] == expected


def test_a_status_poll_gives_its_connection_back_before_waiting_for_the_agent(monkeypatch):
    """Polls that kept a transaction open while the agent was built emptied the pool."""
    from sre_agent.api.v1 import mission_control

    order = []
    db = AsyncMock()
    db.commit.side_effect = lambda: order.append("connection returned")

    async def _build(cluster_id):
        order.append("agent built")
        raise _no_model()

    monkeypatch.setattr(mission_control, "get_agent_graph", _build)
    incident = _Incident()
    incident.cluster_id = uuid.uuid4()
    asyncio.run(
        mission_control.get_incident_status(
            str(incident.id), user=object(), db=db, owned_incident=incident
        )
    )

    assert order == ["connection returned", "agent built"]

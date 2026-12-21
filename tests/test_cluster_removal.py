#!/usr/bin/env python3
"""Removing a cluster deletes its whole record, so it waits for work to finish.

`DELETE /clusters/{id}` cascades through the ORM to the cluster's incidents,
jobs, SLOs and audit events. An investigation, a graph paused on an approver or
a remediation being applied would go on writing against rows that are gone, so
the route refuses with 409 while any of them is in flight and says which.

These call the route function directly, with the real `require_admin`, and
check the counting query as Postgres would receive it.
"""

import asyncio
import types
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from backend import crud, models
from sre_agent.api.v1 import clusters


def _user(role=models.UserRole.ADMIN):
    return types.SimpleNamespace(role=role, org_id=uuid.uuid4())


def _remove(monkeypatch, *, active=(0, 0), deleted=True, role=models.UserRole.ADMIN):
    calls = {"counted": 0, "deleted": 0}

    async def count_active_work(_db, _cluster_id):
        calls["counted"] += 1
        return active

    async def delete_cluster(_db, _cluster_id, _org_id):
        calls["deleted"] += 1
        return deleted

    monkeypatch.setattr(crud, "count_active_work", count_active_work)
    monkeypatch.setattr(crud, "delete_cluster", delete_cluster)
    coro = clusters.delete_cluster(uuid.uuid4(), user=_user(role), db=None, owned_cluster=None)
    try:
        return asyncio.run(coro), calls
    except HTTPException as exc:
        return exc, calls


def test_an_idle_cluster_is_removed(monkeypatch):
    result, calls = _remove(monkeypatch)
    assert result is None
    assert calls == {"counted": 1, "deleted": 1}


@pytest.mark.parametrize(
    "active, says",
    [
        ((1, 0), "1 incident still being investigated, awaiting approval or remediated"),
        ((0, 2), "2 investigation jobs queued or running"),
        ((3, 1), "3 incidents still being investigated, awaiting approval or remediated "
                 "and 1 investigation job queued or running"),
    ],
)
def test_work_in_flight_refuses_the_removal_and_says_what_is_running(monkeypatch, active, says):
    exc, calls = _remove(monkeypatch, active=active)
    assert isinstance(exc, HTTPException) and exc.status_code == 409
    assert says in exc.detail
    assert exc.detail.startswith("Not removed: ")
    assert calls["deleted"] == 0, "a refused removal must not delete anything"


def test_a_member_cannot_remove_a_cluster(monkeypatch):
    exc, calls = _remove(monkeypatch, role=models.UserRole.MEMBER)
    assert isinstance(exc, HTTPException) and exc.status_code == 403
    assert calls == {"counted": 0, "deleted": 0}


def test_a_cluster_that_vanished_meanwhile_is_a_404(monkeypatch):
    exc, _ = _remove(monkeypatch, deleted=False)
    assert isinstance(exc, HTTPException) and exc.status_code == 404


def test_in_flight_means_exactly_the_states_something_still_writes_from():
    """Settled states do not block: a cluster with resolved or failed history
    must stay removable, or no cluster that ever had an incident could be."""
    assert set(crud.ACTIVE_INCIDENT_STATUSES) == {"investigating", "awaiting_approval",
                                                  "remediation_in_progress"}
    assert set(crud.ACTIVE_JOB_STATUSES) == {"pending", "running"}
    every_incident_state = {s.value for s in models.IncidentStatus}
    every_job_state = {s.value for s in models.JobStatus}
    assert set(crud.ACTIVE_INCIDENT_STATUSES) <= every_incident_state
    assert set(crud.ACTIVE_JOB_STATUSES) <= every_job_state


class _RecordingDb:
    def __init__(self, answers):
        self.statements = []
        self._answers = list(answers)

    async def scalar(self, stmt):
        self.statements.append(stmt)
        return self._answers.pop(0)


def _sql(stmt):
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_the_count_is_scoped_to_the_cluster_and_its_live_states():
    cluster_id = uuid.uuid4()
    db = _RecordingDb([2, None])
    assert asyncio.run(crud.count_active_work(db, cluster_id)) == (2, 0)

    incidents, jobs = (_sql(s) for s in db.statements)
    assert "FROM incidents" in incidents and "FROM jobs" in jobs
    for sql in (incidents, jobs):
        assert "cluster_id = " in sql and cluster_id.hex in sql.replace("-", "")
    assert "status IN ('investigating', 'awaiting_approval', 'remediation_in_progress')" in incidents
    assert "status IN ('pending', 'running')" in jobs

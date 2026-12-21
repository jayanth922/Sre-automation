#!/usr/bin/env python3
"""Removing a cluster deletes its whole record, so it waits for work to finish.

`DELETE /clusters/{id}` deletes the cluster's incidents, jobs, SLOs and audit
rows with it. An investigation, a graph paused on an approver or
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


class _RecordingDB:
    """Records the tables `crud.delete_cluster` deletes from, in order."""

    def __init__(self, owned=True):
        self.owned = owned
        self.statements = []
        self.committed = False

    async def scalar(self, _stmt):
        return uuid.uuid4() if self.owned else None

    async def execute(self, stmt):
        self.statements.append(stmt)

    async def commit(self):
        self.committed = True


def _references_the_database_will_not_cascade():
    """(child, parent) for each foreign key into a cluster's rows with no ON DELETE CASCADE.

    Read from the models, so a table added later with such a key fails the
    test below until delete_cluster deletes it too. The migrations declare the
    same rules (jobs.incident_id, incident_timeline_events.incident_id and
    agent_audit_logs.cluster_id have none; run manifests, evidence and the
    approval tables cascade).
    """
    parents = {"clusters", "incidents", "jobs"}
    return {
        (table.name, fk.column.table.name)
        for table in models.Base.metadata.sorted_tables
        for fk in table.foreign_keys
        if fk.column.table.name in parents and (fk.ondelete or "").upper() != "CASCADE"
    }


def test_removal_deletes_what_the_database_will_not_cascade_children_first():
    # A cluster with an incident and its job came back 500 from Postgres: the
    # ORM cascade deleted the incident before the job that pointed at it.
    db = _RecordingDB()
    assert asyncio.run(crud.delete_cluster(db, uuid.uuid4(), uuid.uuid4())) is True
    order = [stmt.table.name for stmt in db.statements]
    refs = _references_the_database_will_not_cascade()
    assert ("jobs", "incidents") in refs and ("agent_audit_logs", "clusters") in refs
    for child, parent in sorted(refs):
        assert child in order, f"{child} points at {parent} with no cascade and is never deleted"
        assert order.index(child) < order.index(parent), f"{child} must go before {parent}"
    assert order[-1] == "clusters" and db.committed


def test_every_delete_is_scoped_to_the_cluster():
    cluster_id = uuid.uuid4()
    db = _RecordingDB()
    asyncio.run(crud.delete_cluster(db, cluster_id, uuid.uuid4()))
    for stmt in db.statements:
        compiled = stmt.compile(dialect=postgresql.dialect())
        assert stmt.whereclause is not None, f"unscoped DELETE FROM {stmt.table.name}"
        assert cluster_id in compiled.params.values(), f"{stmt.table.name} delete ignores the cluster"


def test_a_cluster_of_another_org_is_left_alone():
    db = _RecordingDB(owned=False)
    assert asyncio.run(crud.delete_cluster(db, uuid.uuid4(), uuid.uuid4())) is False
    assert db.statements == [] and not db.committed

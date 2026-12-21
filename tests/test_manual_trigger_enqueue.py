"""POST /clusters/{id}/trigger: a failed enqueue is reported, and the retry
the report asks for actually queues the investigation.

The endpoint used to log an enqueue failure and return the incident with a
200, so the console said "Investigation started" for an incident nothing would
ever work. A retry with the same title then hit the duplicate check, got the
same incident back, and still queued nothing."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import schemas
from sre_agent import job_worker
from sre_agent.api.v1 import incidents as incidents_module

ORG = uuid.uuid4()
CLUSTER = SimpleNamespace(id=uuid.uuid4(), org_id=ORG)
USER = SimpleNamespace(org_id=ORG)


class FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class FakeDB:
    """Answers the endpoint's one direct query: has this incident had a job?"""

    def __init__(self, had_job):
        self.had_job = had_job

    async def execute(self, _stmt):
        return FakeResult((uuid.uuid4(),) if self.had_job else None)


def _payload():
    return schemas.IncidentCreate(title="checkout 5xx", description=None, severity="high")


@pytest.fixture
def wired(monkeypatch):
    state = SimpleNamespace(existing=None, created=[], enqueued=[], enqueue_fails=False)

    async def get_cluster(db, cluster_id):
        return CLUSTER

    async def find_duplicate(db, cluster_id, title):
        return state.existing

    async def create_incident(db, payload, cluster_id):
        inc = SimpleNamespace(id=uuid.uuid4())
        state.created.append(inc)
        return inc

    async def enqueue_and_kick(**kw):
        if state.enqueue_fails:
            raise RuntimeError("database is locked")
        state.enqueued.append(kw["incident_id"])

    monkeypatch.setattr(incidents_module.crud, "get_cluster_by_id", get_cluster)
    monkeypatch.setattr(incidents_module.crud, "find_duplicate_incident", find_duplicate)
    monkeypatch.setattr(incidents_module.crud, "create_incident", create_incident)
    monkeypatch.setattr(job_worker, "enqueue_and_kick", enqueue_and_kick)
    return state


async def _trigger(db):
    return await incidents_module.trigger_incident(
        cluster_id=CLUSTER.id, payload=_payload(), user=USER, db=db
    )


@pytest.mark.asyncio
async def test_a_failed_enqueue_is_a_503_not_investigation_started(wired):
    wired.enqueue_fails = True

    with pytest.raises(HTTPException) as err:
        await _trigger(FakeDB(had_job=False))

    assert err.value.status_code == 503
    assert "could not be queued" in err.value.detail
    assert len(wired.created) == 1, "the incident row itself was recorded"


@pytest.mark.asyncio
async def test_the_retry_queues_the_incident_that_never_got_a_job(wired):
    wired.existing = SimpleNamespace(id=uuid.uuid4())

    returned = await _trigger(FakeDB(had_job=False))

    assert returned is wired.existing
    assert wired.created == []
    assert wired.enqueued == [wired.existing.id]


@pytest.mark.asyncio
async def test_a_duplicate_that_already_had_a_job_is_not_reinvestigated(wired):
    """Enqueue only deduplicates pending or running jobs, so queueing again
    after a finished investigation would start a second one."""
    wired.existing = SimpleNamespace(id=uuid.uuid4())

    returned = await _trigger(FakeDB(had_job=True))

    assert returned is wired.existing
    assert wired.enqueued == []


@pytest.mark.asyncio
async def test_a_new_incident_is_queued(wired):
    returned = await _trigger(FakeDB(had_job=False))

    assert wired.enqueued == [returned.id]

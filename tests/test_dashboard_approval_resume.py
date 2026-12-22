"""An action approved on the dashboard resumes under its run's identity, and its
cost and trace are folded into that run, as a Slack approval's are.

The dashboard endpoint built its own run config without the identity and never
recorded the resumed half, so the calls made after the approval belonged to no
run: the second rehearsal's trial cost came out below the spend ledger's.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import models
from sre_agent import agent_runtime, approval_flow, tracing
from sre_agent.api.v1 import mission_control

ORG, CLUSTER, INCIDENT, APPROVAL, USER, JOB = (uuid.uuid4() for _ in range(6))
THREAD = "thread-1"
REPORT = {"actions": [{"action_type": "rollback", "target": "checkout-service"}]}
ACTION_HASH = approval_flow.compute_action_hash(REPORT)
PAUSED = {
    "metadata": {
        "root_trace_id": "trace-1",
        "run_manifest_id": "manifest-1",
        "job_id": str(JOB),
    }
}


class _Db:
    def __init__(self):
        self.incident = SimpleNamespace(
            id=INCIDENT,
            cluster_id=CLUSTER,
            status=models.IncidentStatus.AWAITING_APPROVAL,
        )
        self.approval = SimpleNamespace(
            id=APPROVAL,
            status=models.ApprovalStatus.PENDING,
            action_hash=ACTION_HASH,
            thread_id=THREAD,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        self.writes = []

    async def execute(self, statement):
        if not statement.is_select:
            self.writes.append(statement)
            return SimpleNamespace(rowcount=1)
        entity = statement.column_descriptions[0]["entity"]
        row = self.incident if entity is models.Incident else self.approval
        return SimpleNamespace(scalar_one_or_none=lambda: row)

    async def commit(self):
        return None

    async def rollback(self):
        return None


class _Graph:
    def __init__(self, error=None):
        self.error = error
        self.resumed_under = None

    async def aget_state(self, _config):
        payload = {
            "type": "approval_required",
            "approval_request_id": str(APPROVAL),
            "thread_id": THREAD,
            "action_hash": ACTION_HASH,
            "report": REPORT,
        }
        return SimpleNamespace(
            values=PAUSED,
            tasks=(SimpleNamespace(interrupts=(SimpleNamespace(value=payload),)),),
        )

    async def ainvoke(self, _command, config):
        self.resumed_under = config
        if self.error:
            raise self.error
        return {"metadata": {"act_report": {}}}


@pytest.fixture
def approve(monkeypatch):
    monkeypatch.setenv("CHECKPOINTER_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_TRACING", "false")
    recorded = []

    async def allow(_user):
        return None

    async def record(state, **kwargs):
        recorded.append((state, kwargs))

    @asynccontextmanager
    async def trace_run(*_args, **_kwargs):
        yield SimpleNamespace(set_output=lambda _output: None)

    monkeypatch.setattr(mission_control, "require_admin", allow)
    monkeypatch.setattr(mission_control, "durable_checkpointer_configured", lambda: True)
    monkeypatch.setattr(mission_control, "record_resumed_run", record)
    monkeypatch.setattr(tracing, "trace_run", trace_run)

    def run(graph, approved_by="human"):
        context = SimpleNamespace(
            organization_id=str(ORG),
            cluster_id=str(CLUSTER),
            environment="production",
            org_langfuse_credentials=lambda: None,
        )

        async def runtime(_cluster_id):
            return SimpleNamespace(graph=graph, context=context)

        monkeypatch.setattr(agent_runtime, "get_agent_runtime", runtime)
        db = _Db()
        run.db = db
        return asyncio.run(
            mission_control.approve_incident_action(
                str(INCIDENT),
                SimpleNamespace(
                    approval_request_id=APPROVAL,
                    action_hash=ACTION_HASH,
                    approved_by=approved_by,
                ),
                SimpleNamespace(id=USER, org_id=ORG),
                db,
                db.incident,
            )
        )

    run.recorded = recorded
    return run


def test_the_resumed_half_carries_the_identity_of_the_run_it_resumes(approve):
    graph = _Graph()
    assert approve(graph)["status"] == "RESUMED"

    metadata = graph.resumed_under["metadata"]
    assert graph.resumed_under["configurable"]["thread_id"] == THREAD
    for key, value in PAUSED["metadata"].items():
        assert metadata[key] == value
    assert metadata["incident_id"] == str(INCIDENT)
    # The one thing that tells the two approval surfaces apart.
    assert "dashboard-approval" in str(metadata)
    assert "slack-approval" not in str(metadata)


def test_the_resumed_half_is_folded_into_the_paused_job(approve):
    approve(_Graph())
    assert approve.recorded == [
        (PAUSED, {"approval_request_id": str(APPROVAL), "status": "success"})
    ]


def test_a_remediation_that_crashes_is_recorded_as_one(approve):
    with pytest.raises(HTTPException) as failed:
        approve(_Graph(error=RuntimeError("worker gone")))
    assert failed.value.status_code == 500
    assert approve.recorded == [
        (
            PAUSED,
            {
                "approval_request_id": str(APPROVAL),
                "status": "error",
                "error_type": "RuntimeError",
            },
        )
    ]


def _decided_by(db):
    """The `decided_by` the approval CAS wrote."""
    (cas,) = [w for w in db.writes if w.table.name == "approval_requests"]
    params = cas.compile().params
    assert params["status"] == models.ApprovalStatus.APPROVED
    return params["decided_by"]


@pytest.mark.parametrize("approved_by", ["human", "harness"])
def test_the_approval_row_records_who_decided(approve, approved_by):
    """The harness signs in as an admin account, so the approver alone reads as
    a person's decision; the row says which it was."""
    approve(_Graph(), approved_by=approved_by)
    assert _decided_by(approve.db) == approved_by

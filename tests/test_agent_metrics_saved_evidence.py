"""/agent-metrics after the in-memory recorders lost the run.

The recorders behind a run's cost, tokens and trace completeness live in the
API process, so a restart emptied them and the why panel could only say the
run was not here. The run had already saved both summaries on its job row
(``result`` when it finished or paused for approval, ``last_error`` when it
failed). The route now falls back to the newest saved one and says so in
``evidence_source``.
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from sre_agent.api.v1 import mission_control
from sre_agent.api.v1.mission_control import SAVED_EVIDENCE_JOBS, saved_run_evidence

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
ACCOUNTING = {"complete": True, "calls": 7, "cost_usd": 0.42, "tokens": {"total": 9000}}
TRACE = {"complete": True, "completeness_reasons": [], "root_trace_id": "trace-1", "spans": 12}


def job(result=None, last_error=None, status="completed", completed=T0, created=T0):
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=SimpleNamespace(value=status),
        result=None if result is None else (result if isinstance(result, str) else json.dumps(result)),
        last_error=None if last_error is None else (last_error if isinstance(last_error, str) else json.dumps(last_error)),
        created_at=created,
        completed_at=completed,
    )


# --------------------------------------------------------- saved_run_evidence


def test_a_finished_run_is_read_from_result():
    j = job({"summary": "x", "model_accounting": ACCOUNTING, "trace_completeness": TRACE, "accounting_scope": "whole_run"})
    got = saved_run_evidence(j)
    assert got["model_accounting"] == ACCOUNTING
    assert got["trace_completeness"] == TRACE
    assert got["source"] == {
        "kind": "job_record",
        "job_id": str(j.id),
        "job_status": "completed",
        "column": "result",
        "created_at": T0.isoformat(),
        "completed_at": T0.isoformat(),
        "accounting_scope": "whole_run",
        "resumed_after_approval": False,
    }
    assert "after_approval" not in got


def test_a_failed_run_is_read_from_last_error():
    j = job(result=None, last_error={"error": "boom", "model_accounting": ACCOUNTING, "trace_completeness": None}, status="failed")
    got = saved_run_evidence(j)
    assert got["source"]["column"] == "last_error"
    assert got["source"]["job_status"] == "failed"
    assert got["model_accounting"] == ACCOUNTING
    assert got["trace_completeness"] is None


def test_a_result_without_summaries_falls_through_to_last_error():
    j = job(result={"summary": "x"}, last_error={"trace_completeness": TRACE})
    assert saved_run_evidence(j)["source"]["column"] == "last_error"


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", "null", json.dumps({"summary": "nothing saved"})])
def test_nothing_usable_is_none(raw):
    assert saved_run_evidence(job(result=raw, last_error=raw)) is None


def test_a_run_split_at_approval_carries_both_halves():
    after_a = {"complete": True, "calls": 2, "cost_usd": 0.05}
    after_t = {"complete": False, "completeness_reasons": ["missing_span:llm"]}
    j = job(
        {
            "model_accounting": ACCOUNTING,
            "trace_completeness": TRACE,
            "model_accounting_after_approval": after_a,
            "trace_completeness_after_approval": after_t,
            "accounting_scope": "split_at_approval",
            "resumed_after_approval": {"approval_request_id": "r1", "status": "success"},
        }
    )
    got = saved_run_evidence(j)
    assert got["source"]["accounting_scope"] == "split_at_approval"
    assert got["source"]["resumed_after_approval"] is True
    assert got["after_approval"] == {"model_accounting": after_a, "trace_completeness": after_t}


def test_a_paused_job_with_no_completion_time_says_so():
    got = saved_run_evidence(job({"model_accounting": ACCOUNTING}, completed=None))
    assert got["source"]["completed_at"] is None
    assert got["source"]["created_at"] == T0.isoformat()


# --------------------------------------------------------------- the route


class _Rows:
    def __init__(self, jobs):
        self._jobs = jobs

    def scalars(self):
        return SimpleNamespace(all=lambda: list(self._jobs))


class _Db:
    def __init__(self, jobs):
        self.jobs = jobs
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _Rows(self.jobs)


def _patch_recorders(monkeypatch, *, roots=()):
    from sre_agent import model_accounting, observability, trace_evidence

    class AccountingRecorder:
        def summary(self, **filters):
            return {"complete": False, "completeness_reasons": ["no_model_calls_recorded"], "calls": 0, "filters": filters}

    class TraceRecorder:
        def root_trace_ids(self, *, incident_id=None):
            return tuple(roots)

        def summary(self, *, root_trace_id, model_accounting):
            return {"complete": True, "root_trace_id": root_trace_id, "live": True}

    class NodeRecorder:
        def summary(self, incident_id):
            return {"nodes": {}, "total_runs": 0}

    async def ledger(incident_id):
        return {"available": True, "incident_spent_usd": 0.5}

    monkeypatch.setattr(model_accounting, "get_model_accounting_recorder", lambda: AccountingRecorder())
    monkeypatch.setattr(trace_evidence, "get_run_trace_recorder", lambda: TraceRecorder())
    monkeypatch.setattr(observability, "get_recorder", lambda: NodeRecorder())
    monkeypatch.setattr(mission_control, "_incident_spend_ledger", ledger)


def _incident():
    return SimpleNamespace(id=uuid.uuid4(), cluster_id=uuid.uuid4())


def _call(db, incident):
    return asyncio.run(
        mission_control.get_incident_agent_metrics(str(incident.id), user=None, db=db, owned_incident=incident)
    )


def test_a_live_trace_wins_and_the_database_is_not_read(monkeypatch):
    _patch_recorders(monkeypatch, roots=("trace-old", "trace-new"))
    out = _call(None, _incident())  # db=None: touching it would raise
    assert out["evidence_source"] == {"kind": "live_recorder", "root_trace_id": "trace-new"}
    assert out["trace_completeness"]["live"] is True
    assert "after_approval" not in out


def test_after_a_restart_the_saved_summary_is_served(monkeypatch):
    _patch_recorders(monkeypatch)
    running = job(result=None, status="running", completed=None)
    saved = job({"model_accounting": ACCOUNTING, "trace_completeness": TRACE, "accounting_scope": "whole_run"})
    db = _Db([running, saved])
    incident = _incident()
    out = _call(db, incident)

    assert out["model_accounting"] == ACCOUNTING
    assert out["trace_completeness"] == TRACE
    src = out["evidence_source"]
    assert src["kind"] == "job_record" and src["job_id"] == str(saved.id)
    assert src["newer_jobs_without_record"] == 1
    assert out["spend_ledger"]["incident_spent_usd"] == 0.5

    sql = str(db.statements[0].compile(dialect=postgresql.dialect()))
    params = db.statements[0].compile(dialect=postgresql.dialect()).params
    assert "jobs.incident_id = %(incident_id_1)s" in sql
    assert "jobs.cluster_id = %(cluster_id_1)s" in sql
    assert params["incident_id_1"] == incident.id and params["cluster_id_1"] == incident.cluster_id
    assert "ORDER BY jobs.created_at DESC, jobs.id DESC" in sql
    assert params["param_1"] == SAVED_EVIDENCE_JOBS


def test_the_split_halves_reach_the_response(monkeypatch):
    _patch_recorders(monkeypatch)
    after = {"model_accounting": {"complete": True, "calls": 1, "cost_usd": 0.01}}
    saved = job(
        {
            "model_accounting": ACCOUNTING,
            "trace_completeness": TRACE,
            "model_accounting_after_approval": after["model_accounting"],
            "accounting_scope": "split_at_approval",
        }
    )
    out = _call(_Db([saved]), _incident())
    assert out["after_approval"] == {"model_accounting": after["model_accounting"], "trace_completeness": None}
    assert out["evidence_source"]["accounting_scope"] == "split_at_approval"


def test_a_saved_trace_without_accounting_keeps_the_incident_scoped_accounting(monkeypatch):
    _patch_recorders(monkeypatch)
    out = _call(_Db([job(last_error={"trace_completeness": TRACE}, status="failed")]), _incident())
    assert out["trace_completeness"] == TRACE
    assert out["model_accounting"]["completeness_reasons"] == ["no_model_calls_recorded"]
    assert out["evidence_source"]["column"] == "last_error"


def test_nothing_anywhere_says_none_and_keeps_the_reason(monkeypatch):
    _patch_recorders(monkeypatch)
    incident = _incident()
    out = _call(_Db([job(result={"summary": "x"})]), incident)
    assert out["evidence_source"] == {"kind": "none"}
    assert out["trace_completeness"]["completeness_reasons"] == ["root_trace_not_recorded"]
    assert out["model_accounting"]["filters"] == {"incident_id": str(incident.id)}

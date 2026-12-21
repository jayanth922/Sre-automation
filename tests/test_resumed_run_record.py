"""An approved remediation's cost and trace land on the job its investigation
paused, without overwriting the investigation's half."""

import asyncio
import json
import uuid

import pytest

from sre_agent import approval_flow, model_accounting, trace_evidence

ROOT = "trace-resumed"
JOB = uuid.uuid4()


@pytest.fixture(autouse=True)
def _reset(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_ACCOUNTING_PATH", str(tmp_path / "accounting.jsonl"))
    monkeypatch.setenv("TRACE_EVIDENCE_PATH", str(tmp_path / "trace.jsonl"))
    _restart()


def _restart():
    model_accounting.get_model_accounting_recorder().reset()
    trace_evidence.get_run_trace_recorder().reset()


def _call(call_id, cost):
    model_accounting.get_model_accounting_recorder().record(
        {
            "call_id": call_id,
            "trace": {"root_trace_id": ROOT, "incident_id": "incident-1"},
            "routing": {"fallback_from": None},
            "completeness_reasons": [],
            "cost_usd": cost,
            "tokens": {"input": 10, "output": 4, "total": 14},
            "latency_ms": 5.0,
        }
    )


def _pause():
    """What the alert path persists when the run stops at the approval gate."""
    accounting = model_accounting.get_model_accounting_recorder()
    traces = trace_evidence.get_run_trace_recorder()
    traces.start_run(
        root_trace_id=ROOT, run_manifest_id="m-1", incident_id="incident-1", job_id=str(JOB)
    )
    _call("investigate", 0.5)
    accounting.finalize_trace(ROOT, status="success")
    traces.finish_run(ROOT, status="success")
    summary = accounting.summary(root_trace_id=ROOT)
    return {
        "summary": "rollback proposed",
        "model_accounting": summary,
        "trace_completeness": traces.summary(root_trace_id=ROOT, model_accounting=summary),
    }


def _fold(paused, status="success", error_type=None):
    approval_flow.finish_resumed_run(ROOT, status=status, error_type=error_type)
    return approval_flow.fold_resumed_run(
        paused,
        root_trace_id=ROOT,
        approval_request_id="approval-1",
        status=status,
        error_type=error_type,
    )


def test_the_job_record_covers_the_remediation_an_approval_resumed():
    paused = _pause()
    _call("runbook_writer", 0.25)

    record = _fold(paused)

    assert record["accounting_scope"] == "whole_run"
    assert record["model_accounting"]["calls"] == 2
    assert record["model_accounting"]["cost_usd"] == 0.75
    assert record["trace_completeness"]["cost_usd"] == 0.75
    assert record["summary"] == "rollback proposed"
    assert record["resumed_after_approval"] == {
        "approval_request_id": "approval-1",
        "status": "success",
        "error_type": None,
    }
    # The paused record is folded into a copy, not edited in place.
    assert paused["model_accounting"]["calls"] == 1


def test_a_restart_before_approval_keeps_the_paused_cost_beside_the_resumed_one():
    paused = _pause()
    _restart()
    _call("runbook_writer", 0.25)

    record = _fold(paused)

    assert record["accounting_scope"] == "split_at_approval"
    assert record["model_accounting"] == paused["model_accounting"]
    assert record["model_accounting"]["cost_usd"] == 0.5
    assert record["model_accounting_after_approval"]["calls"] == 1
    assert record["model_accounting_after_approval"]["cost_usd"] == 0.25
    assert "trace_completeness_after_approval" in record


def test_a_failed_resume_marks_the_whole_run_failed():
    paused = _pause()
    _call("runbook_writer", 0.25)

    record = _fold(paused, status="error", error_type="RuntimeError")

    accounting = record["model_accounting"]
    assert accounting["complete"] is False
    assert f"{ROOT}:trace_failed" in accounting["completeness_reasons"]
    assert accounting["cost_usd"] is None
    assert "root_span_failed" in record["trace_completeness"]["completeness_reasons"]
    assert record["resumed_after_approval"]["error_type"] == "RuntimeError"


def test_continuity_is_the_exact_records_the_summary_hashed():
    recorder = model_accounting.get_model_accounting_recorder()
    empty = recorder.summary(root_trace_id=ROOT)
    assert recorder.continues(empty, root_trace_id=ROOT)

    paused = _pause()["model_accounting"]
    _call("runbook_writer", 0.25)
    assert recorder.continues(paused, root_trace_id=ROOT)
    assert not recorder.continues({**paused, "records_sha256": "0" * 64}, root_trace_id=ROOT)
    assert not recorder.continues({**paused, "calls": 3}, root_trace_id=ROOT)
    assert not recorder.continues(None, root_trace_id=ROOT)


class _Job:
    def __init__(self, result):
        self.id = JOB
        self.result = result


class _Session:
    def __init__(self, job):
        self.job = job
        self.written = None
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement):
        if statement.is_select:
            job = self.job

            class _Rows:
                def scalar_one_or_none(self):
                    return job

            return _Rows()
        self.written = statement.compile().params["result"]

    async def commit(self):
        self.committed = True


def test_the_folded_record_is_written_to_the_paused_job(monkeypatch):
    from backend import database

    paused = _pause()
    session = _Session(_Job(json.dumps(paused)))
    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)
    _call("runbook_writer", 0.25)

    asyncio.run(
        approval_flow.record_resumed_run(
            {"metadata": {"root_trace_id": ROOT, "job_id": str(JOB)}},
            approval_request_id="approval-1",
            status="success",
        )
    )

    assert session.committed
    written = json.loads(session.written)
    assert written["accounting_scope"] == "whole_run"
    assert written["model_accounting"]["cost_usd"] == 0.75


def test_failing_to_record_the_resumed_run_does_not_fail_the_approval(monkeypatch):
    from backend import database

    _pause()

    def unavailable():
        raise ConnectionError("database down")

    monkeypatch.setattr(database, "AsyncSessionLocal", unavailable)
    asyncio.run(
        approval_flow.record_resumed_run(
            {"metadata": {"root_trace_id": ROOT, "job_id": str(JOB)}},
            approval_request_id="approval-1",
            status="success",
        )
    )
    # The resumed half is still closed, so the live metrics see it finished.
    finalizations = [
        json.loads(line)
        for line in open(model_accounting._artifact_path(), encoding="utf-8")
        if '"trace_finalization"' in line
    ]
    assert len(finalizations) == 2

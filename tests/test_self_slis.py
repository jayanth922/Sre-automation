"""Sentinel's own SLIs: each terminal investigation is counted once, after it commits.

The investigation SLO reads these counters, so a write site that forgets to
report makes failures invisible, and one that reports a retry as an outcome
makes them look worse than they are.
"""

import ast
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from prometheus_client import REGISTRY

from backend import models
from sre_agent import job_store, self_slis
from test_investigation_failure_path import (
    _IdentityMapSession,
    _RecordingSession,
    _running_job,
)

JobStatus = models.JobStatus
SRC = Path(__file__).resolve().parents[1] / "src" / "sre_agent"


def _snapshot():
    snap = {
        outcome: REGISTRY.get_sample_value(
            "sentinel_investigations_finished_total", {"outcome": outcome}
        )
        for outcome in self_slis.INVESTIGATION_OUTCOMES
    }
    snap["diagnosed"] = REGISTRY.get_sample_value(
        "sentinel_time_to_diagnosis_seconds_count"
    )
    snap["diagnosed_in_time"] = REGISTRY.get_sample_value(
        "sentinel_time_to_diagnosis_seconds_bucket", {"le": "900.0"}
    )
    return snap


class _Moved:
    """What the SLI counters did across a block, as {series: increase}."""

    def __enter__(self):
        self._before = _snapshot()
        return self

    def __exit__(self, *exc):
        after = _snapshot()
        self.by = {
            key: after[key] - self._before[key]
            for key in after
            if after[key] != self._before[key]
        }


def test_every_series_an_slo_reads_exists_before_its_first_event():
    """rate() cannot see a counter's first increment if the series starts at 1."""
    for value in _snapshot().values():
        assert value is not None


def _fail(job, **kwargs):
    return asyncio.run(
        job_store.fail_job(
            _IdentityMapSession(job), job.id, worker_id="worker-a", error="boom", **kwargs
        )
    )


def test_a_retry_is_not_an_outcome():
    job = _running_job(attempt_count=1)
    with _Moved() as moved:
        _fail(job)
    assert job.status == JobStatus.PENDING
    assert moved.by == {}


def test_each_terminal_failure_counts_once_by_its_status():
    with _Moved() as moved:
        _fail(_running_job(attempt_count=3))
        _fail(_running_job(attempt_count=1), retryable=False)
        cancelled = _running_job(attempt_count=1)
        cancelled.cancel_requested_at = datetime.now(timezone.utc)
        _fail(cancelled)
    assert moved.by == {"dead_letter": 1, "failed": 1, "cancelled": 1}


def test_other_job_types_are_not_investigations():
    job = _running_job(attempt_count=3)
    job.job_type = models.JobType.REMEDIATION
    with _Moved() as moved:
        _fail(job)
    assert job.status == JobStatus.DEAD_LETTER
    assert moved.by == {}


class _BatchSession:
    """`select(...)` returning a batch of jobs, for the reaper and bulk cancel."""

    def __init__(self, jobs):
        self._jobs = jobs
        self.commits = 0

    async def execute(self, _stmt):
        jobs = self._jobs
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: list(jobs), first=lambda: jobs[0])
        )

    async def commit(self):
        self.commits += 1

    async def refresh(self, _obj):
        return None


def test_the_reaper_counts_dead_letters_not_requeues():
    jobs = [_running_job(attempt_count=3), _running_job(attempt_count=1)]
    with _Moved() as moved:
        assert asyncio.run(job_store.reclaim_expired_leases(_BatchSession(jobs))) == 2
    assert [job.status for job in jobs] == [JobStatus.DEAD_LETTER, JobStatus.PENDING]
    assert moved.by == {"dead_letter": 1}


def test_a_cancel_counts_only_the_jobs_it_retires():
    pending = _running_job(attempt_count=0)
    pending.status = JobStatus.PENDING
    running = _running_job(attempt_count=1)  # fail_job counts this one later
    with _Moved() as moved:
        asyncio.run(
            job_store.cancel_incident_investigations(
                _BatchSession([pending, running]), uuid.uuid4()
            )
        )
        single = _running_job(attempt_count=0)
        single.status = JobStatus.PENDING
        asyncio.run(job_store.request_job_cancel(_BatchSession([single]), single.id))
    assert moved.by == {"cancelled": 2}


def test_the_runtime_failure_path_counts_once_whichever_write_lands():
    from sre_agent.agent_runtime import record_investigation_job_failure

    via_queue = _running_job(attempt_count=3)
    leaseless = _running_job(attempt_count=1)
    leaseless.lease_owner = None
    reclaimed = _running_job(attempt_count=1)
    reclaimed.lease_owner = None
    reclaimed.status = JobStatus.PENDING
    with _Moved() as moved:
        for job in (via_queue, leaseless, reclaimed):
            asyncio.run(
                record_investigation_job_failure(_RecordingSession(job), job.id, "boom")
            )
    assert [via_queue.status, leaseless.status, reclaimed.status] == [
        JobStatus.DEAD_LETTER,
        JobStatus.FAILED,
        JobStatus.PENDING,
    ]
    assert moved.by == {"dead_letter": 1, "failed": 1}


class _RowSession:
    def __init__(self, row=None, error=None):
        self._row, self._error = row, error

    async def execute(self, _stmt):
        if self._error:
            raise self._error
        return SimpleNamespace(first=lambda: self._row)


def _report(status, row=None, error=None):
    from sre_agent.agent_runtime import report_investigation_success

    asyncio.run(
        report_investigation_success(_RowSession(row, error), uuid.uuid4(), status)
    )


def test_a_success_is_timed_from_enqueue_by_the_row_itself():
    enqueued = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
    with _Moved() as moved:
        _report(
            JobStatus.COMPLETED,
            SimpleNamespace(created_at=enqueued, completed_at=enqueued + timedelta(minutes=14)),
        )
    assert moved.by == {"completed": 1, "diagnosed": 1, "diagnosed_in_time": 1}
    with _Moved() as moved:
        # Naive, as some drivers return it: still UTC, still timed.
        _report(
            JobStatus.COMPLETED,
            SimpleNamespace(
                created_at=enqueued.replace(tzinfo=None),
                completed_at=enqueued + timedelta(minutes=16),
            ),
        )
    assert moved.by == {"completed": 1, "diagnosed": 1}


def test_a_degraded_run_or_an_unreadable_row_still_counts_its_outcome():
    with _Moved() as moved:
        _report(JobStatus.DEGRADED, SimpleNamespace(created_at=None, completed_at=None))
        _report(JobStatus.COMPLETED, error=RuntimeError("connection reset"))
    assert moved.by == {"degraded": 1, "completed": 1}


def test_a_non_terminal_status_is_refused_quietly():
    with _Moved() as moved:
        self_slis.investigation_finished(JobStatus.RUNNING)
        self_slis.investigation_finished("pending")
    assert moved.by == {}


_TERMINAL = {"COMPLETED", "DEGRADED", "FAILED", "CANCELLED", "DEAD_LETTER"}


def _writes_terminal_status(node):
    for child in ast.walk(node):
        if isinstance(child, ast.Assign):
            targets = [t for t in child.targets if isinstance(t, ast.Attribute)]
            value = child.value
            if (
                any(t.attr == "status" for t in targets)
                and isinstance(value, ast.Attribute)
                and value.attr in _TERMINAL
            ):
                return True
    return False


def _reports(node):
    return any(
        isinstance(child, ast.Attribute) and child.attr == "investigation_finished"
        for child in ast.walk(node)
    )


def test_every_job_store_terminal_write_reports_its_outcome():
    tree = ast.parse((SRC / "job_store.py").read_text(encoding="utf-8"))
    writers = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _writes_terminal_status(node)
    ]
    assert {node.name for node in writers} >= {"fail_job", "reclaim_expired_leases"}
    silent = [node.name for node in writers if not _reports(node)]
    assert silent == [], f"terminal status written without an SLI report: {silent}"


def test_the_slo_selects_the_webhook_route_the_app_serves():
    from sre_agent.agent_runtime import app

    assert self_slis.WEBHOOK_HANDLER in {route.path for route in app.routes}

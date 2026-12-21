#!/usr/bin/env python3
"""Background worker that claims and executes durable investigation leases."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from typing import Any, Optional

from backend import database
from sre_agent.durable_jobs import (
    DurableJob,
    DurableJobError,
    default_lease_seconds,
)
from sre_agent.job_store import (
    claim_jobs,
    fail_job,
    heartbeat_job,
)

logger = logging.getLogger(__name__)

_WORKER_TASK: Optional[asyncio.Task] = None
_STOP = asyncio.Event()


def _worker_id() -> str:
    configured = os.getenv("JOB_WORKER_ID", "").strip()
    if configured:
        return configured
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _poll_interval() -> float:
    try:
        return max(0.2, float(os.getenv("JOB_WORKER_POLL_SECONDS", "2")))
    except ValueError:
        return 2.0


def _batch_size() -> int:
    try:
        return max(1, int(os.getenv("JOB_WORKER_BATCH_SIZE", "2")))
    except ValueError:
        return 2


async def _renew_job_lease(
    job_id: uuid.UUID,
    *,
    worker_id: str,
    lease_seconds: int,
    stop: asyncio.Event,
    renewal_interval: Optional[float] = None,
) -> None:
    """Keep a claimed lease alive until execution finishes or ownership is lost."""
    interval = renewal_interval or max(1.0, lease_seconds / 3)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            pass
        async with database.AsyncSessionLocal() as db:
            await heartbeat_job(
                db,
                job_id,
                worker_id=worker_id,
                lease_seconds=lease_seconds,
            )


async def execute_claimed_job(job: DurableJob, *, worker_id: str) -> None:
    """Run one claimed investigation job.

    ``run_incident_investigation`` owns the successful terminal transition: it
    has the incident status, verification outcome, audit result, trace summary,
    and dashboard payload needed to write the job atomically. The queue worker
    only owns the lease while that call is running and records exceptions that
    escape it. Completing the row here as well would create two completion
    owners and make the worker race (or reject) the rich runtime result.
    """
    from sre_agent.incident_runner import run_incident_investigation

    payload = job.payload
    handler = payload.get("handler")
    if handler != "run_graph_background_saas":
        raise DurableJobError(f"unsupported job handler: {handler}")

    incident_id = uuid.UUID(str(payload["incident_id"]))
    cluster_id = uuid.UUID(str(payload["cluster_id"]))
    alert_name = str(payload.get("alert_name") or "unknown")

    lease_seconds = default_lease_seconds()
    async with database.AsyncSessionLocal() as db:
        await heartbeat_job(
            db,
            job.id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )

    stop_renewal = asyncio.Event()
    run_task = asyncio.create_task(
        run_incident_investigation(
            incident_id=incident_id,
            cluster_id=cluster_id,
            alert_name=alert_name,
            job_id=job.id,
            alert_labels=payload.get("alert_labels") or {},
            alert_annotations=payload.get("alert_annotations") or {},
            alert_starts_at=payload.get("alert_starts_at"),
            alert_severity=payload.get("alert_severity") or "warning",
            organization_id=(
                str(job.organization_id) if job.organization_id is not None else None
            ),
            admission_owner=worker_id,
        )
    )
    renewal_task = asyncio.create_task(
        _renew_job_lease(
            job.id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            stop=stop_renewal,
        )
    )
    try:
        done, _ = await asyncio.wait(
            {run_task, renewal_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if renewal_task in done:
            renewal_error = renewal_task.exception()
            if renewal_error is not None:
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
                raise DurableJobError(
                    f"job lease renewal failed: {renewal_error}"
                ) from renewal_error
            if not run_task.done():
                run_task.cancel()
                await asyncio.gather(run_task, return_exceptions=True)
                raise DurableJobError("job lease renewal stopped before execution")
        await run_task
    finally:
        stop_renewal.set()
        await asyncio.gather(renewal_task, return_exceptions=True)


async def _execute_and_finalize(job: DurableJob, owner: str) -> None:
    """Run one claimed job, recording a failure rather than raising.

    One member of a claimed batch must never take its siblings down with it,
    so every exception is turned into `fail_job` here.
    """
    if _STOP.is_set():
        return
    try:
        await execute_claimed_job(job, worker_id=owner)
        return
    except DurableJobError as exc:
        logger.warning("Job %s cancelled or lost lease: %s", job.id, exc)
        error = str(exc)
    except Exception as exc:  # noqa: BLE001 - recorded on the job, not raised
        logger.exception("Job %s failed: %s", job.id, exc)
        error = str(exc)
    async with database.AsyncSessionLocal() as db:
        try:
            await fail_job(db, job.id, worker_id=owner, error=error)
        except DurableJobError:
            pass


async def worker_loop(worker_id: Optional[str] = None) -> None:
    owner = worker_id or _worker_id()
    logger.info("Durable job worker started as %s", owner)
    was_halted = False
    while not _STOP.is_set():
        try:
            from sre_agent.spend_guard import investigations_halted

            # The spend kill switch: queued investigations stay PENDING and
            # are claimed after `resume`. An unreadable ledger reads as a
            # halt, since every model call would be refused anyway.
            halt = investigations_halted()
            if halt is not None:
                if not was_halted:
                    logger.warning(
                        "Durable job worker %s paused: model spend is halted (%s)",
                        owner,
                        halt.get("reason") or "no reason given",
                    )
                    was_halted = True
                try:
                    await asyncio.wait_for(_STOP.wait(), timeout=_poll_interval())
                except asyncio.TimeoutError:
                    pass
                continue
            if was_halted:
                logger.info("Durable job worker %s resumed: model spend is no longer halted", owner)
                was_halted = False

            from sre_agent.concurrency import get_admission_controller

            admission = get_admission_controller()
            available = int(admission.stats()["available"])
            if available < 1:
                try:
                    await asyncio.wait_for(_STOP.wait(), timeout=_poll_interval())
                except asyncio.TimeoutError:
                    pass
                continue

            async with database.AsyncSessionLocal() as db:
                claimed = await claim_jobs(
                    db,
                    worker_id=owner,
                    limit=min(_batch_size(), available),
                    lease_seconds=default_lease_seconds(),
                )
            if not claimed:
                try:
                    await asyncio.wait_for(_STOP.wait(), timeout=_poll_interval())
                except asyncio.TimeoutError:
                    pass
                continue
            # Every job in the batch is already RUNNING with a lease that
            # started ticking at claim time, but only `execute_claimed_job`
            # starts a job's lease renewal. Awaiting them one at a time left
            # the rest of the batch holding leases nobody was renewing: an
            # investigation runs for minutes, the queued siblings' 60s leases
            # expired, and when their turn finally came the opening
            # `heartbeat_job` raised "lease expired" and failed them into a
            # retry — a second full LLM investigation of an incident the
            # first attempt had already finished, sometimes of an incident
            # already resolved, while genuinely new incidents starved behind
            # it. Observed live on 2026-09-14: one job on attempt 3, another
            # on attempt 2, both for incidents that were already resolved.
            #
            # The batch is sized by the admission controller's *available*
            # capacity, so running its members concurrently is what the claim
            # was for; the controller still bounds real concurrency inside
            # `run_incident_investigation`.
            await asyncio.gather(
                *(_execute_and_finalize(job, owner) for job in claimed)
            )
        except Exception as exc:
            logger.exception("Durable job worker loop error: %s", exc)
            await asyncio.sleep(_poll_interval())
    logger.info("Durable job worker stopped (%s)", owner)


def start_job_worker() -> asyncio.Task:
    global _WORKER_TASK
    _STOP.clear()
    if _WORKER_TASK and not _WORKER_TASK.done():
        return _WORKER_TASK
    _WORKER_TASK = asyncio.create_task(worker_loop(), name="durable-job-worker")
    return _WORKER_TASK


async def stop_job_worker() -> None:
    _STOP.set()
    task = _WORKER_TASK
    if task is None:
        return
    try:
        await asyncio.wait_for(task, timeout=5)
    except asyncio.TimeoutError:
        task.cancel()


async def enqueue_and_kick(
    *,
    db,
    cluster_id: uuid.UUID,
    organization_id: Optional[uuid.UUID],
    incident_id: uuid.UUID,
    alert_name: str,
    alert_labels: Optional[dict[str, Any]] = None,
    alert_annotations: Optional[dict[str, Any]] = None,
    alert_starts_at: Optional[str] = None,
    alert_severity: Optional[str] = None,
    triggered_by: str = "durable_queue",
    idempotency_key: Optional[str] = None,
):
    """Persist an investigation job and ensure a worker is running in-process."""
    from sre_agent.durable_jobs import (
        encode_investigation_payload,
        investigation_idempotency_key,
    )
    from sre_agent.job_store import enqueue_investigation

    payload = encode_investigation_payload(
        incident_id=incident_id,
        cluster_id=cluster_id,
        alert_name=alert_name,
        alert_labels=alert_labels,
        alert_annotations=alert_annotations,
        alert_starts_at=alert_starts_at,
        alert_severity=alert_severity,
        triggered_by=triggered_by,
    )
    job = await enqueue_investigation(
        db,
        cluster_id=cluster_id,
        organization_id=organization_id,
        incident_id=incident_id,
        payload=payload,
        idempotency_key=idempotency_key
        or investigation_idempotency_key(incident_id),
    )
    if os.getenv("JOB_WORKER_ENABLED", "true").lower() in {"1", "true", "yes"}:
        start_job_worker()
    return job

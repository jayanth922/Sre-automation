"""What came of one agent run, as opposed to how its process ended.

``Job.status`` answers the queue's question: did the worker finish. A run whose
fix failed, one that only paged a person and one still waiting for approval are
all ``completed`` there. This answers the reader's question from the approval,
the act report and the closing events of the run's incident.

``classify`` is pure. ``outcomes_for_jobs`` reads what it needs in four queries
for a whole cluster, never one per run.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import models

from .incident_status import _mutations_errored, _mutations_executed

# Events that say how a run ended. Findings and chat are never loaded.
EVENT_TYPES = (
    "act",
    "alert_resolved",
    "incident_resolved",
    "investigation_cancelled",
    "remediation_interrupted",
)
_FINISHED = (models.JobStatus.COMPLETED, models.JobStatus.DEGRADED)
_STILL_ACTING = (
    models.IncidentStatus.AWAITING_APPROVAL,
    models.IncidentStatus.REMEDIATION_IN_PROGRESS,
)

# A code fix is written, tested and proposed by its own workflow while the
# incident reads `investigated`. Longer than any one of its steps may take, so
# a step older than this belongs to a workflow that died.
CODE_FIX_STEP_MAX_AGE = timedelta(hours=1)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _payload(event: Any) -> Dict[str, Any]:
    try:
        payload = json.loads(event.payload_json or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _stopped_by(job: Any, events: Sequence[Any]) -> str:
    """Who ended a run before it finished."""
    for event in events:
        if event.event_type == "investigation_cancelled":
            return "already_closed"
        if event.event_type == "incident_resolved":
            payload = _payload(event)
            if str(job.id) in (payload.get("cancelled_jobs") or []):
                harness = payload.get("resolution") == "harness_teardown"
                return "harness" if harness else "incident_closed"
    if any(
        event.event_type == "alert_resolved" and _payload(event).get("mark_resolved")
        for event in events
    ):
        return "alert_cleared"
    return "person" if job.cancel_requested_at else "unknown"


def _from_code_fix(
    events: Sequence[Any], *, approved: bool, incident_status: Any, now: datetime
) -> Dict[str, Any]:
    """Where the run's code fix stands, or nothing if it has none to speak of.

    Its workflow records gates, not an act report, so a run that ended in a
    pull request used to read as one whose result was lost.
    """
    steps = [
        (_payload(e), _aware(e.created_at)) for e in events if e.event_type == "act"
    ]
    steps = [s for s in steps if s[0].get("source") == "incident_remediation_workflow"]
    if not steps:
        return {}
    for step, at in steps:
        if step.get("status") == "PR_CREATED":
            return {"state": "pull_request", "pull_request": True, "acted_at": at}
    last, at = steps[-1]
    if (
        incident_status != models.IncidentStatus.RESOLVED
        and last.get("gate") != "close_incident"
        and last.get("status") in {"PENDING", "APPROVED"}
        and now - at < CODE_FIX_STEP_MAX_AGE
    ):
        return {"state": "code_fix_running"}
    return {"state": "code_fix_ended"} if approved else {}


def _from_report(report: Dict[str, Any], approved: bool) -> Dict[str, Any]:
    rows = [r for r in (report.get("live_results") or []) if isinstance(r, dict)]
    # The executor found the target already in place: nothing changed.
    ran = [r for r in rows if not str(r.get("detail") or "").startswith("no write:")]
    check = report.get("verification")
    verdict = str(check.get("status") or "").upper() if isinstance(check, dict) else ""
    if _mutations_executed(ran):
        state = {"RESOLVED": "fixed", "FAILED": "fix_failed"}.get(verdict, "fix_unconfirmed")
    elif _mutations_errored(ran):
        state = "fix_failed"
    elif approved:
        state = "nothing_ran"
    elif any(
        str(r.get("action_type", "")).lower() == "escalate"
        and str(r.get("status")).upper() == "EXECUTED"
        for r in ran
    ):
        state = "handed_over"
    else:
        state = "no_fix"
    return {
        "state": state,
        "live_results": [
            {
                key: None if r.get(key) is None else str(r.get(key))
                for key in ("action_type", "target", "status")
            }
            for r in ran
        ],
        "verification": {"status": verdict} if verdict else None,
    }


def classify(
    job: Any,
    *,
    incident_status: Any,
    approvals: Sequence[Any],
    events: Sequence[Any],
    now: datetime,
) -> Dict[str, Any]:
    """One run's outcome. ``approvals`` and ``events`` are this run's, oldest first."""
    approval = approvals[-1] if approvals else None
    out: Dict[str, Any] = {
        "state": "no_fix",
        "stopped_by": None,
        "approval": None,
        "live_results": [],
        "verification": None,
        "pull_request": False,
        "acted_at": None,
        "alert_cleared": any(e.event_type == "alert_resolved" for e in events),
    }
    if approval is not None:
        decided_by = getattr(approval, "decided_by", None)
        if getattr(approval, "gate", None) and getattr(approval, "approver_user_id", None):
            # A code fix's gate keeps only the account. The benchmark never decides
            # one, so an account there is a person.
            decided_by = "human"
        out["approval"] = {
            "status": getattr(approval.status, "value", approval.status),
            "decided_by": decided_by,
            "asked_at": approval.created_at,
            "decided_at": approval.decided_at,
            "expires_at": approval.expires_at,
        }

    if job.status == models.JobStatus.PENDING:
        return {**out, "state": "queued"}
    if job.status == models.JobStatus.RUNNING:
        return {**out, "state": "running"}
    if job.status == models.JobStatus.CANCELLED:
        return {**out, "state": "stopped", "stopped_by": _stopped_by(job, events)}
    if job.status not in _FINISHED:
        return {**out, "state": "error"}

    # Unless the run's last question was about a live fix, a code fix answers first.
    if approval is None or getattr(approval, "gate", None):
        code_fix = _from_code_fix(
            events,
            approved=approval is not None and approval.status == models.ApprovalStatus.APPROVED,
            incident_status=incident_status,
            now=now,
        )
        if code_fix:
            # A live fix that ran beside it says more about how the run ended.
            for event in reversed(events):
                report = _payload(event).get("act_report")
                if event.event_type != "act" or not isinstance(report, dict):
                    continue
                live = _from_report(report, approved=False)
                if live["state"] in {"fixed", "fix_failed", "fix_unconfirmed"}:
                    return {**out, **code_fix, **live, "acted_at": event.created_at}
            return {**out, **code_fix}

    approved = False
    if approval is not None:
        deadline = _aware(approval.expires_at)
        if approval.status == models.ApprovalStatus.REJECTED:
            return {**out, "state": "declined"}
        if approval.status == models.ApprovalStatus.PENDING:
            if incident_status == models.IncidentStatus.RESOLVED:
                return {**out, "state": "withdrawn"}
            late = deadline is not None and deadline <= now
            return {**out, "state": "approval_expired" if late else "waiting_approval"}
        if approval.status == models.ApprovalStatus.EXPIRED:
            # Closing an incident retires its open offer early, as EXPIRED.
            decided = _aware(approval.decided_at)
            early = decided is not None and deadline is not None and decided < deadline
            return {**out, "state": "withdrawn" if early else "approval_expired"}
        approved = True

    since = _aware(approval.decided_at) if approved else None
    for event in reversed(events):
        if event.event_type != "act":
            continue
        if since is not None and _aware(event.created_at) < since:
            break
        report = _payload(event).get("act_report")
        if isinstance(report, dict):
            return {**out, **_from_report(report, approved), "acted_at": event.created_at}
    if not approved:
        return out
    interrupted = any(e.event_type == "remediation_interrupted" for e in events)
    if incident_status in _STILL_ACTING and not interrupted:
        return {**out, "state": "applying"}
    return {**out, "state": "fix_unconfirmed"}


def _within(rows: Iterable[Any], start: datetime, end: Optional[datetime]) -> List[Any]:
    return [
        row
        for row in rows
        if _aware(row.created_at) >= start and (end is None or _aware(row.created_at) < end)
    ]


async def outcomes_for_jobs(
    db: AsyncSession, cluster_id: uuid.UUID, jobs: Sequence[Any]
) -> Dict[uuid.UUID, Dict[str, Any]]:
    """The outcome of every run that belongs to an incident of this cluster."""
    incident = models.Incident
    statuses = dict(
        (
            await db.execute(
                select(incident.id, incident.status).where(incident.cluster_id == cluster_id)
            )
        ).all()
    )
    approvals: Dict[uuid.UUID, List[Any]] = defaultdict(list)
    for query in (
        select(models.ApprovalRequest).where(models.ApprovalRequest.cluster_id == cluster_id),
        # Only the gate that starts a fix. Declining a later one, such as the
        # pull request, does not cancel the fix that already ran.
        select(models.RemediationGateApproval)
        .join(incident, incident.id == models.RemediationGateApproval.incident_id)
        .where(
            incident.cluster_id == cluster_id,
            models.RemediationGateApproval.gate == "start_fix",
        ),
    ):
        for row in (await db.execute(query)).scalars().all():
            approvals[row.incident_id].append(row)
    event = models.IncidentTimelineEvent
    events: Dict[uuid.UUID, List[Any]] = defaultdict(list)
    for row in (
        await db.execute(
            select(event.incident_id, event.event_type, event.payload_json, event.created_at)
            .join(incident, incident.id == event.incident_id)
            .where(incident.cluster_id == cluster_id, event.event_type.in_(EVENT_TYPES))
            .order_by(event.incident_id, event.sequence)
        )
    ).all():
        events[row.incident_id].append(row)

    runs: Dict[uuid.UUID, List[Any]] = defaultdict(list)
    for job in jobs:
        if job.incident_id in statuses:
            runs[job.incident_id].append(job)

    now = datetime.now(timezone.utc)
    outcomes: Dict[uuid.UUID, Dict[str, Any]] = {}
    for incident_id, own in runs.items():
        own.sort(key=lambda j: _aware(j.created_at))
        offers = sorted(approvals[incident_id], key=lambda a: _aware(a.created_at))
        for i, job in enumerate(own):
            # A later run of the same incident starts a new account.
            start = _aware(job.created_at)
            end = _aware(own[i + 1].created_at) if i + 1 < len(own) else None
            outcomes[job.id] = classify(
                job,
                incident_status=statuses[incident_id],
                approvals=_within(offers, start, end),
                events=_within(events[incident_id], start, end),
                now=now,
            )
    return outcomes

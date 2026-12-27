"""Durable approval primitives shared by the graph and approval API."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class ApprovalValidationError(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def approval_ttl(cluster: Any = None) -> timedelta:
    """How long a proposed remediation stays approvable.

    The cluster's own setting wins; APPROVAL_TTL_MINUTES remains as the
    fleet-wide default for deployments that never set one per cluster. A
    cluster of None (or one predating the column) is the env-var path
    unchanged.
    """
    raw = getattr(cluster, "approval_ttl_minutes", None) if cluster is not None else None
    if raw is None:
        raw = os.getenv("APPROVAL_TTL_MINUTES", "30")
    try:
        minutes = max(1, int(raw))
    except (TypeError, ValueError):
        minutes = 30
    return timedelta(minutes=minutes)


async def saved_approval_ttl(cluster_id: Any) -> timedelta:
    """``approval_ttl`` for a cluster as it is saved right now.

    Read fresh, not from the cached execution context, so a change applies to
    the next proposal.
    """
    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        cluster = await db.get(models.Cluster, uuid.UUID(str(cluster_id)))
    return approval_ttl(cluster)


def canonical_action_json(report_payload: Dict[str, Any]) -> str:
    """Serialize the exact proposed report deterministically for authorization."""

    def stable(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: stable(item)
                for key, item in value.items()
                # Dry-run audit records include their creation timestamp in this
                # derived hash. It is evidence, not part of the proposed action.
                # Evidence observation timestamps similarly must not destabilize
                # approval hashes across identical proposals.
                if key not in {"audit_hash", "observed_at"}
            }
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value

    return json.dumps(
        stable(report_payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def compute_action_hash(report_payload: Dict[str, Any]) -> str:
    return hashlib.sha256(
        canonical_action_json(report_payload).encode("utf-8")
    ).hexdigest()


def is_expired(expires_at: datetime, now: Optional[datetime] = None) -> bool:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= (now or utc_now())


def validate_pending_approval(
    *,
    status: Any,
    stored_action_hash: str,
    submitted_action_hash: str,
    expires_at: datetime,
    now: Optional[datetime] = None,
) -> None:
    """Reject replay, expiry, or mutation before any approval state transition."""
    if status != "pending":
        raise ApprovalValidationError("not_pending")
    if is_expired(expires_at, now):
        raise ApprovalValidationError("expired")
    if not secrets.compare_digest(stored_action_hash, submitted_action_hash):
        raise ApprovalValidationError("hash_mismatch")


@dataclass(frozen=True)
class PendingApproval:
    id: str
    incident_id: str
    thread_id: str
    action_hash: str
    expires_at: datetime
    # False when this call reused a row that already existed (a node retry, or a
    # concurrent writer that won the unique index). Announcing an approval is
    # only honest once: the caller uses this to stay idempotent.
    created: bool = True

    def interrupt_payload(self, report_payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "type": "approval_required",
            "approval_request_id": self.id,
            "incident_id": self.incident_id,
            "thread_id": self.thread_id,
            "report": report_payload,
            "action_hash": self.action_hash,
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass(frozen=True)
class RetiredRemediationApprovals:
    """Approval authority removed when the source alert clears externally."""

    action_approvals: int = 0
    gate_approvals: int = 0
    gate_workflows: Tuple[Tuple[str, str], ...] = ()

    @property
    def total(self) -> int:
        return self.action_approvals + self.gate_approvals


async def incident_is_resolved(*, incident_id: str, cluster_id: str) -> bool:
    """Read the durable incident state used by graph remediation boundaries."""
    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        incident = await db.get(models.Incident, uuid.UUID(str(incident_id)))
        return bool(
            incident is not None
            and str(incident.cluster_id) == str(cluster_id)
            and incident.status == models.IncidentStatus.RESOLVED
        )


async def _lock_incident_for_remediation(
    db: Any, incident_id: Any, cluster_id: Any
) -> Any:
    """Serialize approval creation/decision against external resolution."""
    from sqlalchemy import select

    from backend import models

    result = await db.execute(
        select(models.Incident)
        .where(
            models.Incident.id == incident_id,
            models.Incident.cluster_id == cluster_id,
        )
        .with_for_update()
    )
    incident = result.scalar_one_or_none()
    if incident is None:
        raise ApprovalValidationError("incident_not_found")
    if incident.status == models.IncidentStatus.RESOLVED:
        raise ApprovalValidationError("incident_resolved")
    return incident


_DECISION_MARK = {
    "autonomous": "✅",
    "requires_approval": "⏸️",
    "blocked": "🚫",
}

# The exact in-thread reply `war_room.is_fix_approval_command` accepts. Named
# here so the message that asks for approval and the handler that grants it
# cannot drift apart.
APPROVAL_COMMAND = "approve fix"
DECLINE_COMMAND = "cancel fix"


def _images_text(images: Any) -> str:
    if not isinstance(images, dict) or not images:
        return "images unknown"
    if len(images) == 1:
        return str(next(iter(images.values())))
    return ", ".join(f"{name}={image}" for name, image in sorted(images.items()))


def _rollback_binding_lines(rep: Dict[str, Any]) -> List[str]:
    """What a rollback restores, what it replaces, and the command that runs.

    The approver is authorizing a move between two specific templates, not
    "undo": these are the states the approval hash binds, and the only two in
    which the rollback will act.
    """
    from sre_agent.rollback_binding import bound_rollback, rollback_command

    if str(rep.get("action_type") or "").lower() != "rollback":
        return []
    binding = bound_rollback(rep.get("parameters"))
    if binding is None:
        return []

    def revision(prefix: str) -> str:
        number = binding.get(f"{prefix}_revision")
        label = f"revision {number}, " if number is not None else ""
        return (
            f"`{binding[f'{prefix}_template_hash']}` "
            f"({label}{_images_text(binding.get(f'{prefix}_images'))})"
        )

    command = str(rep.get("command") or rollback_command(binding))
    return [
        f"    ↳ from template {revision('expected')} to {revision('to')}",
        f"    ↳ runs only while deployment/{binding['deployment']} is still on "
        f"`{binding['expected_template_hash']}`; any other state is refused as drift",
        f"    ↳ `{command}`",
    ]


def _precondition_lines(rep: Dict[str, Any]) -> List[str]:
    """The cluster state a restart, scale, config patch or pod recreation is
    bound to, and what it overwrites. The approval hash covers exactly this;
    any other state at execution is refused as drift."""
    from types import SimpleNamespace

    from sre_agent.executor import _redact_env_value, executor_tool_for_action
    from sre_agent.write_preconditions import bound_precondition

    parameters = rep.get("parameters")
    tool = executor_tool_for_action(
        SimpleNamespace(action_type=str(rep.get("action_type") or "").lower(), parameters=parameters)
    )
    binding = bound_precondition(tool, parameters)
    if binding is None:
        return []

    def unset(value: Any) -> str:
        return "unset" if value is None else str(value)

    if tool == "scale_deployment":
        return [
            f"    ↳ runs only while deployment/{binding['deployment']} asks for "
            f"{binding['expected_replicas']} replicas; any other count is refused as drift"
        ]
    if tool == "recreate_pod":
        owner = binding.get("owner") or {}
        return [
            f"    ↳ deletes only pod incarnation `{binding['expected_uid']}` "
            f"({owner.get('kind')}/{owner.get('name')} recreates it); "
            "a pod already replaced is left alone"
        ]
    revision = binding.get("expected_revision")
    label = f"revision {revision}, " if revision is not None else ""
    lines = [
        f"    ↳ runs only while deployment/{binding['deployment']} is on template "
        f"`{binding['expected_template_hash']}` ({label}"
        f"{_images_text(binding.get('expected_images'))}); any other is refused as drift"
    ]
    if "prior_limits" in binding:
        overwritten = ", ".join(
            f"{key} {unset(value)}" for key, value in sorted(binding["prior_limits"].items())
        )
        lines.append(f"    ↳ replaces container `{binding['container']}` limits: {overwritten}")
    if "prior_env" in binding:
        overwritten = ", ".join(
            f"{key}={_redact_env_value(key, value) if value is not None else '(unset)'}"
            for key, value in sorted(binding["prior_env"].items())
        )
        lines.append(f"    ↳ replaces container `{binding['container']}` env: {overwritten}")
    return lines


def format_approval_request(
    report_payload: Dict[str, Any],
    expires_at: datetime,
    *,
    max_actions: int = 8,
) -> str:
    """Render the pending remediation as the message a human has to act on.

    Slack is the only channel Sentinel has, so an approval nobody is told about
    is an approval that expires silently — the graph interrupt pauses the run
    but says nothing. This text is what makes the gate real: what would run,
    against what, why a human is needed, the exact words that authorize it, and
    when the offer lapses.
    """
    from sre_agent.severity_engine import severity_words

    severity = str(report_payload.get("severity") or "UNKNOWN")
    policy_severity = str(report_payload.get("policy_severity") or severity)
    decision = str(report_payload.get("aggregate_decision") or "requires_approval")
    confidence = str(report_payload.get("confidence_status") or "uncalibrated")
    raw = report_payload.get("raw_action_confidence")
    confidence_line = f"Confidence: {confidence}"
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        confidence_line += f" (model self-report {float(raw):.2f})"

    reports = [
        rep
        for rep in (report_payload.get("action_reports") or [])
        if isinstance(rep, dict)
    ]
    held = [rep for rep in reports if str(rep.get("decision")) == "requires_approval"]

    plural = "" if len(reports) == 1 else "s"
    lines = [
        f"🔒 Approval required — *{severity_words(severity)}*, plan gated `{decision}`.",
        confidence_line,
    ]
    if policy_severity != severity:
        # The held actions' reasons name the policy severity; without this the
        # human reads "SEV3" in the header and "SEV2 (high severity)" below it.
        lines.insert(
            1,
            f"Gated as *{severity_words(policy_severity)}*: the diagnosis is not trusted "
            f"enough to act on the measured {severity_words(severity)} alone.",
        )

    # When the planner itself died, what follows is a placeholder — one
    # `escalate manual_review` the fallback branch hard-codes — and the per-
    # action reason under it comes from the policy gate, which knows nothing
    # about the crash and will confidently attribute the escalation to
    # something else. Say so before the reader gets there, or the message
    # reads as a considered decision to page a human.
    planning_failed = report_payload.get("planning_failed")
    if planning_failed:
        detail = " ".join(str(planning_failed).split())
        if len(detail) > 300:
            detail = detail[:299] + "…"
        lines += [
            "",
            ":warning: *The planner failed — no remediation was actually "
            "proposed.* The single action below is a placeholder, not a "
            "recommendation, and its stated reason is the policy gate's, not "
            "a diagnosis.",
            f"```{detail}```",
        ]

    # No runbook prescribes a fix, so the plan was reduced to an escalation.
    # Lead with that: the escalation is not the agent's remedy, it is the
    # absence of one.
    runbook_gap = report_payload.get("runbook_gap")
    if runbook_gap:
        lines += [
            "",
            ":closed_book: *Automated remediation is not possible.* "
            + " ".join(str(runbook_gap).split()),
        ]

    lines += [
        "",
        f"Proposed plan ({len(reports)} action{plural}):",
    ]
    for rep in reports[:max_actions]:
        action_decision = str(rep.get("decision") or "unknown")
        mark = _DECISION_MARK.get(action_decision, "•")
        target = str(rep.get("target") or "").strip()
        namespace = str(rep.get("namespace") or "").strip()
        where = f" `{target}`" if target else ""
        if namespace:
            where += f" (ns `{namespace}`)"
        reason = " ".join(str(rep.get("reason") or "").split())
        if len(reason) > 110:
            reason = reason[:109] + "…"
        line = (
            f"{mark} *{rep.get('action_type') or 'action'}*{where}"
            f" — {action_decision} ({rep.get('reversibility') or 'unknown'})"
        )
        lines.append(f"{line}: {reason}" if reason else line)
        lines += _rollback_binding_lines(rep)
        lines += _precondition_lines(rep)
    if len(reports) > max_actions:
        lines.append(f"… and {len(reports) - max_actions} more.")

    lines.append("")
    if held:
        # Not "N held actions against the cluster": `escalate` only pages a
        # human, and an action in no dispatch map (`code_fix`) cannot run at
        # all. Both were being counted as cluster writes in the one message
        # that gates the entire system. Classify by capability instead.
        from sre_agent.executor import GITHUB_EXEC_TOOL_MAP, describe_approval_effects

        # The first code change goes to its own pipeline, which asks again at
        # each step. The executor never runs it, so its count would say
        # "cannot execute".
        code_fix = next(
            (
                rep for rep in reports
                if rep.get("action_type") in {*GITHUB_EXEC_TOOL_MAP, "code_fix"}
            ),
            None,
        )
        rest = [rep for rep in reports if rep is not code_fix]
        if any(rep in held for rep in rest):
            lines.append(describe_approval_effects(rest))
        if code_fix is not None and code_fix in held:
            lines.append(
                "Approving lets Sentinel write the code fix in a copy of the repository. "
                "It asks you again before it tests the fix, and again before it opens a "
                "pull request."
            )
    lines.append(
        f"Reply `{APPROVAL_COMMAND}` in this thread to authorize, or "
        f"`{DECLINE_COMMAND}` to turn it down. No reply means nothing runs."
    )
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    lines.append(
        "Expires "
        + expires_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        + "."
    )
    return "\n".join(lines)


def current_approval_interrupt(snapshot: Any) -> Optional[Dict[str, Any]]:
    """Return the active approval interrupt from a LangGraph StateSnapshot."""
    for task in getattr(snapshot, "tasks", ()) or ():
        interrupts = (
            task.get("interrupts", ())
            if isinstance(task, dict)
            else getattr(task, "interrupts", ())
        ) or ()
        for item in interrupts:
            value = (
                item.get("value")
                if isinstance(item, dict)
                else getattr(item, "value", None)
            )
            if isinstance(value, dict) and value.get("type") == "approval_required":
                return value
    return None


# The run identity the investigation's model calls and tool spans carried.
RUN_IDENTITY_KEYS = ("root_trace_id", "run_manifest_id", "job_id")


def resume_remediation_config(
    *,
    thread_id: str,
    context: Any,
    incident_id: Any,
    approver_user_id: Any,
    approval_request_id: Any,
    action_hash: str,
    state_values: Any = None,
    org_langfuse: Optional[Dict[str, Optional[str]]] = None,
    trigger: str = "slack-approval",
) -> Optional[Dict[str, Any]]:
    """The run config that resumes an approved plan on its checkpointed thread.

    Same Langfuse session as the investigation that produced the plan (the
    incident id), so the tracing UI shows the whole human-in-the-loop workflow
    in order: investigate → Slack approval → remediate.

    ``state_values`` is the checkpointed state, and its run identity (root
    trace, run manifest, job) goes into the config: model accounting reads it
    from there, and ``thread_config`` attaches the trace-evidence callback only
    when a root trace is present. Without it the resumed half of the run -- the
    half that writes to the cluster -- accounted every model call as incomplete
    and recorded none of its model or tool spans.

    Both approval surfaces build their config here, told apart only by
    ``trigger``. The dashboard used to build its own without the identity, so a
    run approved there left the resumed half out of its cost and evidence.
    """
    from sre_agent import tracing
    from sre_agent.checkpointer import thread_config

    state_metadata = state_values.get("metadata") if isinstance(state_values, dict) else None
    identity = {
        key: str(state_metadata[key])
        for key in RUN_IDENTITY_KEYS
        if isinstance(state_metadata, dict) and state_metadata.get(key)
    }
    return thread_config(
        thread_id,
        {
            "metadata": tracing.trace_attributes(
                "resume-remediation",
                context=context,
                session_id=str(incident_id),
                user_id=str(approver_user_id),
                trigger=trigger,
                metadata={
                    **identity,
                    "incident_id": str(incident_id),
                    "approval_request_id": str(approval_request_id),
                    "action_hash": action_hash,
                },
            ),
        },
        org_langfuse=org_langfuse,
    )


async def create_or_reuse_pending_approval(
    *,
    incident_id: str,
    thread_id: str,
    organization_id: str,
    cluster_id: str,
    action_hash: str,
) -> PendingApproval:
    """Persist the authorization before its graph interrupt is checkpointed.

    The lookup makes node retries idempotent if the process dies after the
    database commit but before LangGraph writes the next checkpoint.
    """
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from backend import database, models

    incident_uuid = uuid.UUID(str(incident_id))
    organization_uuid = uuid.UUID(str(organization_id))
    cluster_uuid = uuid.UUID(str(cluster_id))
    now = utc_now()

    async with database.AsyncSessionLocal() as db:
        incident = await _lock_incident_for_remediation(
            db, incident_uuid, cluster_uuid
        )
        result = await db.execute(
            select(models.ApprovalRequest)
            .where(
                models.ApprovalRequest.incident_id == incident_uuid,
                models.ApprovalRequest.thread_id == thread_id,
                models.ApprovalRequest.action_hash == action_hash,
                models.ApprovalRequest.organization_id == organization_uuid,
                models.ApprovalRequest.cluster_id == cluster_uuid,
                models.ApprovalRequest.status == models.ApprovalStatus.PENDING,
            )
            .order_by(models.ApprovalRequest.created_at.desc())
            .limit(1)
        )
        request = result.scalar_one_or_none()

        if request is not None and is_expired(request.expires_at, now):
            request.status = models.ApprovalStatus.EXPIRED
            await db.flush()
            request = None

        # The cluster's own approval window, when it sets one; approval_ttl
        # falls back to the deployment default for a cluster that does not.
        cluster = await db.get(models.Cluster, cluster_uuid)
        created = request is None
        if created:
            request = models.ApprovalRequest(
                incident_id=incident_uuid,
                thread_id=thread_id,
                action_hash=action_hash,
                organization_id=organization_uuid,
                cluster_id=cluster_uuid,
                status=models.ApprovalStatus.PENDING,
                expires_at=now + approval_ttl(cluster),
            )
            db.add(request)

        incident.status = models.IncidentStatus.AWAITING_APPROVAL
        incident.resolved_at = None

        try:
            await db.commit()
        except IntegrityError:
            if not created:
                raise
            await db.rollback()
            result = await db.execute(
                select(models.ApprovalRequest).where(
                    models.ApprovalRequest.incident_id == incident_uuid,
                    models.ApprovalRequest.thread_id == thread_id,
                    models.ApprovalRequest.action_hash == action_hash,
                    models.ApprovalRequest.organization_id == organization_uuid,
                    models.ApprovalRequest.cluster_id == cluster_uuid,
                    models.ApprovalRequest.status == models.ApprovalStatus.PENDING,
                )
            )
            request = result.scalar_one_or_none()
            if request is None:
                raise
            # The concurrent writer created it, and announced it.
            created = False
        await db.refresh(request)
        return PendingApproval(
            id=str(request.id),
            incident_id=str(request.incident_id),
            thread_id=request.thread_id,
            action_hash=request.action_hash,
            expires_at=request.expires_at,
            created=created,
        )


# ── Phase 5's two Temporal remediation gates (start_fix, raise_pr) ──────────
#
# Distinct from PendingApproval/ApprovalRequest above: keyed off a Temporal
# `workflow_id` + `gate` rather than a LangGraph `thread_id` + `action_hash`,
# since there is no "exact report" to hash — deciding a gate just signals a
# running IncidentRemediationWorkflow (src/sre_agent/incident_remediation_workflow.py).


@dataclass(frozen=True)
class PendingGateApproval:
    id: str
    incident_id: str
    organization_id: str
    cluster_id: str
    workflow_id: str
    gate: str
    expires_at: datetime


async def create_or_reuse_pending_gate_approval(
    *,
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    workflow_id: str,
    gate: str,
    ttl_seconds: int,
) -> PendingGateApproval:
    """Persist one gate's PENDING state as a durable row so the apps/dashboard/API
    has something to list and act on. Idempotent lookup-or-create mirrors
    create_or_reuse_pending_approval's retry safety, keyed off
    (workflow_id, gate) instead of (incident_id, thread_id, action_hash)
    since a Temporal workflow_id is already a unique run identifier.
    """
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from backend import database, models

    incident_uuid = uuid.UUID(str(incident_id))
    organization_uuid = uuid.UUID(str(organization_id))
    cluster_uuid = uuid.UUID(str(cluster_id))
    now = utc_now()
    ttl = timedelta(seconds=max(1, int(ttl_seconds)))

    async with database.AsyncSessionLocal() as db:
        await _lock_incident_for_remediation(db, incident_uuid, cluster_uuid)
        result = await db.execute(
            select(models.RemediationGateApproval)
            .where(
                models.RemediationGateApproval.workflow_id == workflow_id,
                models.RemediationGateApproval.gate == gate,
                models.RemediationGateApproval.status == models.ApprovalStatus.PENDING,
            )
            .order_by(models.RemediationGateApproval.created_at.desc())
            .limit(1)
        )
        request = result.scalar_one_or_none()

        if request is not None and is_expired(request.expires_at, now):
            request.status = models.ApprovalStatus.EXPIRED
            await db.flush()
            request = None

        created = request is None
        if created:
            request = models.RemediationGateApproval(
                incident_id=incident_uuid,
                organization_id=organization_uuid,
                cluster_id=cluster_uuid,
                workflow_id=workflow_id,
                gate=gate,
                status=models.ApprovalStatus.PENDING,
                expires_at=now + ttl,
            )
            db.add(request)

        try:
            await db.commit()
        except IntegrityError:
            if not created:
                raise
            await db.rollback()
            result = await db.execute(
                select(models.RemediationGateApproval).where(
                    models.RemediationGateApproval.workflow_id == workflow_id,
                    models.RemediationGateApproval.gate == gate,
                    models.RemediationGateApproval.status == models.ApprovalStatus.PENDING,
                )
            )
            request = result.scalar_one_or_none()
            if request is None:
                raise
        await db.refresh(request)
        return PendingGateApproval(
            id=str(request.id),
            incident_id=str(request.incident_id),
            organization_id=str(request.organization_id),
            cluster_id=str(request.cluster_id),
            workflow_id=request.workflow_id,
            gate=request.gate,
            expires_at=request.expires_at,
        )


async def expire_gate_approval(*, workflow_id: str, gate: str) -> None:
    """Reflect a workflow-driven wait_condition timeout back into the DB row
    so the dashboard stops showing a stale PENDING gate. Best-effort no-op if
    the row was already decided by a racing API call.
    """
    from sqlalchemy import update

    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        await db.execute(
            update(models.RemediationGateApproval)
            .where(
                models.RemediationGateApproval.workflow_id == workflow_id,
                models.RemediationGateApproval.gate == gate,
                models.RemediationGateApproval.status == models.ApprovalStatus.PENDING,
            )
            .values(status=models.ApprovalStatus.EXPIRED, decided_at=utc_now())
        )
        await db.commit()


_GATE_SIGNAL_NAME = {
    "start_fix": "decide_start_fix",
    "raise_pr": "decide_raise_pr",
    "retry_fix": "decide_retry_fix",
    "close_incident": "decide_close_incident",
}


async def find_latest_pending_gate(*, incident_id: str, gate: str) -> Optional[str]:
    """Return the id of the newest PENDING RemediationGateApproval row for
    this incident+gate, or None. The dashboard already knows a row's id from
    its GET /remediation-gates listing; inbound transports that only know
    (incident, gate) — e.g. a Slack "approve start-fix" reply — resolve the
    id through here first.
    """
    from sqlalchemy import select

    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        result = await db.execute(
            select(models.RemediationGateApproval.id)
            .where(
                models.RemediationGateApproval.incident_id == uuid.UUID(str(incident_id)),
                models.RemediationGateApproval.gate == gate,
                models.RemediationGateApproval.status == models.ApprovalStatus.PENDING,
            )
            .order_by(models.RemediationGateApproval.created_at.desc())
            .limit(1)
        )
        row_id = result.scalar_one_or_none()
        return str(row_id) if row_id is not None else None


async def decide_and_signal_gate(
    *,
    gate_approval_id: str,
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    approved: bool,
    approver_user_id: str,
    approver_label: str,
):
    """decide_gate_approval, then signal the waiting Temporal workflow.

    Shared by every transport that can decide a gate (dashboard API in
    src/sre_agent/api/v1/remediation_gates.py, Slack in war_room.py) so they
    can't drift on the gate->signal-name mapping or the decide/signal order.
    Raises ApprovalValidationError same as decide_gate_approval. Returns
    (row_or_None, delivered) — delivered is False when the row was decided
    but the running workflow (if any) could not be signaled.
    """
    row = await decide_gate_approval(
        gate_approval_id=gate_approval_id,
        incident_id=incident_id,
        organization_id=organization_id,
        cluster_id=cluster_id,
        approved=approved,
        approver_user_id=approver_user_id,
    )
    if row is None:
        return None, False

    signal_name = _GATE_SIGNAL_NAME.get(row.gate)
    if signal_name is None:
        return row, False

    from .temporal_client import signal_workflow

    delivered = await signal_workflow(row.workflow_id, signal_name, args=[approved, approver_label])
    return row, delivered


async def acknowledge_incident_resolution(
    *,
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    actor: Optional[str] = None,
) -> Optional[Any]:
    """CAS an incident's status PENDING_ACKNOWLEDGMENT -> RESOLVED once a
    human confirms a verified fix actually worked, and fire the same
    side effects the old auto-resolve path used to fire inline (closing the
    war room and publishing the "resolved" lifecycle event). Shared by the dashboard's resolve action and Slack's
    "acknowledge" command (src/sre_agent/war_room.py) so neither surface can
    race the other into a double resolution.

    Raises ApprovalValidationError("not_pending") if the incident isn't
    currently awaiting acknowledgment. Returns None if no incident matches
    the ownership scope (caller treats that as 404).
    """
    from sqlalchemy import update

    from backend import database, models

    incident_uuid = uuid.UUID(str(incident_id))
    organization_uuid = uuid.UUID(str(organization_id))
    cluster_uuid = uuid.UUID(str(cluster_id))
    now = utc_now()

    async with database.AsyncSessionLocal() as db:
        incident = await db.get(models.Incident, incident_uuid)
        if incident is None or str(incident.cluster_id) != str(cluster_uuid):
            return None
        cluster = await db.get(models.Cluster, cluster_uuid)
        if cluster is None or str(cluster.org_id) != str(organization_uuid):
            return None

        if incident.status != models.IncidentStatus.PENDING_ACKNOWLEDGMENT:
            raise ApprovalValidationError("not_pending")

        cas = await db.execute(
            update(models.Incident)
            .where(
                models.Incident.id == incident_uuid,
                models.Incident.status == models.IncidentStatus.PENDING_ACKNOWLEDGMENT,
            )
            .values(status=models.IncidentStatus.RESOLVED, resolved_at=now)
        )
        if cas.rowcount != 1:
            await db.rollback()
            raise ApprovalValidationError("not_pending")
        await db.commit()
        await db.refresh(incident)

    await fire_resolution_side_effects(
        incident,
        organization_id,
        cluster_id,
        actor=actor,
        resolution="acknowledged",
    )
    return incident


# `resolution` of a close made by the benchmark harness at trial teardown.
HARNESS_TEARDOWN_RESOLUTION = "harness_teardown"


async def fire_resolution_side_effects(
    incident: Any,
    organization_id: str,
    cluster_id: str,
    *,
    actor: Optional[str] = None,
    resolution: str = "mark_resolved",
    fix_verified: bool = False,
) -> None:
    """Human resolution: stop investigation, record it, close communications.

    A human's explicit resolve/acknowledge is an instruction to stop. External
    alert recovery is intentionally different and uses
    ``fire_external_alert_clear_side_effects`` below.
    """
    from backend import database

    incident_id = str(incident.id)
    # First, because it is the only one that stops work still being done. An
    # investigation does not notice that its incident was resolved underneath
    # it: it keeps querying, planning, and finally asks a human in Slack to
    # approve a cluster write for an alert that has stopped firing.
    cancelled: list = []
    try:
        from .job_store import cancel_incident_investigations

        async with database.AsyncSessionLocal() as db:
            cancelled = await cancel_incident_investigations(db, incident.id)
        if cancelled:
            logger.info(
                "Resolution of %s cancelled %d in-flight investigation job(s): %s",
                incident_id,
                len(cancelled),
                ", ".join(str(job_id) for job_id in cancelled),
            )
    except Exception as cancel_err:
        logger.warning(
            "Could not cancel investigations for resolved incident %s: %s",
            incident_id,
            cancel_err,
        )
    if cancelled:
        # Slack is the only channel this platform has, and the thread the
        # on-call is watching currently reads ":rotating_light: Incident
        # opened" and nothing else. Stopping the work silently is the same
        # failure as failing silently: the reader cannot tell a cancelled
        # investigation from one still thinking. Only sent when something was
        # actually stopped — saying "stopped" about nothing is its own lie.
        notified = False
        try:
            from .war_room_service import post_to_incident_thread

            notified = await post_to_incident_thread(
                incident_id,
                f":white_check_mark: `{incident.title}` is resolved, so the "
                "investigation that was still running for it has been stopped. "
                "No approval will be requested for this incident.",
            )
        except Exception as notify_err:
            logger.warning(
                "Cancellation notice failed for incident %s: %s",
                incident_id,
                notify_err,
            )
        # An incident closed before its war room opened has no thread and no
        # reader who was told it started, so there is no lost notice to raise
        # (2026-12-21: three cascade siblings closed at teardown logged three
        # false ERRORs). Same rule as the external-clear path below.
        has_thread = bool(
            getattr(incident, "slack_channel", None)
            and getattr(incident, "slack_thread_ts", None)
        )
        if not notified and not has_thread:
            logger.info(
                "Incident %s resolved and its investigation cancelled before "
                "its war room opened; no Slack thread to notify",
                incident_id,
            )
        elif not notified:
            logger.error(
                "Incident %s resolved and its investigation cancelled, but NO "
                "Slack notice was delivered to the thread",
                incident_id,
            )

    # The external alert-clear path writes its own timeline row
    # (`api/v1/alerts.py:723`, event_type "alert_resolved"). The human path
    # wrote nothing, so the one closure carrying real human authority -- "I
    # checked it myself, it's handled" -- was the one closure the incident
    # record could not show. The timeline jumped from a live investigation to
    # a RESOLVED status with no event in between, and after the fact there was
    # no way to tell a human close from an alert that simply stopped firing.
    #
    # Written here rather than in the two callers so the dashboard's
    # mark-resolved and Slack's `mark resolved` / `acknowledge` cannot drift
    # apart. Best-effort by construction: `emit_timeline_event` swallows its
    # own errors, and a failed audit row must not undo a resolution that has
    # already committed.
    who = actor or "A human"
    speaker_role = "user"
    if resolution == HARNESS_TEARDOWN_RESOLUTION:
        # The benchmark harness closing its own trial's incident. It signs in
        # as an operator account, so without this the row said "Marked
        # resolved by a human" (rehearsal 5, 2026-12-19, 2bcb326e): a harness
        # action recorded as human judgement.
        speaker_role = "system"
        title = "Closed by the benchmark harness"
        content = (
            f"The benchmark harness ({actor or 'unnamed account'}) closed this "
            "incident at the end of its trial. No human checked it. "
        ) + (
            "The agent had already verified its fix."
            if fix_verified
            else "The agent had not verified a fix."
        )
    elif resolution == "acknowledged":
        title = "Verified fix acknowledged"
        content = f"{who} confirmed the agent's verified fix actually worked."
    elif fix_verified:
        # Closed by hand while the agent's own verified fix was waiting to be
        # acknowledged: a human close, but not one without a verified fix.
        title = "Marked resolved by a human"
        content = (
            f"{who} closed this incident. The agent had already verified its fix "
            "and was waiting for someone to acknowledge it."
        )
    else:
        title = "Marked resolved by a human"
        content = (
            f"{who} closed this incident. The agent did not verify a fix — "
            "this is a human's judgement that it is handled."
        )
    if cancelled:
        content += f" {len(cancelled)} in-flight investigation job(s) were stopped."

    from .incident_timeline import emit_timeline_event

    await emit_timeline_event(
        incident_id,
        "incident_resolved",
        speaker_role,
        title,
        content,
        payload={
            "resolution": resolution,
            "fix_verified": fix_verified or resolution == "acknowledged",
            "actor": actor,
            "cancelled_jobs": [str(job_id) for job_id in cancelled],
        },
    )

    await _finalize_resolution_integrations(incident, organization_id, cluster_id)


async def retire_pending_remediation_approvals(
    *, incident_id: str
) -> RetiredRemediationApprovals:
    """Atomically make every still-pending remediation decision unusable."""
    from sqlalchemy import select, update

    from backend import database, models

    incident_uuid = uuid.UUID(str(incident_id))
    now = utc_now()
    async with database.AsyncSessionLocal() as db:
        gate_result = await db.execute(
            select(
                models.RemediationGateApproval.workflow_id,
                models.RemediationGateApproval.gate,
            ).where(
                models.RemediationGateApproval.incident_id == incident_uuid,
                models.RemediationGateApproval.status
                == models.ApprovalStatus.PENDING,
            )
        )
        gate_workflows = tuple(
            (str(row[0]), str(row[1])) for row in gate_result.all()
        )
        action_result = await db.execute(
            update(models.ApprovalRequest)
            .where(
                models.ApprovalRequest.incident_id == incident_uuid,
                models.ApprovalRequest.status == models.ApprovalStatus.PENDING,
            )
            .values(status=models.ApprovalStatus.EXPIRED, decided_at=now)
        )
        remediation_result = await db.execute(
            update(models.RemediationGateApproval)
            .where(
                models.RemediationGateApproval.incident_id == incident_uuid,
                models.RemediationGateApproval.status
                == models.ApprovalStatus.PENDING,
            )
            .values(status=models.ApprovalStatus.EXPIRED, decided_at=now)
        )
        await db.commit()
        return RetiredRemediationApprovals(
            action_approvals=max(0, int(action_result.rowcount or 0)),
            gate_approvals=max(0, int(remediation_result.rowcount or 0)),
            gate_workflows=gate_workflows,
        )


async def fire_external_alert_clear_side_effects(
    incident: Any,
    organization_id: str,
    cluster_id: str,
    *,
    source_label: str = "Alertmanager",
) -> None:
    """Resolve externally without cancelling the evidence-gathering job.

    Pending authority is retired first. The graph may continue producing
    findings, but cannot create another approval or reach a live write after
    the durable incident state becomes RESOLVED.
    """
    incident_id = str(incident.id)
    retired = RetiredRemediationApprovals()
    try:
        retired = await retire_pending_remediation_approvals(
            incident_id=incident_id
        )
    except Exception as retire_err:
        logger.exception(
            "Could not retire remediation approvals for externally resolved "
            "incident %s: %s",
            incident_id,
            retire_err,
        )

    # Wake any Temporal gate waits as denials. The rows are already durable and
    # unusable even if Temporal is unavailable; a failed signal can only leave
    # the workflow waiting until its own timeout, never authorize a write.
    for workflow_id, gate in retired.gate_workflows:
        signal_name = _GATE_SIGNAL_NAME.get(gate)
        if signal_name is None:
            continue
        try:
            from .temporal_client import signal_workflow

            await signal_workflow(
                workflow_id,
                signal_name,
                args=[False, f"{source_label} clear"],
            )
        except Exception as signal_err:
            logger.error(
                "External clear retired gate %s for incident %s but could not "
                "signal workflow %s: %s",
                gate,
                incident_id,
                workflow_id,
                signal_err,
            )

    notified = False
    # An incident that cleared while its investigation was still queued never
    # opened a war room, so there is no thread to tell and nobody who was told
    # it had started. That is not a lost notice; logging it as one at ERROR
    # (2026-09-29, the queued sibling incidents) buried the real ones.
    has_thread = bool(
        getattr(incident, "slack_channel", None)
        and getattr(incident, "slack_thread_ts", None)
    )
    try:
        from .war_room_service import post_to_incident_thread

        withdrawal = (
            f" {retired.total} pending remediation approval"
            f"{'s were' if retired.total != 1 else ' was'} withdrawn."
            if retired.total
            else ""
        )
        notified = await post_to_incident_thread(
            incident_id,
            f":white_check_mark: {source_label} reports `{incident.title}` has "
            "cleared externally. Any in-flight investigation will finish and "
            "post its findings here, but Sentinel has stopped at the "
            f"remediation boundary.{withdrawal} No approval will be requested "
            "and no further cluster or repository write will run.",
        )
    except Exception as notify_err:
        logger.warning(
            "External-clear notice failed for incident %s: %s",
            incident_id,
            notify_err,
        )
    if not notified and not has_thread:
        logger.info(
            "Incident %s cleared externally before its war room opened; no "
            "Slack thread to notify",
            incident_id,
        )
    elif not notified:
        logger.error(
            "Incident %s cleared externally, but NO Slack notice was delivered",
            incident_id,
        )

    await _finalize_resolution_integrations(incident, organization_id, cluster_id)


async def _finalize_resolution_integrations(
    incident: Any, organization_id: str, cluster_id: str
) -> None:
    """Shared non-job side effects for every successful resolution source."""
    from backend import models

    incident_id = str(incident.id)
    try:
        from .war_room_service import close_war_room

        await close_war_room(incident_id)
    except Exception as close_err:
        logger.warning("Could not close war room for %s: %s", incident_id, close_err)
    try:
        from .live_events import publish_lifecycle_event

        await publish_lifecycle_event(
            "resolved",
            incident_id=incident_id,
            alert_name=incident.title,
            summary=incident.summary or "",
            org_id=str(organization_id),
            status=str(models.IncidentStatus.RESOLVED),
            cluster_id=str(cluster_id),
        )
    except Exception as publish_err:
        logger.warning(
            "Could not publish resolved lifecycle for %s: %s",
            incident_id,
            publish_err,
        )


async def mark_incident_resolved_by_human(
    *,
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    actor: Optional[str] = None,
    resolution: str = "mark_resolved",
) -> Optional[Any]:
    """Close an incident the pipeline itself can never close.

    ``acknowledge_incident_resolution`` only accepts PENDING_ACKNOWLEDGMENT —
    the state a verified autonomous fix lands in. Every other terminal state
    (INVESTIGATED after the agent paged a human, VERIFICATION_UNKNOWN,
    REMEDIATION_FAILED) has no automated way forward, and dedup keeps
    collapsing the re-firing alert into that incident for as long as it stays
    open, so without this an escalated incident suppresses its own alert
    forever. The authority here is a human who says they handled it, which is
    why there is deliberately no precondition on the current status — the same
    rule the dashboard's mark-resolved action has always used.

    Returns None if no incident matches the ownership scope (caller treats
    that as 404). Already-resolved is a no-op, not an error.
    """
    from sqlalchemy import update

    from backend import database, models

    incident_uuid = uuid.UUID(str(incident_id))
    organization_uuid = uuid.UUID(str(organization_id))
    cluster_uuid = uuid.UUID(str(cluster_id))
    now = utc_now()

    async with database.AsyncSessionLocal() as db:
        # Locked, so the status read here is the one this close replaces.
        incident = await db.get(models.Incident, incident_uuid, with_for_update=True)
        if incident is None or str(incident.cluster_id) != str(cluster_uuid):
            return None
        cluster = await db.get(models.Cluster, cluster_uuid)
        if cluster is None or str(cluster.org_id) != str(organization_uuid):
            return None
        if incident.status == models.IncidentStatus.RESOLVED:
            return incident
        fix_verified = incident.status == models.IncidentStatus.PENDING_ACKNOWLEDGMENT

        cas = await db.execute(
            update(models.Incident)
            .where(
                models.Incident.id == incident_uuid,
                models.Incident.status != models.IncidentStatus.RESOLVED,
            )
            .values(status=models.IncidentStatus.RESOLVED, resolved_at=now)
        )
        if cas.rowcount != 1:
            # Someone else resolved it between the read and the write.
            await db.rollback()
            await db.refresh(incident)
            return incident
        await db.commit()
        await db.refresh(incident)

    await fire_resolution_side_effects(
        incident,
        organization_id,
        cluster_id,
        actor=actor,
        resolution=resolution,
        fix_verified=fix_verified,
    )
    return incident


async def decide_gate_approval(
    *,
    gate_approval_id: str,
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    approved: bool,
    approver_user_id: str,
) -> Optional[PendingGateApproval]:
    """Ownership-scoped CAS decision on one gate row, mirroring
    mission_control.approve_incident_action's ApprovalRequest CAS block.

    Raises ApprovalValidationError("not_pending" | "expired") for the caller
    to translate to HTTP status codes. Returns None if no row matches the
    ownership scope at all (caller treats that as 404).
    """
    from sqlalchemy import select, update

    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        await _lock_incident_for_remediation(
            db, uuid.UUID(str(incident_id)), uuid.UUID(str(cluster_id))
        )
        result = await db.execute(
            select(models.RemediationGateApproval).where(
                models.RemediationGateApproval.id == uuid.UUID(str(gate_approval_id)),
                models.RemediationGateApproval.incident_id == uuid.UUID(str(incident_id)),
                models.RemediationGateApproval.organization_id == uuid.UUID(str(organization_id)),
                models.RemediationGateApproval.cluster_id == uuid.UUID(str(cluster_id)),
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None

        now = utc_now()
        if row.status != models.ApprovalStatus.PENDING:
            raise ApprovalValidationError("not_pending")
        if is_expired(row.expires_at, now):
            await db.execute(
                update(models.RemediationGateApproval)
                .where(
                    models.RemediationGateApproval.id == row.id,
                    models.RemediationGateApproval.status == models.ApprovalStatus.PENDING,
                )
                .values(status=models.ApprovalStatus.EXPIRED, decided_at=now)
            )
            await db.commit()
            raise ApprovalValidationError("expired")

        new_status = models.ApprovalStatus.APPROVED if approved else models.ApprovalStatus.REJECTED
        cas = await db.execute(
            update(models.RemediationGateApproval)
            .where(
                models.RemediationGateApproval.id == row.id,
                models.RemediationGateApproval.status == models.ApprovalStatus.PENDING,
            )
            .values(
                status=new_status,
                approver_user_id=uuid.UUID(str(approver_user_id)),
                decided_at=now,
            )
        )
        if cas.rowcount != 1:
            await db.rollback()
            raise ApprovalValidationError("not_pending")
        await db.commit()
        await db.refresh(row)
        return PendingGateApproval(
            id=str(row.id),
            incident_id=str(row.incident_id),
            organization_id=str(row.organization_id),
            cluster_id=str(row.cluster_id),
            workflow_id=row.workflow_id,
            gate=row.gate,
            expires_at=row.expires_at,
        )


# ── The LangGraph Act-phase interrupt gate (high-risk/critical remediation) ─
#
# Distinct from the Temporal gates above: this is a single durable
# ApprovalRequest keyed off (incident_id, thread_id, action_hash), decided by
# resuming the paused LangGraph run directly (langgraph.types.Command). Was
# dashboard-only (mission_control.approve_incident_action); this pair lets a
# Slack "approve fix" reply do the exact same thing.


async def find_latest_pending_action_approval(*, incident_id: str) -> Optional[str]:
    """Return the id of the newest PENDING ApprovalRequest for this incident,
    or None. Slack's "approve fix" reply only knows the incident, not the
    approval_request_id/action_hash the dashboard has from its own GET
    /status call, so it resolves the id through here first.
    """
    from sqlalchemy import select

    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        result = await db.execute(
            select(models.ApprovalRequest.id)
            .where(
                models.ApprovalRequest.incident_id == uuid.UUID(str(incident_id)),
                models.ApprovalRequest.status == models.ApprovalStatus.PENDING,
            )
            .order_by(models.ApprovalRequest.created_at.desc())
            .limit(1)
        )
        row_id = result.scalar_one_or_none()
        return str(row_id) if row_id is not None else None


async def decline_action_approval(
    *, incident_id: str, cluster_id: str, approver_user_id: str, decided_by: str = "human"
) -> bool:
    """Record a person's no to the pending fix. False when none was pending.

    Takes the same incident lock as an approval, so of an approval and a
    decline sent together only one counts. The paused graph is left paused, as
    it is when an offer lapses: nothing can resume it once the row is REJECTED.
    """
    from sqlalchemy import update

    from backend import crud, database, models

    incident_uuid = uuid.UUID(str(incident_id))
    async with database.AsyncSessionLocal() as db:
        await _lock_incident_for_remediation(db, incident_uuid, uuid.UUID(str(cluster_id)))
        declined = await db.execute(
            update(models.ApprovalRequest)
            .where(
                models.ApprovalRequest.incident_id == incident_uuid,
                models.ApprovalRequest.status == models.ApprovalStatus.PENDING,
            )
            .values(
                status=models.ApprovalStatus.REJECTED,
                approver_user_id=uuid.UUID(str(approver_user_id)),
                decided_by=decided_by,
                decided_at=utc_now(),
            )
        )
        if not declined.rowcount:
            await db.rollback()
            return False
        await db.execute(
            update(models.Incident)
            .where(
                models.Incident.id == incident_uuid,
                models.Incident.status == models.IncidentStatus.AWAITING_APPROVAL,
            )
            .values(status=models.IncidentStatus.INVESTIGATED)
        )
        await db.commit()
        try:
            await crud.create_incident_timeline_event(
                db,
                incident_uuid,
                event_type="approval_declined",
                speaker_role="system",
                title="Fix declined",
                content="The on-call person declined the fix in Slack. Nothing was run.",
                payload={"decided_by": decided_by},
            )
        except Exception:
            # The decision is committed; a missing timeline line must not undo it.
            logger.warning("Decline of %s not written to its timeline", incident_id, exc_info=True)
    await announce_approval_decided(
        incident_id=incident_id,
        approval_request_id=None,
        approver_user_id=approver_user_id,
        decided_by=decided_by,
        approved=False,
    )
    return True


async def notify_authorized(
    on_authorized: Optional[Callable[[], Awaitable[None]]],
    approval_request_id: Any,
) -> bool:
    """Tell the caller's channel the approval is committed. Never raises.

    Returns whether the notification actually went out, so a caller can decide
    whether it still owes the human a message. The swallow is the point: this
    runs *after* the CAS has committed APPROVED, so a Slack outage here must
    not look like — or turn into — a failed approval. The remediation is
    authorized either way; the only thing at stake is whether the human is
    told promptly.
    """
    if on_authorized is None:
        return False
    try:
        await on_authorized()
        return True
    except Exception:
        logger.exception(
            "approval %s: authorized-notification failed (approval stands)",
            approval_request_id,
        )
        return False


def finish_resumed_run(
    root_trace_id: str, *, status: str, error_type: Optional[str] = None
) -> None:
    """Close the half of a run an approval resumed, as the alert path closed
    the half before it: success, or the error the resume raised."""
    from .model_accounting import get_model_accounting_recorder
    from .trace_evidence import get_run_trace_recorder

    get_model_accounting_recorder().finalize_trace(
        root_trace_id, status=status, reason=error_type
    )
    get_run_trace_recorder().finish_run(
        root_trace_id, status=status, error_type=error_type
    )


def fold_resumed_run(
    paused_result: Dict[str, Any],
    *,
    root_trace_id: str,
    approval_request_id: str,
    status: str,
    error_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Fold the finished resumed half of a run into the job's result, which
    the investigation persisted when it paused at the approval gate.

    Without this the job's record ends at the approval request: the cluster
    write, its verification and the runbook writer's model call are missing
    from its cost and from its trace evidence, which still reports the act
    path as entered but unfinished.

    When this process still holds every record the paused summary was built
    from, the whole run is re-summarized in place of it. When it does not -- a
    restart between pause and approval -- the paused summary is kept and the
    resumed half is recorded beside it, under ``accounting_scope:
    "split_at_approval"``, so no cost is overwritten by a smaller one.
    """
    from .model_accounting import get_model_accounting_recorder
    from .trace_evidence import get_run_trace_recorder

    accounting_recorder = get_model_accounting_recorder()
    trace_recorder = get_run_trace_recorder()
    model_accounting = accounting_recorder.summary(root_trace_id=root_trace_id)
    trace_completeness = trace_recorder.summary(
        root_trace_id=root_trace_id, model_accounting=model_accounting
    )

    result = dict(paused_result)
    resumed = {
        "approval_request_id": str(approval_request_id),
        "status": status,
        "error_type": error_type,
    }
    if accounting_recorder.continues(
        paused_result.get("model_accounting"), root_trace_id=root_trace_id
    ):
        result["model_accounting"] = model_accounting
        result["trace_completeness"] = trace_completeness
        result["accounting_scope"] = "whole_run"
    else:
        result["model_accounting_after_approval"] = model_accounting
        result["trace_completeness_after_approval"] = trace_completeness
        result["accounting_scope"] = "split_at_approval"
    result["resumed_after_approval"] = resumed
    return result


async def record_resumed_run(
    state_values: Any,
    *,
    approval_request_id: str,
    status: str,
    error_type: Optional[str] = None,
) -> None:
    """``finish_resumed_run``, then ``fold_resumed_run`` applied to the run's
    job row under its lock.

    Never raises: the cluster write already happened, and failing to record
    its cost must not turn into a failed approval.
    """
    from sqlalchemy import select, update

    from backend import database, models

    metadata = state_values.get("metadata") if isinstance(state_values, dict) else None
    root_trace_id = str((metadata or {}).get("root_trace_id") or "")
    job_id = (metadata or {}).get("job_id")
    if not root_trace_id:
        logger.warning("Resumed run has no root trace; its cost is not recorded")
        return
    try:
        finish_resumed_run(root_trace_id, status=status, error_type=error_type)
        if not job_id:
            logger.warning("Resumed run %s has no job to record it on", root_trace_id)
            return
        async with database.AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(models.Job)
                    .where(models.Job.id == uuid.UUID(str(job_id)))
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                logger.warning("Job %s of a resumed run is gone", job_id)
                return
            paused = json.loads(row.result) if row.result else {}
            folded = fold_resumed_run(
                paused if isinstance(paused, dict) else {},
                root_trace_id=root_trace_id,
                approval_request_id=approval_request_id,
                status=status,
                error_type=error_type,
            )
            await db.execute(
                update(models.Job)
                .where(models.Job.id == row.id)
                .values(result=json.dumps(folded))
            )
            await db.commit()
    except Exception:
        logger.exception("Recording the resumed run on job %s failed", job_id)


async def announce_approval_decided(
    *,
    incident_id: Any,
    approval_request_id: Any,
    approver_user_id: Any,
    decided_by: str = "human",
    approved: bool = True,
) -> None:
    """Tell the dashboard an approval was answered. Never raises.

    The fix and its recovery check run for minutes before the next timeline
    event, and until this existed nothing told an open page that the answer
    had landed: it went on asking for an approval it already had. Called
    straight after the commit, so like `notify_authorized` it must not turn a
    display failure into a failed approval.
    """
    try:
        from backend import database, models

        async with database.AsyncSessionLocal() as db:
            incident = await db.get(models.Incident, uuid.UUID(str(incident_id)))
            cluster = await db.get(models.Cluster, incident.cluster_id) if incident else None
            user = await db.get(models.User, uuid.UUID(str(approver_user_id)))
        if incident is None:
            return
        if approved:
            from .incident_timeline import emit_timeline_event

            by = (
                "the benchmark harness"
                if decided_by == "harness"
                else (getattr(user, "full_name", None) or getattr(user, "email", None) or "a person")
            )
            await emit_timeline_event(
                str(incident_id),
                "approval_granted",
                "system",
                "Fix approved",
                f"Approved by {by}. The fix is running, and the recovery check comes after it.",
                payload={
                    "approval_request_id": str(approval_request_id),
                    "decided_by": decided_by,
                },
            )
        from .live_events import publish_lifecycle_event

        await publish_lifecycle_event(
            "approval_decided",
            incident_id=str(incident_id),
            alert_name=incident.title,
            summary="The fix was approved" if approved else "The fix was declined",
            org_id=str(cluster.org_id) if cluster else None,
            cluster_id=str(incident.cluster_id),
        )
    except Exception:
        logger.warning(
            "approval %s: the dashboard was not told of the decision (it stands)",
            approval_request_id,
            exc_info=True,
        )


async def decide_action_approval(
    *,
    approval_request_id: str,
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    approver_user_id: str,
    on_authorized: Optional[Callable[[], Awaitable[None]]] = None,
    decided_by: str = "human",
) -> Optional[str]:
    """Authorize and synchronously resume the one exact graph action pending
    on this ApprovalRequest — the same CAS-then-resume mission_control's
    dashboard endpoint performs, factored out so Slack can trigger it too.

    Returns the incident's newly computed status on success, or None if no
    ApprovalRequest matches the ownership scope (caller treats that as 404).
    Raises ApprovalValidationError("not_pending" | "expired" | "hash_mismatch")
    for the caller to translate into a user-facing message.

    ``on_authorized`` is awaited once, immediately after the approval is
    durably committed and before the graph is resumed. The resume below runs
    the remediation *and* its verification wait inline, which on the live
    ``3ed8be00`` run took 3 minutes — and Slack's confirmation was posted only
    after all of it returned, so the thread sat silent and then said
    "remediation is running" underneath the finished report. A caller that
    needs to tell a human "your command landed" hooks it here, where the only
    claim being made is one the CAS has already made true. A failure in the
    callback is logged and swallowed: notifying is not allowed to undo an
    approval that is already committed.
    """
    from sqlalchemy import select, update

    from backend import database, models
    from sre_agent.checkpointer import durable_checkpointer_configured

    if not durable_checkpointer_configured():
        raise RuntimeError("A durable checkpointer is required for approvals")

    async with database.AsyncSessionLocal() as db:
        await _lock_incident_for_remediation(
            db, uuid.UUID(str(incident_id)), uuid.UUID(str(cluster_id))
        )
        result = await db.execute(
            select(models.ApprovalRequest).where(
                models.ApprovalRequest.id == uuid.UUID(str(approval_request_id)),
                models.ApprovalRequest.incident_id == uuid.UUID(str(incident_id)),
                models.ApprovalRequest.organization_id == uuid.UUID(str(organization_id)),
                models.ApprovalRequest.cluster_id == uuid.UUID(str(cluster_id)),
            )
        )
        pending = result.scalar_one_or_none()
        if pending is None:
            return None

        now = utc_now()
        # An approver reaching this line has already had their Slack identity
        # and admin role freshly re-verified for *this* decide call — expiry
        # is a clock papercut on the plan proposal, not a re-authorization
        # requirement, so a still-pending (never approved/rejected) request
        # that has merely gone stale is renewed rather than refused. This
        # only fires while status is still "pending": an already
        # approved/rejected/expired-and-superseded row is untouched.
        if pending.status == models.ApprovalStatus.PENDING and is_expired(pending.expires_at, now):
            cluster = await db.get(models.Cluster, uuid.UUID(str(cluster_id)))
            pending.expires_at = now + approval_ttl(cluster)
            await db.flush()

        # Slack's "approve fix" only names the incident, not the action hash —
        # it trusts whichever plan is currently pending rather than requiring
        # the hash to be retyped, so submitted == stored here by construction.
        validate_pending_approval(
            status=pending.status,
            stored_action_hash=pending.action_hash,
            submitted_action_hash=pending.action_hash,
            expires_at=pending.expires_at,
            now=now,
        )

        from sre_agent.agent_runtime import get_agent_runtime
        from sre_agent.cluster_context import cluster_llm

        try:
            runtime = await get_agent_runtime(uuid.UUID(str(cluster_id)))
        except Exception as exc:
            raise RuntimeError("Agent system unavailable") from exc
        graph = runtime.graph
        from sre_agent import tracing

        org_langfuse = runtime.context.org_langfuse_credentials()

        def resume_config(state_values: Any = None) -> Optional[Dict[str, Any]]:
            return resume_remediation_config(
                thread_id=pending.thread_id,
                context=runtime.context,
                incident_id=incident_id,
                approver_user_id=approver_user_id,
                approval_request_id=pending.id,
                action_hash=pending.action_hash,
                state_values=state_values,
                org_langfuse=org_langfuse,
            )

        config = resume_config()
        configurable = (config or {}).get("configurable", {})
        if configurable.get("thread_id") != pending.thread_id:
            raise RuntimeError("Durable checkpointing is required for approvals")

        try:
            snapshot = await graph.aget_state(config)
        except Exception as exc:
            raise RuntimeError("Pending graph interrupt unavailable") from exc

        interrupt_payload = current_approval_interrupt(snapshot)
        if not interrupt_payload:
            raise ApprovalValidationError("not_pending")
        interrupt_report = interrupt_payload.get("report")
        if not isinstance(interrupt_report, dict):
            raise ApprovalValidationError("not_pending")
        current_hash = compute_action_hash(interrupt_report)
        if (
            str(interrupt_payload.get("approval_request_id")) != str(pending.id)
            or str(interrupt_payload.get("thread_id")) != pending.thread_id
            or not secrets.compare_digest(
                str(interrupt_payload.get("action_hash", "")), pending.action_hash
            )
            or not secrets.compare_digest(current_hash, pending.action_hash)
        ):
            raise ApprovalValidationError("hash_mismatch")
        # Remediate under the run identity the plan was proposed under.
        paused_state = snapshot.values
        config = resume_config(paused_state)

        cas = await db.execute(
            update(models.ApprovalRequest)
            .where(
                models.ApprovalRequest.id == pending.id,
                models.ApprovalRequest.status == models.ApprovalStatus.PENDING,
            )
            .values(
                status=models.ApprovalStatus.APPROVED,
                approver_user_id=uuid.UUID(str(approver_user_id)),
                # A person, unless the acceptance harness says it is the one asking.
                decided_by=decided_by,
                decided_at=now,
            )
        )
        if cas.rowcount != 1:
            await db.rollback()
            raise ApprovalValidationError("not_pending")
        await db.commit()

    await notify_authorized(on_authorized, approval_request_id)
    await announce_approval_decided(
        incident_id=incident_id,
        approval_request_id=approval_request_id,
        approver_user_id=approver_user_id,
        decided_by=decided_by,
    )

    from langgraph.types import Command

    from .redis_state_store import get_state_store

    state_store = get_state_store()
    session_id = str(incident_id)

    # Stream (not a single ainvoke) so the redis-backed live status that
    # Slack/dashboard "what's happening right now" questions read
    # (state_store, keyed by incident id — see agent_runtime.py's
    # _run_graph_impl) keeps advancing through the post-approval remediation
    # nodes too, instead of going stale the moment the graph resumes.
    output: Dict[str, Any] = {}
    try:
        async with tracing.trace_run(
            "resume-remediation",
            org_langfuse=org_langfuse,
            input={
                "approved_plan": (interrupt_report or {}).get("actions")
                or interrupt_report,
                "approved_by": str(approver_user_id),
                "incident_id": str(incident_id),
            },
            metadata={
                "incident_id": str(incident_id),
                "approval_request_id": str(pending.id),
            },
        ) as traced_run:
            # The runbook written after a verified fix calls the model too.
            with cluster_llm(runtime.context):
                async for event in graph.astream(
                    Command(
                        resume={
                            "approved": True,
                            "approval_request_id": str(pending.id),
                            "action_hash": pending.action_hash,
                        }
                    ),
                    config=config,
                ):
                    for node_name, node_output in event.items():
                        if isinstance(node_output, dict):
                            output = {**output, **node_output}
                        state_store.set(
                            session_id,
                            {
                                "status": "RUNNING",
                                "current_node": node_name,
                                "timestamp": utc_now().isoformat(),
                            },
                            ttl=3600,
                        )
            traced_run.set_output(
                {
                    "act_report": (output.get("metadata") or {}).get("act_report"),
                    "summary": output.get("final_response"),
                }
            )
    except Exception as exc:
        state_store.set(session_id, {"status": "ERROR", "error": str(exc)}, ttl=3600)
        await record_resumed_run(
            paused_state,
            approval_request_id=str(pending.id),
            status="error",
            error_type=type(exc).__name__,
        )
        raise RuntimeError("Approved action failed to resume") from exc
    await record_resumed_run(
        paused_state, approval_request_id=str(pending.id), status="success"
    )

    # Terminal live state. Without this the last thing written is the final
    # node's "RUNNING", so "what's happening right now" keeps answering with a
    # node that finished minutes ago until the 3600s TTL expires.
    state_store.set(
        session_id,
        {
            "status": "COMPLETED",
            "current_node": None,
            "timestamp": utc_now().isoformat(),
        },
        ttl=3600,
    )

    if not isinstance(output, dict) or not output:
        return None

    from sre_agent.incident_status import (
        compute_incident_status,
        effective_status_after_run,
        resolved_at_for_status,
    )

    act_report = (output.get("metadata") or {}).get("act_report")
    verification = (act_report or {}).get("verification")
    computed_status = compute_incident_status(output, act_report, verification)
    # Lock the final write against Alertmanager recovery. Findings may finish
    # after recovery, but their graph-local status cannot reopen the incident.
    async with database.AsyncSessionLocal() as db:
        incident_result = await db.execute(
            select(models.Incident)
            .where(models.Incident.id == uuid.UUID(str(incident_id)))
            .with_for_update()
        )
        incident = incident_result.scalar_one_or_none()
        persisted_status = getattr(incident, "status", None)
        effective_status = effective_status_after_run(
            persisted_status, computed_status
        )
        incident_values: Dict[str, Any] = {"status": effective_status}
        if (
            getattr(persisted_status, "value", persisted_status)
            != models.IncidentStatus.RESOLVED.value
        ):
            incident_values["resolved_at"] = resolved_at_for_status(
                effective_status, utc_now()
            )
        await db.execute(
            update(models.Incident)
            .where(models.Incident.id == uuid.UUID(str(incident_id)))
            .values(**incident_values)
        )
        await db.commit()

    return effective_status

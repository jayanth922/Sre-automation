#!/usr/bin/env python3
"""A10 verified-only learning: promote successful exemplars only after objective recovery.

Blocked, dry-run, failed, and unknown outcomes never become successful memory,
skills, or runbooks. Negative examples are retained with provenance so the system
can learn what not to repeat, and artifacts can be invalidated when evidence
reverses. A run that only handed the incident to a person teaches neither: the
agent changed nothing, so nothing it did was shown to work or to fail.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Optional

SCHEMA_VERSION = 1
OutcomeClass = Literal[
    "verified_success",
    "dry_run",
    "blocked",
    "failed",
    "unknown",
    "incomplete",
    "handed_off",
]
ArtifactKind = Literal["memory", "skill", "runbook"]
_SUCCESS_STATUSES = {"EXECUTED", "OK", "SUCCESS", "REVERT_REQUESTED"}


class VerifiedLearningError(ValueError):
    """Learning evidence is incomplete or cannot authorize promotion."""


@dataclass(frozen=True)
class LearningEligibility:
    eligible_for_success: bool
    outcome_class: OutcomeClass
    reasons: tuple[str, ...]
    verification_status: Optional[str]
    incident_status: Optional[str]
    live_executed_count: int
    dry_run_only: bool
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LearningProvenance:
    incident_id: str
    verification_status: str
    outcome_class: OutcomeClass
    artifact_kind: ArtifactKind
    reviewer_id: Optional[str] = None
    run_manifest_sha256: Optional[str] = None
    config_fingerprint: Optional[str] = None
    oracle_probe_sha256: Optional[str] = None
    recorded_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["recorded_at"] = self.recorded_at.isoformat()
        return value


@dataclass(frozen=True)
class NegativeExemplar:
    exemplar_id: str
    outcome_class: OutcomeClass
    incident_id: str
    summary: str
    actions: tuple[dict[str, Any], ...]
    provenance: LearningProvenance
    invalidated: bool = False
    invalidation_reason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["actions"] = list(self.actions)
        value["provenance"] = self.provenance.to_dict()
        return value


# Incident statuses that do not contradict a RESOLVED verification.
#
# This gate is a cross-check, not a second oracle: by the time it is reached
# the verification oracle has already returned RESOLVED, and its job is only to
# reject a run whose incident row says something incompatible
# (REMEDIATION_FAILED, VERIFICATION_UNKNOWN, AWAITING_APPROVAL...).
#
# It used to demand RESOLVED exactly, which no live run can ever present.
# `incident_status.compute_incident_status` — the caller's only source of this
# argument (graph_builder, act_phase, mission_control) — returns
# PENDING_ACKNOWLEDGMENT for a verified fix and never returns RESOLVED at all;
# only a human's later "acknowledge" advances the row. So every verified
# success fell through to `incomplete`, `eligible_for_success` was always
# False, and the self-improving loop could only ever record negative
# exemplars and write negative runbooks. The live run on 2026-09-14 confirmed
# it: verification RESOLVED, 1/1 mutation EXECUTED, and still
# "wrote negative runbook -> ... (incomplete)".
_VERIFIED_INCIDENT_STATUSES = {"RESOLVED", "PENDING_ACKNOWLEDGMENT", ""}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _status(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(_get(value, "status", value) or "").strip().upper()
    return text or None


def _list_actions(*groups: Any) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for group in groups:
        if not group:
            continue
        values = group if isinstance(group, list) else [group]
        for item in values:
            if isinstance(item, dict):
                actions.append(item)
            elif item is not None:
                actions.append(
                    {
                        "action_type": str(_get(item, "action_type", "")),
                        "target": str(_get(item, "target", "")),
                        "status": str(_get(item, "status", "")),
                    }
                )
    return actions


def live_executed_actions(
    live_results: Any = None,
    executed: Any = None,
) -> list[dict[str, Any]]:
    """Return only actions that actually mutated (or succeeded live), not dry-runs."""
    try:
        from .executor import NON_MUTATING_ACTIONS
    except ImportError:  # this module is also loaded by path, with no package
        from sre_agent.executor import NON_MUTATING_ACTIONS

    selected: list[dict[str, Any]] = []
    for action in _list_actions(live_results, executed):
        status = str(action.get("status", "") or "").upper()
        mode = str(action.get("mode", "") or "").lower()
        if mode in {"dry_run", "dry-run"}:
            continue
        if status == "DRY_RUN":
            continue
        # A successful page is not a successful fix, and neither is a
        # successful read. Counting either as one would let "escalate to a
        # human" or "dump the deployment config" be promoted as a verified
        # remediation the agent should reach for again.
        if str(action.get("action_type", "") or "").lower() in NON_MUTATING_ACTIONS:
            continue
        if status in _SUCCESS_STATUSES:
            selected.append(action)
    return selected


def live_failed_actions(live_results: Any = None) -> list[dict[str, Any]]:
    """Mutating actions the executor issued live that came back an error.

    A run whose every mutating call errored is not a dry run — the plan was
    approved, the calls went out, and the cluster rejected them. Grading it
    ``dry_run`` (which is what happened to `be398969` on 2026-09-15, where
    the dry-run planning pass left two read-only actions in ``executed``
    while all three live kubectl calls failed) files a real failure under a
    class that means "nothing was ever attempted", and writes the negative
    exemplar with the wrong outcome.
    """
    try:
        from .executor import NON_MUTATING_ACTIONS
    except ImportError:  # loaded by path, with no package
        from sre_agent.executor import NON_MUTATING_ACTIONS

    return [
        action
        for action in _list_actions(live_results)
        if str(action.get("status", "") or "").upper() == "ERROR"
        and str(action.get("action_type", "") or "").lower() not in NON_MUTATING_ACTIONS
    ]


def handed_off_only(
    act_report: Any = None, live_results: Any = None, executed: Any = None
) -> bool:
    """Did the plan change nothing and really page a person?

    Every action counts, including those policy blocked or the executor
    refused: a plan that wanted a change and did not get one is not a handoff.
    """
    try:
        from .executor import NON_MUTATING_ACTIONS, NOTIFY_ONLY_ACTIONS
    except ImportError:  # loaded by path, with no package
        from sre_agent.executor import NON_MUTATING_ACTIONS, NOTIFY_ONLY_ACTIONS

    def action_type(action: dict[str, Any]) -> str:
        return str(action.get("action_type", "") or "").lower()

    planned = _list_actions(_get(act_report, "action_reports"), executed, live_results)
    if any(action_type(action) not in NON_MUTATING_ACTIONS for action in planned):
        return False
    return any(
        action_type(action) in NOTIFY_ONLY_ACTIONS
        and str(action.get("status", "") or "").upper() in _SUCCESS_STATUSES
        for action in _list_actions(live_results)
    )


LearningOutcome = Literal["stored", "stored_negative", "not_stored", "failed"]


def learning_outcome(
    outcome: LearningOutcome, reason: str, reference: Any = None
) -> dict[str, Any]:
    """What became of one learned artifact, and why, for the act report.

    `stored`: kept as a success to reuse. `stored_negative`: kept as what not
    to repeat. `not_stored`: deliberately, or for want of somewhere to put it.
    `failed`: a write was attempted and did not happen. Exceptions go in by
    type name only; their text can carry a connection string.
    """
    return {
        "outcome": outcome,
        "reason": reason,
        "reference": str(reference) if reference else None,
    }


def writes_frozen_outcome(arm: str) -> dict[str, Any]:
    return learning_outcome(
        "not_stored",
        "learned-memory writes are switched off for this process "
        f"(SENTINEL_ABLATION_ARM={arm})",
    )


def not_a_success_reason(eligibility: Any) -> str:
    """Why a run may not become a successful exemplar, in its own reasons."""
    reasons = "; ".join(str(r) for r in (_get(eligibility, "reasons") or []))
    outcome = str(_get(eligibility, "outcome_class") or "unknown")
    return f"the run was not a verified success ({outcome}{': ' + reasons if reasons else ''})"


def assess_learning_eligibility(
    *,
    act_report: Any = None,
    verification_outcome: Any = None,
    incident_status: Any = None,
    live_results: Any = None,
    executed: Any = None,
    human_approved: Optional[bool] = None,
) -> LearningEligibility:
    """Decide whether an investigation may become a successful exemplar.

    ``human_approved`` is the caller's already-verified answer to "did a person
    authorize this plan?". `graph_builder` computes it by comparing the stored
    approval's `action_hash` against the plan it is about to run, in constant
    time, and that boolean is the only trustworthy form of the fact — so it is
    passed in rather than re-derived here. When it is not supplied the report
    is consulted, which is what non-graph callers (and the tests) rely on.
    """
    reasons: list[str] = []
    verification = _status(verification_outcome)
    if verification is None and act_report is not None:
        verification = _status(_get(act_report, "verification"))
    if live_results is None and act_report is not None:
        live_results = _get(act_report, "live_results")
    if executed is None and act_report is not None:
        executed = _get(act_report, "executed")

    live = live_executed_actions(live_results=live_results, executed=executed)
    failed_live = live_failed_actions(live_results=live_results)
    dry_run_candidates = [
        action
        for action in _list_actions(executed, live_results)
        if str(action.get("status", "")).upper() == "DRY_RUN"
        or str(action.get("mode", "")).lower() in {"dry_run", "dry-run"}
        or (
            not str(action.get("status", "")).strip()
            and action in _list_actions(executed)
            and not live
        )
    ]
    aggregate = str(_get(act_report, "aggregate_decision", "") or "").lower()
    # An `ActReport` has no `approval` field, so reading the approval off the
    # report alone made `human_approved` permanently False: the escape hatch
    # below — "blocked, but a human said yes" — was dead code. `graph_builder`
    # attaches the approval to the report *payload* (a dict) and passes the
    # ActReport *object* to the learning step, so the fact never arrived.
    #
    # A plan is aggregated as `blocked` when any single action is blocked by
    # policy, so this is not an edge case: the live run on 2026-09-14 had one
    # policy-blocked `rollback` among five actions, a human approved in Slack,
    # 1/1 mutating action EXECUTED, verification RESOLVED — and the outcome
    # was still graded `blocked`, writing a negative runbook for a fix that
    # worked.
    if human_approved is None:
        approval = _get(act_report, "approval", {}) or {}
        human_approved = _get(approval, "status") == "approved"
    else:
        human_approved = bool(human_approved)
    plan_present = bool(_get(act_report, "plan_present", True))
    status_name = None
    if incident_status is not None:
        status_name = str(
            getattr(incident_status, "value", incident_status) or ""
        ).upper()

    if not plan_present and verification != "RESOLVED":
        reasons.append("no remediation plan was present")
        outcome: OutcomeClass = "incomplete"
    elif aggregate in {"blocked", "block"} and not human_approved:
        reasons.append("plan was blocked without human approval")
        outcome = "blocked"
    elif handed_off_only(act_report, live_results, executed):
        # Ahead of the dry-run branch for the reason given below: the planning
        # pass leaves the escalation in `executed` as a dry run. On 2026-12-20
        # 77219d10 rightly paged a person about a payment provider's outage and
        # was written up as a negative runbook, which taught the next run not to.
        reasons.append("the plan changed nothing and handed the incident to a person")
        outcome = "handed_off"
    elif failed_live and not live:
        # Ordered ahead of the dry-run branch on purpose: the planning pass
        # leaves read-only actions in `executed` on every run, so a live run
        # that failed outright still looks like a dry run to the test below.
        reasons.append("every live mutating action failed")
        outcome = "failed"
    elif dry_run_candidates and not live:
        reasons.append("only dry-run actions were observed")
        outcome = "dry_run"
    elif verification is None:
        reasons.append("objective verification is missing")
        outcome = "incomplete"
    elif verification == "FAILED":
        reasons.append("verification reported FAILED")
        outcome = "failed"
    elif verification in {"UNKNOWN", "VERIFICATION_UNKNOWN"}:
        reasons.append("verification reported UNKNOWN")
        outcome = "unknown"
    elif verification != "RESOLVED":
        reasons.append(f"verification status {verification} is not RESOLVED")
        outcome = "unknown"
    elif not live:
        reasons.append("no live executed remediation action is present")
        outcome = "incomplete"
    elif status_name and status_name not in _VERIFIED_INCIDENT_STATUSES:
        reasons.append(f"incident status {status_name} contradicts a verified fix")
        outcome = "incomplete"
    else:
        outcome = "verified_success"

    if outcome != "verified_success" and not reasons:
        reasons.append(f"outcome class {outcome} cannot promote successful exemplars")

    return LearningEligibility(
        eligible_for_success=outcome == "verified_success",
        outcome_class=outcome,
        reasons=tuple(reasons),
        verification_status=verification,
        incident_status=status_name,
        live_executed_count=len(live),
        # `failed_live` disqualifies it: calls went out, so nothing about this
        # run was dry.
        dry_run_only=bool(dry_run_candidates) and not live and not failed_live,
    )


def build_provenance(
    *,
    incident_id: Optional[str],
    eligibility: LearningEligibility,
    artifact_kind: ArtifactKind,
    reviewer_id: Optional[str] = None,
    run_manifest_sha256: Optional[str] = None,
    config_fingerprint: Optional[str] = None,
    oracle_probe_sha256: Optional[str] = None,
) -> LearningProvenance:
    if not incident_id or not str(incident_id).strip():
        raise VerifiedLearningError("learned artifacts require an incident_id")
    if (
        eligibility.eligible_for_success
        and eligibility.verification_status != "RESOLVED"
    ):
        raise VerifiedLearningError(
            "successful exemplars require RESOLVED verification"
        )
    return LearningProvenance(
        incident_id=str(incident_id).strip(),
        verification_status=eligibility.verification_status or "MISSING",
        outcome_class=eligibility.outcome_class,
        artifact_kind=artifact_kind,
        reviewer_id=reviewer_id,
        run_manifest_sha256=run_manifest_sha256,
        config_fingerprint=config_fingerprint,
        oracle_probe_sha256=oracle_probe_sha256,
    )


def negative_exemplar_id(
    *,
    incident_id: str,
    outcome_class: OutcomeClass,
    actions: list[dict[str, Any]],
) -> str:
    digest = hashlib.sha256(
        json.dumps(
            {
                "incident_id": incident_id,
                "outcome_class": outcome_class,
                "actions": actions,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return f"neg-{outcome_class}-{digest[:16]}"


def build_negative_exemplar(
    *,
    eligibility: LearningEligibility,
    incident_id: Optional[str],
    summary: str,
    actions: list[dict[str, Any]],
    reviewer_id: Optional[str] = None,
    run_manifest_sha256: Optional[str] = None,
    config_fingerprint: Optional[str] = None,
) -> NegativeExemplar:
    if eligibility.eligible_for_success:
        raise VerifiedLearningError("verified success is not a negative exemplar")
    if eligibility.outcome_class == "handed_off":
        raise VerifiedLearningError("a handoff is not a negative exemplar")
    if not incident_id or not str(incident_id).strip():
        raise VerifiedLearningError("negative exemplars require an incident_id")
    provenance = build_provenance(
        incident_id=incident_id,
        eligibility=eligibility,
        artifact_kind="skill",
        reviewer_id=reviewer_id,
        run_manifest_sha256=run_manifest_sha256,
        config_fingerprint=config_fingerprint,
    )
    return NegativeExemplar(
        exemplar_id=negative_exemplar_id(
            incident_id=str(incident_id),
            outcome_class=eligibility.outcome_class,
            actions=actions,
        ),
        outcome_class=eligibility.outcome_class,
        incident_id=str(incident_id),
        summary=summary or eligibility.outcome_class,
        actions=tuple(actions),
        provenance=provenance,
    )


def memory_metadata_for_promotion(
    *,
    eligibility: LearningEligibility,
    provenance: LearningProvenance,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if not eligibility.eligible_for_success:
        raise VerifiedLearningError(
            "blocked/dry-run/failed/unknown outcomes cannot become successful memory"
        )
    payload = dict(extra or {})
    payload.update(
        {
            "learning_schema_version": SCHEMA_VERSION,
            "learning_outcome": "verified_success",
            "verification_status": provenance.verification_status,
            "incident_id": provenance.incident_id,
            "reviewer_id": provenance.reviewer_id,
            "run_manifest_sha256": provenance.run_manifest_sha256,
            "config_fingerprint": provenance.config_fingerprint,
            "oracle_probe_sha256": provenance.oracle_probe_sha256,
            "promoted_at": provenance.recorded_at.isoformat(),
        }
    )
    return payload

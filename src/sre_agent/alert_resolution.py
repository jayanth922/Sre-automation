#!/usr/bin/env python3
"""Reconcile Alertmanager *resolved* notifications with open incidents.

Firing alerts create incidents; resolved alerts must not be ignored. External
clear closes the alert-driven incident lifecycle, but is not evidence that a
Sentinel remediation succeeded and never masks a failed remediation
(`REMEDIATION_FAILED` stays failed with a timeline note). Nor is a clear caused
by the workload crashing: an OOMKilled or crashed container drops the very
signal the alert watches while the fault is still there, so the incident stays
open with a note instead of closing as resolved. Nor is a clear that lands
while a Sentinel write is being verified: that may be our own fix taking
effect, so verification, not the clear, decides the outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

# Compare by value so unit tests that load models via importlib stay compatible.
_ACTIVE_VALUES = frozenset(
    {
        "open",
        "investigating",
        "investigated",
        "awaiting_approval",
        "remediation_in_progress",
        "remediation_failed",
        "verification_unknown",
    }
)
_FAILED = "remediation_failed"
_IN_PROGRESS = "remediation_in_progress"
_RESOLVED = "resolved"


def _status_value(status: Any) -> Optional[str]:
    if status is None:
        return None
    if hasattr(status, "value"):
        return str(status.value)
    return str(status)


@dataclass(frozen=True)
class ResolvedAlertDecision:
    """Outcome of correlating a resolved alert with an incident."""

    matched: bool
    previous_status: Optional[str]
    new_status: Optional[str]
    mark_resolved: bool
    masked_failed_remediation: bool
    reason: str
    cleared_by_workload_crash: bool = False
    awaiting_verification: bool = False


def is_active_incident_status(status: Any) -> bool:
    """True when the incident is still open for alert correlation."""
    value = _status_value(status)
    return value in _ACTIVE_VALUES if value else False


def reconcile_resolved_alert(
    current_status: Any, *, workload_crashed: bool = False
) -> ResolvedAlertDecision:
    """Decide how an external alert-clear updates an incident.

    Rules:
    - No active incident → no-op (caller may have nothing to update).
    - ``remediation_failed`` → keep failed; do **not** set resolved.
    - The service's container terminated after the incident opened → keep the
      current status; do **not** set resolved. Live on 2026-09-29 (E2E Run 1)
      a checkout memory leak "resolved" 56 seconds after the pod was
      OOMKilled: the restart reset the leaking gauge, the alert cleared, and
      the incident closed while the leak was still running.
    - ``remediation_in_progress`` → keep it; do **not** set resolved. A
      Sentinel write has been applied and is being verified, so the clear may
      be that write working. Calling it external closed rehearsal 4's incident
      (2026-12-19) and announced that no further write would run while our
      approved rollback was being verified. If the run dies, the stranded-
      remediation sweep moves the incident to ``verification_unknown``.
    - Any other active status → resolved (the source-alert lifecycle ended).
    """
    value = _status_value(current_status)
    if value not in _ACTIVE_VALUES:
        return ResolvedAlertDecision(
            matched=False,
            previous_status=value,
            new_status=None,
            mark_resolved=False,
            masked_failed_remediation=False,
            reason="no_active_incident",
        )

    if value == _FAILED:
        return ResolvedAlertDecision(
            matched=True,
            previous_status=value,
            new_status=_FAILED,
            mark_resolved=False,
            masked_failed_remediation=True,
            reason="alert_cleared_but_remediation_failed",
        )

    if workload_crashed:
        return ResolvedAlertDecision(
            matched=True,
            previous_status=value,
            new_status=value,
            mark_resolved=False,
            masked_failed_remediation=False,
            reason="alert_cleared_by_workload_crash",
            cleared_by_workload_crash=True,
        )

    if value == _IN_PROGRESS:
        return ResolvedAlertDecision(
            matched=True,
            previous_status=value,
            new_status=value,
            mark_resolved=False,
            masked_failed_remediation=False,
            reason="alert_cleared_during_remediation",
            awaiting_verification=True,
        )

    return ResolvedAlertDecision(
        matched=True,
        previous_status=value,
        new_status=_RESOLVED,
        mark_resolved=True,
        masked_failed_remediation=False,
        reason="alert_cleared_external_lifecycle",
    )

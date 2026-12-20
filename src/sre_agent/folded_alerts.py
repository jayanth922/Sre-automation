"""The other alerts an investigation has to account for.

An alert on a service that already has an open incident is folded into that
incident (`api/v1/alerts.py::_fold_alert_into_incident`) instead of opening a
second paid investigation. The fold promised that the work in progress covers
it, but nothing told that work the alert existed. On 2026-12-20 (incident
76366c5b) `CheckoutHighLatency` was folded nine seconds before the first
finding; the specialists measured a 4.9s p99, and the diagnosis still filed it
under "cause or effect unknown" and proposed a fix for the error rate alone.

Read at the moment of use, never cached in graph state: a fold usually lands
while the investigation is already running.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Sequence

from .prompt_guard import wrap_untrusted

logger = logging.getLogger(__name__)

FOLD_EVENT_TYPE = "correlated_alert_folded"

# A service under a hard fault fires a handful of rules, not dozens. The bound
# keeps a misconfigured rule group from filling the prompt.
MAX_FOLDED_ALERTS = 8
_DESCRIPTION_MAX_CHARS = 400


def folded_alerts_from_payloads(payloads: Sequence[Optional[str]]) -> List[Dict[str, Any]]:
    """Distinct folded alerts, in the order they first arrived."""
    folded: Dict[str, Dict[str, Any]] = {}
    for raw in payloads:
        try:
            payload = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        name = str(payload.get("alertname") or payload.get("folded_title") or "").strip()
        if not name or name in folded:
            continue
        folded[name] = {
            "alertname": name,
            "labels": payload.get("labels") if isinstance(payload.get("labels"), dict) else {},
            "summary": str(payload.get("summary") or "").strip(),
            "description": str(payload.get("description") or "").strip(),
            "starts_at": str(payload.get("starts_at") or "").strip(),
        }
    return list(folded.values())[:MAX_FOLDED_ALERTS]


async def read_folded_alerts(incident_id: Any) -> List[Dict[str, Any]]:
    """Alerts folded into this incident so far. Empty on any failure: a missing
    list degrades the diagnosis, an exception here would cancel it."""
    if not incident_id:
        return []
    try:
        incident_uuid = uuid.UUID(str(incident_id))
    except ValueError:
        return []
    try:
        from sqlalchemy import select

        from backend import database, models

        async with database.AsyncSessionLocal() as db:
            result = await db.execute(
                select(models.IncidentTimelineEvent.payload_json)
                .filter(
                    models.IncidentTimelineEvent.incident_id == incident_uuid,
                    models.IncidentTimelineEvent.event_type == FOLD_EVENT_TYPE,
                )
                .order_by(models.IncidentTimelineEvent.sequence)
            )
            return folded_alerts_from_payloads(list(result.scalars().all()))
    except Exception as exc:
        logger.warning("Folded alerts for %s not read: %s", incident_id, exc)
        return []


def render_folded_alerts(folded: Sequence[Dict[str, Any]]) -> str:
    """The prompt block naming every other alert, or "" when there is none."""
    if not folded:
        return ""
    lines: List[str] = []
    for alert in folded:
        parts = [f"- {alert['alertname']}"]
        text = alert.get("description") or alert.get("summary")
        if text:
            parts.append(text[:_DESCRIPTION_MAX_CHARS])
        if alert.get("starts_at"):
            parts.append(f"started at {alert['starts_at']}")
        lines.append("; ".join(parts))
    return (
        "Other alerts firing on this same service, attached to this incident. "
        "No other investigation covers them:\n"
        f"{wrap_untrusted('folded_alerts', chr(10).join(lines))}\n"
        "Each crossed its own rule, so each is a symptom to explain, not "
        "background noise. Measure its signal. Either a reading shows the main "
        "fault produces it, or it is a second fault of its own: say which, and "
        "never call it a side effect without that reading. If no reading "
        "settles it, name that as an unknown."
    )

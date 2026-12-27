"""What Sentinel itself did to this cluster lately, and what it met before.

A restart Sentinel ran for one incident looks, from inside the next one, like an
unexplained rollout minutes before the alert. In the 2026-12-27 acceptance run
five investigations chased one of its own restarts as a suspect, one
bad release was rolled back twice without anyone saying it was the same release,
and a repeated fault was investigated from nothing.

Two lists, kept apart because they are worth different things:

* **Own changes** come from the audit trail, so they are facts. Every specialist
  gets them: who made a rollout is something the cluster cannot tell it.
* **Earlier incidents** are what an earlier run concluded. That is a lead to
  check, so only the parts that weigh evidence get it (the reflector, the
  planner and chat), and a run that measures the system without learned memory
  never does.

Both reads return nothing on any failure: a missing list degrades an
investigation, an exception here would cancel it.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from .prompt_guard import wrap_untrusted
from .runbook_authority import NON_MUTATING_ACTIONS

logger = logging.getLogger(__name__)

# Carries the list to the specialists, the way the runbook already travels.
OWN_CHANGES_ANNOTATION = "recent_changes"

OWN_CHANGES_WINDOW = timedelta(hours=24)
MAX_OWN_CHANGES = 12
EARLIER_INCIDENTS_WINDOW = timedelta(days=7)
MAX_EARLIER_INCIDENTS = 3
_CAUSE_MAX_CHARS = 600


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _clock(value: Optional[datetime]) -> str:
    value = _utc(value)
    if value is None:
        return "time not recorded"
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _json_object(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _as_uuid(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def own_change_from_audit(row: Any) -> Optional[Dict[str, Any]]:
    """One audit row as a change to the cluster, or None if it was not one.

    The trail also holds invitations, settings, dry runs and looks at a
    deployment that changed nothing.
    """
    details = _json_object(getattr(row, "details", None))
    if str(details.get("mode") or "").lower() != "live":
        return None
    action = str(getattr(row, "action_type", "") or "").lower()
    if action in NON_MUTATING_ACTIONS:
        return None
    execution = _json_object(details.get("execution_detail"))
    return {
        "at": _utc(getattr(row, "timestamp", None)),
        "action": action,
        "target": str(getattr(row, "resource_target", "") or ""),
        "command": str(details.get("command") or ""),
        "incident_id": str(details.get("incident_id") or ""),
        "from_template": str(execution.get("from_template_hash") or ""),
        "to_template": str(execution.get("to_template_hash") or ""),
    }


async def read_own_changes(incident_id: Any) -> List[Dict[str, Any]]:
    """Live writes Sentinel made on this incident's cluster, oldest first."""
    incident_uuid = _as_uuid(incident_id)
    if incident_uuid is None:
        return []
    try:
        from sqlalchemy import func, select

        from backend import database, models

        async with database.AsyncSessionLocal() as db:
            incident = await db.get(models.Incident, incident_uuid)
            if incident is None:
                return []
            rows = (
                await db.execute(
                    select(models.AuditEvent)
                    .filter(
                        models.AuditEvent.cluster_id == incident.cluster_id,
                        models.AuditEvent.actor_type == "AGENT",
                        models.AuditEvent.outcome == "EXECUTED",
                        func.lower(models.AuditEvent.action_type).notin_(NON_MUTATING_ACTIONS),
                        models.AuditEvent.timestamp
                        >= datetime.now(timezone.utc) - OWN_CHANGES_WINDOW,
                    )
                    .order_by(models.AuditEvent.timestamp.desc())
                    .limit(MAX_OWN_CHANGES)
                )
            ).scalars().all()
            changes = [
                change for change in map(own_change_from_audit, reversed(rows)) if change
            ]
            titles: Dict[str, str] = {}
            wanted = {_as_uuid(change["incident_id"]) for change in changes} - {None}
            if wanted:
                found = await db.execute(
                    select(models.Incident.id, models.Incident.title).filter(
                        models.Incident.id.in_(wanted),
                        models.Incident.cluster_id == incident.cluster_id,
                    )
                )
                titles = {str(row.id): str(row.title or "") for row in found}
        for change in changes:
            change["incident_title"] = titles.get(change["incident_id"], "")
            change["this_incident"] = change["incident_id"] == str(incident_uuid)
        return changes
    except Exception as exc:
        logger.warning("Own changes for %s not read: %s", incident_id, exc)
        return []


def describe_own_changes(changes: Sequence[Dict[str, Any]]) -> str:
    """How many of each, then one plain line per change; "" when there is none.

    The count is stated because a model asked to count the lines gets it wrong.
    """
    if not changes:
        return ""
    counts = Counter((change.get("action"), change.get("target")) for change in changes)
    totals = ", ".join(f"{action} of {target} {n}" for (action, target), n in counts.items())
    lines: List[str] = [f"Count of the changes listed here: {totals}."]
    for change in changes:
        line = f"- {_clock(change.get('at'))}: {change.get('action')} of {change.get('target')}"
        if change.get("command"):
            line += f" (`{change['command']}`)"
        if change.get("from_template") and change.get("to_template"):
            line += (
                f", which took it off template {change['from_template']} and back "
                f"to {change['to_template']}"
            )
        if change.get("this_incident"):
            line += ", for this incident"
        elif change.get("incident_title"):
            line += f", for an earlier incident: {change['incident_title']}"
        lines.append(line)
    return "\n".join(lines)


def render_own_changes(described: str) -> str:
    """The prompt block naming Sentinel's own changes, or "" when there is none."""
    described = (described or "").strip()
    if not described:
        return ""
    return (
        "Changes Sentinel itself made on this cluster in the last 24 hours, from "
        "its own audit record:\n"
        f"{wrap_untrusted('own_changes', described, max_len=None)}\n"
        "A rollout, a new pod or a restartedAt stamp at one of these times is "
        "Sentinel's own work: say so, and do not report it as an unknown "
        "person's change or as a new release. That settles who did it, not "
        "whether it did harm, so if the symptom began right after one, show the "
        "reading. A template named here as rolled back that is running again "
        "was put back after the rollback: say that the same release returned."
    )


def without_own_changes(alert_context: Any) -> Any:
    """The alert without the list, for a prompt that prints a fresh one."""
    annotations = getattr(alert_context, "annotations", None)
    if not isinstance(annotations, dict) or OWN_CHANGES_ANNOTATION not in annotations:
        return alert_context
    return alert_context.model_copy(
        update={
            "annotations": {
                key: value
                for key, value in annotations.items()
                if key != OWN_CHANGES_ANNOTATION
            }
        }
    )


def _cause_from_summary(summary: Optional[str]) -> str:
    """The opening of a stored report: its TL;DR, without the headings."""
    text = (summary or "").strip()
    match = re.search(r"##\s*TL;?DR\s*\n(.*?)(?=\n##\s|\Z)", text, re.S | re.I)
    text = re.sub(r"\s+", " ", match.group(1) if match else text).strip()
    if len(text) <= _CAUSE_MAX_CHARS:
        return text
    cut = text[:_CAUSE_MAX_CHARS]
    end = cut.rfind(". ") + 1
    return cut[: end or cut.rfind(" ")].rstrip()


async def read_earlier_incidents(incident_id: Any) -> List[Dict[str, Any]]:
    """Finished incidents of the same alert on the same service, newest first."""
    from .ablation import current_ablation

    incident_uuid = _as_uuid(incident_id)
    if incident_uuid is None or not current_ablation().reads_learned_memory:
        return []
    try:
        from sqlalchemy import select

        from backend import database, models

        async with database.AsyncSessionLocal() as db:
            incident = await db.get(models.Incident, incident_uuid)
            if incident is None:
                return []
            rows = (
                await db.execute(
                    select(models.Incident)
                    .filter(
                        models.Incident.cluster_id == incident.cluster_id,
                        models.Incident.id != incident_uuid,
                        # "[service] Alert", so equal titles are the same rule
                        # on the same service.
                        models.Incident.title == incident.title,
                        models.Incident.status == models.IncidentStatus.RESOLVED,
                        models.Incident.summary.isnot(None),
                        models.Incident.created_at < incident.created_at,
                        models.Incident.created_at
                        >= incident.created_at - EARLIER_INCIDENTS_WINDOW,
                    )
                    .order_by(models.Incident.created_at.desc())
                    .limit(MAX_EARLIER_INCIDENTS)
                )
            ).scalars().all()
            return [
                {
                    "title": str(row.title or ""),
                    "opened_at": _utc(row.created_at),
                    "resolved_at": _utc(row.resolved_at),
                    "cause": _cause_from_summary(row.summary),
                }
                for row in rows
            ]
    except Exception as exc:
        logger.warning("Earlier incidents for %s not read: %s", incident_id, exc)
        return []


def render_earlier_incidents(earlier: Sequence[Dict[str, Any]]) -> str:
    """The prompt block naming earlier incidents of this alert, or ""."""
    if not earlier:
        return ""
    lines = [
        f"- opened {_clock(item.get('opened_at'))}, closed "
        f"{_clock(item.get('resolved_at'))}. What that run concluded: "
        f"{item.get('cause') or 'not recorded'}"
        for item in earlier
    ]
    return (
        "This same alert opened these earlier incidents on this service:\n"
        f"{wrap_untrusted('earlier_incidents', chr(10).join(lines), max_len=None)}\n"
        "This is a lead, not evidence about today. Say that the alert has come "
        "back, and check with today's readings whether the cause is the same. "
        "If it is, the earlier fix did not remove it: say so."
    )


async def incident_history_block(
    incident_id: Any, *, earlier_incidents: bool = True
) -> str:
    """Both lists, read now, for a prompt that weighs evidence."""
    blocks = [render_own_changes(describe_own_changes(await read_own_changes(incident_id)))]
    if earlier_incidents:
        blocks.append(render_earlier_incidents(await read_earlier_incidents(incident_id)))
    return "\n\n".join(block for block in blocks if block)

"""Per-cluster AI recommendations based on incident history."""
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import crud, database, models
from sre_agent.api.v1.auth_deps import get_current_user_and_org, require_admin
from sre_agent.cluster_context import cluster_llm
from sre_agent.prompt_guard import wrap_untrusted_json
from sre_agent.spend_guard import DAILY_CAP, HALTED, INCIDENT_CAP, SpendRefused

router = APIRouter(
    prefix="/clusters",
    tags=["recommendations"],
    dependencies=[Depends(get_current_user_and_org)],
)


# Rows an act report lists that change nothing in the cluster.
_NOT_A_CHANGE = {"escalate", "inspect"}


def _repeat_alerts(incidents: List[Any], outcomes: Dict[uuid.UUID, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The five most frequent alerts, with what was tried and the newest cause.

    ``incidents`` is newest first. Names and counts alone only support generic
    advice, so each alert carries what the record says about it."""
    groups: Dict[str, List[Any]] = {}
    for incident in incidents:
        groups.setdefault(incident.title, []).append(incident)
    rows = []
    for title, group in sorted(groups.items(), key=lambda g: -len(g[1]))[:5]:
        tried: Dict[str, Dict[str, int]] = {}
        for incident in group:
            outcome = outcomes.get(incident.id) or {}
            done = sorted(
                {
                    str(a["action_type"])
                    for a in outcome.get("live_results") or []
                    if str(a.get("status")).upper() in {"EXECUTED", "SUCCESS"}
                    and a.get("action_type")
                    and a["action_type"] not in _NOT_A_CHANGE
                }
            )
            if not done:
                continue
            tally = tried.setdefault(" + ".join(done), {"times": 0, "recovered": 0})
            tally["times"] += 1
            verdict = str((outcome.get("verification") or {}).get("status")).upper()
            tally["recovered"] += verdict == "RESOLVED"
        rows.append(
            {
                "title": title,
                "count": len(group),
                "agent_fixes": tried,
                "latest_report": next(
                    (i.summary[:_REPORT_CHARS] for i in group if i.summary and not i.summary.startswith("Investigation stopped")),
                    None,
                ),
            }
        )
    return rows


# Enough for a report's short answer and its cause.
_REPORT_CHARS = 1500


async def _generate_recommendations(
    summary: Dict[str, Any], cluster: models.Cluster
) -> str:
    from langchain_core.messages import HumanMessage, SystemMessage

    from sre_agent.model_router import TaskType, route_llm

    with cluster_llm(cluster):
        llm = route_llm(
            TaskType.AGGREGATION,
            use_fallback=False,
            router_enabled=cluster.llm_router_enabled,
        )

    system = (
        "You are a senior SRE advisor. Given a cluster's 30-day incident data, "
        "give up to 4 specific, actionable recommendations to stop these incidents coming back. "
        "Each alert lists how often it fired, which fixes the agent applied, how often they "
        "were confirmed to work, and the agent's newest report. Base every recommendation on "
        "that record and name the alert it comes from. A fix applied again and again means the "
        "cause is still there. Say so when the record is too thin to support a recommendation. "
        "Format each as: **[Category]** Recommendation text. "
        "Categories: Alerting, Capacity, Deployment, Observability, Resilience, On-Call. "
        "Be direct. No intros or conclusions."
    )

    user_msg = (
        f"Cluster: {summary['cluster_name']}\n"
        f"30-day incidents: {summary['total']} total, {summary['resolved']} resolved "
        f"({summary['resolution_rate']}% rate)\n"
        f"MTTR: {summary['mttr_minutes']} minutes\n"
        "Severity: "
        + ", ".join(f"{s['severity']}: {s['count']}" for s in summary["severity"])
        + "\nMost frequent alerts:\n"
        + wrap_untrusted_json("incident_history", summary["top_alerts"], max_len=None)
    )

    response = await llm.ainvoke([SystemMessage(content=system), HumanMessage(content=user_msg)])
    return response.content


def _refusal_message(refusal: SpendRefused) -> str:
    """Why there is no advice. The caps and totals are the host's, not a tenant's."""
    if refusal.reason == HALTED:
        return "Model spending is paused, so recommendations can't be generated right now."
    if refusal.reason in {DAILY_CAP, INCIDENT_CAP}:
        return "The model spending limit is reached, so recommendations can't be generated right now."
    return "Model spending couldn't be checked, so recommendations can't be generated right now."


async def _recommendations_response(
    cluster_id: uuid.UUID,
    user: models.User,
    db: AsyncSession,
    *,
    generate: bool,
) -> Dict[str, Any]:
    cluster = await db.get(models.Cluster, cluster_id)
    if not cluster or cluster.org_id != user.org_id:
        raise HTTPException(status_code=404, detail="Cluster not found")

    since = datetime.now(timezone.utc) - timedelta(days=30)

    stats_row = (await db.execute(
        select(
            func.count().label("total"),
            func.count().filter(models.Incident.status == models.IncidentStatus.RESOLVED).label("resolved"),
            func.avg(
                func.extract("epoch", models.Incident.resolved_at - models.Incident.created_at)
            ).filter(models.Incident.resolved_at.isnot(None)).label("avg_secs"),
        ).where(
            models.Incident.cluster_id == cluster_id,
            models.Incident.created_at >= since,
        )
    )).first()

    total = stats_row.total or 0
    resolved = stats_row.resolved or 0
    # AVG() arrives as a Decimal, which the API would send as a string.
    mttr = round(float(stats_row.avg_secs or 0) / 60, 1)
    rate = round(resolved / total * 100, 1) if total > 0 else 0.0

    if total == 0:
        return {
            "cluster_name": cluster.name,
            "recommendations": "No incidents in the last 30 days. System appears healthy — maintain current practices.",
            "unavailable": None,
            "stats": {"total": 0, "mttr_minutes": 0, "resolution_rate": 0.0},
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    stats = {"total": total, "mttr_minutes": mttr, "resolution_rate": rate}
    if not generate:
        return {
            "cluster_name": cluster.name,
            "recommendations": cluster.advice,
            "unavailable": None,
            "stats": stats,
            "generated_at": cluster.advice_at.isoformat() if cluster.advice_at else None,
        }

    recent = [i for i in await crud.get_incidents_for_cluster(db, cluster_id) if i.created_at >= since]
    outcomes = await crud.get_incident_outcomes(db, cluster_id)

    sev_rows = (await db.execute(
        select(models.Incident.severity, func.count().label("count"))
        .where(models.Incident.cluster_id == cluster_id, models.Incident.created_at >= since)
        .group_by(models.Incident.severity)
        .order_by(func.count().desc())
    )).fetchall()

    summary = {
        "cluster_name": cluster.name,
        "total": total,
        "resolved": resolved,
        "resolution_rate": rate,
        "mttr_minutes": mttr,
        "top_alerts": _repeat_alerts(recent, outcomes),
        "severity": [{"severity": r.severity.capitalize(), "count": r.count} for r in sev_rows],
    }

    recommendations: Optional[str] = None
    unavailable: Optional[str] = None
    try:
        recommendations = await _generate_recommendations(summary, cluster)
    except SpendRefused as refusal:
        unavailable = _refusal_message(refusal)
    if recommendations:
        cluster.advice = recommendations
        cluster.advice_at = datetime.now(timezone.utc)
        await db.commit()

    # A refused request leaves the last advice standing.
    return {
        "cluster_name": cluster.name,
        "recommendations": cluster.advice,
        "unavailable": unavailable,
        "stats": stats,
        "generated_at": cluster.advice_at.isoformat() if cluster.advice_at else None,
    }


@router.get("/{cluster_id}/recommendations")
async def get_cluster_recommendations(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """The last advice written, and the 30-day figures. Never calls a model."""
    return await _recommendations_response(cluster_id, user, db, generate=False)


@router.post("/{cluster_id}/recommendations", dependencies=[Depends(require_admin)])
async def generate_cluster_recommendations(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """Reliability advice written by a model from 30 days of incidents. Costs money, so admin only."""
    return await _recommendations_response(cluster_id, user, db, generate=True)

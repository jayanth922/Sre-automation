"""Per-cluster AI recommendations based on incident history."""
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend import database, models
from sre_agent.api.v1.auth_deps import get_current_user_and_org
from sre_agent.cluster_context import cluster_llm
from sre_agent.spend_guard import DAILY_CAP, HALTED, INCIDENT_CAP, SpendRefused

router = APIRouter(
    prefix="/clusters",
    tags=["recommendations"],
    dependencies=[Depends(get_current_user_and_org)],
)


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
        "provide exactly 4 specific, actionable recommendations to improve reliability. "
        "Format each as: **[Category]** Recommendation text. "
        "Categories: Alerting, Capacity, Deployment, Observability, Resilience, On-Call. "
        "Be direct. No intros or conclusions."
    )

    user_msg = (
        f"Cluster: {summary['cluster_name']}\n"
        f"30-day incidents: {summary['total']} total, {summary['resolved']} resolved "
        f"({summary['resolution_rate']}% rate)\n"
        f"MTTR: {summary['mttr_minutes']} minutes\n"
        f"Top alerts:\n" +
        "\n".join(f"  - {a['title']}: {a['count']}x" for a in summary["top_alerts"]) +
        f"\nSeverity: " +
        ", ".join(f"{s['severity']}: {s['count']}" for s in summary["severity"])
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
            "recommendations": None,
            "unavailable": None,
            "stats": stats,
            "generated_at": None,
        }

    top_rows = (await db.execute(
        select(models.Incident.title, func.count().label("count"))
        .where(models.Incident.cluster_id == cluster_id, models.Incident.created_at >= since)
        .group_by(models.Incident.title)
        .order_by(func.count().desc())
        .limit(5)
    )).fetchall()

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
        "top_alerts": [{"title": r.title, "count": r.count} for r in top_rows],
        "severity": [{"severity": r.severity.capitalize(), "count": r.count} for r in sev_rows],
    }

    recommendations: Optional[str] = None
    unavailable: Optional[str] = None
    try:
        recommendations = await _generate_recommendations(summary, cluster)
    except SpendRefused as refusal:
        unavailable = _refusal_message(refusal)

    return {
        "cluster_name": cluster.name,
        "recommendations": recommendations,
        "unavailable": unavailable,
        "stats": stats,
        "generated_at": (
            datetime.now(timezone.utc).isoformat() if recommendations else None
        ),
    }


@router.get("/{cluster_id}/recommendations")
async def get_cluster_recommendations(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """The 30-day figures advice would be based on. Never calls a model."""
    return await _recommendations_response(cluster_id, user, db, generate=False)


@router.post("/{cluster_id}/recommendations")
async def generate_cluster_recommendations(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """Reliability advice written by a model from 30 days of incidents. Costs money."""
    return await _recommendations_response(cluster_id, user, db, generate=True)

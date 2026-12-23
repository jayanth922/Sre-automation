"""Truthful cluster connectivity / heartbeat evaluation.

Observed evidence updates ``last_heartbeat``: an Alertmanager webhook, the edge
runtime, or the cluster's own Prometheus answering a query. Alertmanager only
calls while an alert fires, so the Prometheus check is what keeps a quiet,
healthy cluster online. A failed check writes nothing: the stored timestamp ages
and the reconcile step reclassifies it. Freshness is never fabricated.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Tuple

from backend.models import ClusterStatus

from .tenant_http import tenant_client

logger = logging.getLogger(__name__)

HEARTBEAT_SOURCE_ALERTMANAGER = "alertmanager"
HEARTBEAT_SOURCE_EDGE = "edge"
HEARTBEAT_SOURCE_PROMETHEUS = "prometheus"

_PROBE_TIMEOUT_SECONDS = 4.0
_PROBE_CONCURRENCY = 20


def probe_interval_seconds() -> float:
    return max(5.0, float(os.getenv("CLUSTER_PROBE_INTERVAL_SECONDS", "15")))


async def prometheus_answers(client, base_url: str) -> bool:
    """Whether this Prometheus answers a query right now."""
    try:
        response = await client.get(
            f"{base_url.rstrip('/')}/api/v1/query", params={"query": "vector(1)"}
        )
        return response.status_code == 200 and response.json().get("status") == "success"
    except Exception as exc:
        # The type only: the message can carry the saved URL and its login.
        logger.debug("Prometheus check failed: %s", type(exc).__name__)
        return False


async def probe_clusters(
    targets: Iterable[Tuple[uuid.UUID, str]],
) -> List[uuid.UUID]:
    """The clusters whose saved Prometheus answered. One slow cluster cannot
    hold up the others past the timeout."""
    gate = asyncio.Semaphore(_PROBE_CONCURRENCY)

    async def one(client, cluster_id: uuid.UUID, url: str) -> Optional[uuid.UUID]:
        async with gate:
            try:
                answered = await asyncio.wait_for(
                    prometheus_answers(client, url), _PROBE_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                answered = False
        return cluster_id if answered else None

    async with tenant_client(_PROBE_TIMEOUT_SECONDS) as client:
        found = await asyncio.gather(*(one(client, cid, url) for cid, url in targets))
    return [cluster_id for cluster_id in found if cluster_id]


def online_threshold_seconds() -> float:
    return float(os.getenv("CLUSTER_HEARTBEAT_ONLINE_SECONDS", "120"))


def degraded_threshold_seconds() -> float:
    return float(os.getenv("CLUSTER_HEARTBEAT_DEGRADED_SECONDS", "300"))


def stale_threshold_seconds() -> float:
    return float(os.getenv("CLUSTER_HEARTBEAT_STALE_SECONDS", "900"))


@dataclass(frozen=True)
class HeartbeatEvaluation:
    status: ClusterStatus
    reason: str
    age_seconds: Optional[float]
    source: Optional[str]


def _aware(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def evaluate_heartbeat(
    last_heartbeat: Optional[datetime],
    *,
    source: Optional[str] = None,
    now: Optional[datetime] = None,
    maintenance: bool = False,
) -> HeartbeatEvaluation:
    """Classify connectivity from observed heartbeat evidence only."""
    if maintenance:
        return HeartbeatEvaluation(
            status=ClusterStatus.MAINTENANCE,
            reason="maintenance",
            age_seconds=None,
            source=source,
        )

    observed = _aware(last_heartbeat)
    if observed is None:
        return HeartbeatEvaluation(
            status=ClusterStatus.OFFLINE,
            reason="never_seen",
            age_seconds=None,
            source=source,
        )

    current = _aware(now) or datetime.now(timezone.utc)
    age = max(0.0, (current - observed).total_seconds())
    src = source or "unknown"

    if age <= online_threshold_seconds():
        return HeartbeatEvaluation(
            status=ClusterStatus.ONLINE,
            reason=f"fresh:{src}",
            age_seconds=age,
            source=source,
        )
    if age <= degraded_threshold_seconds():
        return HeartbeatEvaluation(
            status=ClusterStatus.DEGRADED,
            reason=f"degraded:{src}",
            age_seconds=age,
            source=source,
        )
    if age <= stale_threshold_seconds():
        return HeartbeatEvaluation(
            status=ClusterStatus.STALE,
            reason=f"stale:{src}",
            age_seconds=age,
            source=source,
        )
    return HeartbeatEvaluation(
        status=ClusterStatus.OFFLINE,
        reason=f"offline:{src}",
        age_seconds=age,
        source=source,
    )


def heartbeat_payload(
    last_heartbeat: Optional[datetime],
    *,
    status: Optional[str] = None,
    source: Optional[str] = None,
    reason: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """API/dashboard payload with status, source, reason, and age."""
    status_value = getattr(status, "value", status)
    evaluation = evaluate_heartbeat(
        last_heartbeat,
        source=source,
        now=now,
        maintenance=(status_value == ClusterStatus.MAINTENANCE.value),
    )
    observed = _aware(last_heartbeat)
    effective_status = (
        ClusterStatus.MAINTENANCE.value
        if status_value == ClusterStatus.MAINTENANCE.value
        else evaluation.status.value
    )
    return {
        "status": effective_status,
        "last_heartbeat": observed.isoformat() if observed else None,
        "heartbeat_source": evaluation.source or source,
        "heartbeat_reason": reason or evaluation.reason,
        "age_seconds": evaluation.age_seconds,
    }

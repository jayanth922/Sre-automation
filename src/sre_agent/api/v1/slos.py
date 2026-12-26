"""SLO Management API."""
import asyncio
import uuid
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend import schemas, crud, models, database
from sre_agent.api.v1.auth_deps import get_current_user_and_org, require_admin
from sre_agent.api.v1.ownership import get_owned_cluster, get_owned_slo
from sre_agent.tenant_http import tenant_client

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/clusters/{cluster_id}/slos",
    tags=["slos"],
    dependencies=[Depends(get_current_user_and_org)],
)


async def _query_current_value(prometheus_url: str, promql: str) -> Optional[float]:
    """Evaluate an SLO's sli_metric as a raw PromQL instant query. Expected to
    resolve to a single value already expressed as a percentage (0-100),
    e.g. a success-rate ratio pre-multiplied by 100. Returns None (never
    raises) on any network/parse failure or an empty result, so a bad query
    or unreachable Prometheus degrades to the last persisted value instead
    of breaking the status endpoint."""
    try:
        async with tenant_client(6.0) as client:
            resp = await client.get(f"{prometheus_url}/api/v1/query", params={"query": promql})
            data = resp.json()
            if data.get("status") == "success" and data["data"]["result"]:
                return float(data["data"]["result"][0]["value"][1])
    except Exception:
        logger.warning("slo_prometheus_query_failed", extra={"promql": promql})
    return None

async def _burn_rate(
    prometheus_url: str, sli_metric: str, target_fraction: float, window: str
) -> Optional[float]:
    """How many times faster than "exactly on budget" the SLO is burning.

    1.0 means the error budget runs out precisely at the end of the
    compliance window; 14.4 is the page-now figure in the standard
    multiwindow scheme, because it empties a 30-day budget in two days. This
    is the number that makes `budget_consumed_percent` actionable -- 40%
    consumed is fine at a burn rate of 1 and an emergency at 14.

    The window comes from a subquery, `avg_over_time((<sli_metric>)[1h:])`,
    rather than from rewriting a range inside the query: `sli_metric` is
    user-authored PromQL for the *current* success rate and may not contain a
    range at all. Returns None on the same terms as `_query_current_value` --
    an unreachable Prometheus, a query Prometheus rejects, or an empty result
    leaves the burn rate unavailable rather than wrong.
    """
    budget = 1.0 - target_fraction
    if budget <= 0:
        # A 100% target has no budget to burn. Both 0 and infinity would be
        # claims the data cannot support.
        return None
    average = await _query_current_value(
        prometheus_url, f"avg_over_time(({sli_metric})[{window}:])"
    )
    if average is None:
        return None
    # sli_metric is a percentage by the contract above, and a success rate
    # above 100 (or below 0) is a broken query, not a negative burn.
    error_rate = min(1.0, max(0.0, 1.0 - average / 100.0))
    return error_rate / budget


# The compliance window is sampled every 5 minutes: 8640 evaluations for a
# 30-day SLO, well inside Prometheus's per-query sample limit for an SLI built
# on rate(), and fine enough that a short outage still moves the average.
_WINDOW_STEP_SECONDS = 300


async def _window_budget(
    prometheus_url: str, sli_metric: str, target_fraction: float, window_days: int
) -> tuple[Optional[float], Optional[float]]:
    """Error budget consumed across the SLO's own window, and how much of the
    window Prometheus actually holds.

    Returns ``(consumed_percent, coverage_percent)``. Consumption is the
    window's average error rate as a share of the budget: ``(1 - avg/100) /
    (1 - target)``. The average is time-weighted, from the subquery
    ``avg_over_time((<sli_metric>)[<days>d:5m])``, because ``sli_metric`` is a
    current success percentage rather than an event counter; a quiet hour
    counts as much as a busy one.

    Coverage is the share of the window's 5-minute steps that returned a
    value. Prometheus retention shorter than the window, or a metric younger
    than it, shows up here, so "budget across 30 days" is never claimed from
    two days of data without saying so.

    Both are None when Prometheus is unreachable, rejects the query, or holds
    no samples at all: no data is not a healthy budget. A 100% target has no
    budget, so its consumption is None and costs no query.
    """
    budget = 1.0 - target_fraction
    if budget <= 0 or window_days <= 0:
        return None, None
    span = f"[{window_days}d:{_WINDOW_STEP_SECONDS // 60}m]"
    average, steps = await asyncio.gather(
        _query_current_value(prometheus_url, f"avg_over_time(({sli_metric}){span})"),
        _query_current_value(prometheus_url, f"count_over_time(({sli_metric}){span})"),
    )
    if average is None:
        return None, None
    error_rate = min(1.0, max(0.0, 1.0 - average / 100.0))
    consumed = error_rate / budget * 100.0
    coverage: Optional[float] = None
    if steps is not None:
        expected = window_days * 86400 / _WINDOW_STEP_SECONDS
        coverage = min(100.0, max(0.0, steps / expected * 100.0))
    return consumed, coverage


async def _audit_slo(db: AsyncSession, cluster_id: uuid.UUID, user: models.User, action: str, name: str) -> None:
    await crud.create_audit_event(
        db=db,
        cluster_id=cluster_id,
        action_type=action,
        resource_target="slo",
        outcome="SUCCESS",
        actor_type="USER",
        actor_id=user.email,
        details=name,
    )


@router.post("", response_model=schemas.SLOResponse, status_code=201, dependencies=[Depends(require_admin)])
async def create_slo(
    cluster_id: uuid.UUID,
    slo: schemas.SLOCreate,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Define a new SLO for a cluster."""
    created = await crud.create_slo(db, cluster_id, slo)
    await _audit_slo(db, cluster_id, user, "SLO_CREATED", created.name)
    return created

@router.patch("/{slo_id}", response_model=schemas.SLOResponse, dependencies=[Depends(require_admin)])
async def update_slo_endpoint(
    cluster_id: uuid.UUID,
    slo_id: uuid.UUID,
    update: schemas.SLOUpdate,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_slo: models.SLO = Depends(get_owned_slo),
):
    """Edit an existing SLO's definition (name, SLI query, target, or window)."""
    slo = await crud.update_slo(db, slo_id, update)
    if not slo:
        raise HTTPException(status_code=404, detail="SLO not found")
    await _audit_slo(db, cluster_id, user, "SLO_CHANGED", slo.name)
    return slo

@router.get("", response_model=List[schemas.SLOResponse])
async def list_slos(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """List all SLOs for a cluster."""
    return await crud.get_slos_for_cluster(db, cluster_id)

@router.get("/{slo_id}/status", response_model=schemas.SLOStatusResponse)
async def get_slo_status(
    cluster_id: uuid.UUID,
    slo_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_slo: models.SLO = Depends(get_owned_slo),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Get SLO status with error budget and burn rate.

    Re-evaluates sli_metric against the cluster's own Prometheus on every
    call, and measures the budget across the SLO's whole window rather than
    from the current value: a five-minute spike is a small share of a 30-day
    budget, not all of it. When Prometheus is unreachable, holds no data for
    the SLI, or no prometheus_url is saved, the budget fields are null; the
    old answer (an assumed 100% success rate) read as a healthy budget.
    """
    target = owned_slo.target / 100.0  # 99.9 -> 0.999
    live_value: Optional[float] = None
    consumed: Optional[float] = None
    coverage: Optional[float] = None
    # Two burn-rate windows, not one: a single window cannot separate "a short
    # spike that is already over" from "still burning", which is the
    # distinction the on-call is actually making. Every query is best-effort
    # and concurrent, so a slow Prometheus costs one round trip, and a failing
    # one leaves its field null rather than guessed.
    burn_rate_1h: Optional[float] = None
    burn_rate_6h: Optional[float] = None
    if owned_cluster.prometheus_url:
        url = owned_cluster.prometheus_url
        sli = owned_slo.sli_metric
        live_value, (consumed, coverage), burn_rate_1h, burn_rate_6h = await asyncio.gather(
            _query_current_value(url, sli),
            _window_budget(url, sli, target, owned_slo.window_days),
            _burn_rate(url, sli, target, "1h"),
            _burn_rate(url, sli, target, "6h"),
        )

    if live_value is not None and consumed is not None:
        remaining = max(0.0, 100.0 - min(consumed, 100.0))
        await crud.update_slo_metrics(db, slo_id, live_value, remaining)

    return schemas.SLOStatusResponse(
        slo=schemas.SLOResponse.model_validate(owned_slo),
        current_value=live_value,
        budget_consumed_percent=None if consumed is None else min(consumed, 100.0),
        window_coverage_percent=coverage,
        burn_rate_1h=burn_rate_1h,
        burn_rate_6h=burn_rate_6h,
        is_breaching=None if consumed is None else consumed > 100.0,
    )

@router.delete("/{slo_id}", status_code=204, dependencies=[Depends(require_admin)])
async def delete_slo_endpoint(
    cluster_id: uuid.UUID,
    slo_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_slo: models.SLO = Depends(get_owned_slo),
):
    """Delete an SLO."""
    name = owned_slo.name
    success = await crud.delete_slo(db, slo_id)
    if not success:
        raise HTTPException(status_code=404, detail="SLO not found")
    await _audit_slo(db, cluster_id, user, "SLO_DELETED", name)
    return

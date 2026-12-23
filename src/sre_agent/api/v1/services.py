"""Per-service health (RED) and cluster golden signals — from Prometheus.

Queries are built from each cluster's resolved observability profile
(sre_agent.metrics_profile), so this works against any workload's metric schema,
not one demo's. Services with no samples simply don't appear; missing metrics
return nulls rather than synthetic data.
"""
import asyncio
import logging
import math
import re
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend import crud, database, models
from sre_agent import metrics_profile as mp
from sre_agent.api.v1.auth_deps import get_current_user_and_org
from sre_agent.multitenant.slack_oauth import resolve_slack_bot_token
from sre_agent.tenant_http import tenant_client

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/clusters",
    tags=["services"],
    dependencies=[Depends(get_current_user_and_org)],
)


def _github_verdict(status_code: int, *, saved_token: bool) -> tuple[bool, str]:
    """(healthy, detail) for a repository probe, naming the credential it used.

    "Repo accessible." was the answer for a public repository with no token
    saved at all, while the agent's GitHub tools were failing on every call.
    """
    if status_code == 200:
        if saved_token:
            return True, "Repo accessible."
        return True, (
            "Public repo, read without a token, so GitHub allows about 60 requests an hour. "
            "Save a token to lift that."
        )
    if status_code in (401, 403):
        if saved_token:
            return False, "Token missing or invalid."
        return False, "GitHub refused a read without a token. Save a token for this cluster."
    if status_code == 404:
        if saved_token:
            return False, "Repo not found — check the name or the token's scope."
        return False, "Repo not found — check the name, or save a token if the repo is private."
    return False, f"Responded {status_code}."


def _github_push_verdict(status_code: int) -> tuple[bool, str]:
    """(healthy, detail) for whether the saved token may push to the repository."""
    if status_code == 200:
        return True, "The saved token may push branches. Opening the pull request also needs its pull request permission."
    if status_code == 401:
        return False, "GitHub does not accept the saved token."
    if status_code == 403:
        return False, "The saved token can only read. Give it write access to code and pull requests."
    if status_code == 404:
        return False, "Repo not found — check the name or the token's scope."
    return False, f"Responded {status_code}."


_URL_USERINFO = re.compile(r"(://)[^/@\s]+@")


def _failure_reason(exc: BaseException) -> str:
    """Why a probe failed, in words an operator can act on.

    The class name alone ("ConnectError") hid the cause: a refused connection,
    a DNS failure and a TLS error all read the same. An exception group (the
    MCP client raises one) is reported by its first leaf. Credentials in a
    URL's userinfo are masked, since every member of the org sees this text.
    """
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    message = _URL_USERINFO.sub(r"\1***@", str(exc).strip())
    if len(message) > 200:
        message = message[:199] + "…"
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


def _executor_verdict(payload: Optional[Dict[str, Any]], namespace: str) -> tuple[Optional[bool], str]:
    """(healthy, detail) for the executor's write-path report on one namespace.

    The executor is the only process that writes to Kubernetes, with the token
    saved for the cluster, so this grades what that token may change.
    """
    if payload is None:
        return False, "The executor's answer could not be read."
    if payload.get("status") != "healthy":
        return False, f"The executor cannot reach the Kubernetes API: {payload.get('detail') or 'no reason given'}."
    allowed = [str(n) for n in payload.get("allowed_namespaces") or []]
    if namespace not in allowed:
        return False, f"The executor did not accept {namespace} as this cluster's namespace, so every write there is refused."
    permissions = payload.get("permissions")
    if not isinstance(permissions, dict) or not permissions:
        return None, (
            "Connected. This executor build does not report its permissions, so whether "
            f"writes to {namespace} would be allowed is unknown."
        )
    denied = [name for name, ok in permissions.items() if ok is not True]
    if denied:
        return False, (
            f"Connected, but the saved Kubernetes token may not {', '.join(denied)} "
            f"in {namespace}, so writes there will fail."
        )
    return True, f"Connected. The saved Kubernetes token may {', '.join(permissions)} in {namespace}."


def _llm_verdict(
    status_code: int,
    *,
    model: Optional[str],
    replaced: Optional[str],
    routed: bool,
) -> tuple[bool, str]:
    """(healthy, detail) for a models probe made with the cluster's key."""
    if status_code == 200:
        if model:
            detail = f"Key accepted, and {model} is available to it."
            if replaced:
                detail += f" {replaced} is retired, so {model} is called in its place."
        elif routed:
            detail = "Key accepted. The router picks a model for each task."
        else:
            detail = "Key accepted. No model is pinned for this cluster."
        return True, detail
    if status_code == 401:
        return False, "Key rejected (401). Save a valid key on the AI & metrics tab."
    if status_code == 403:
        return False, "The key may not use the API (403)."
    if status_code == 404 and model:
        return False, f"Key accepted, but {model} is not available to it. Pick another on the AI & metrics tab."
    return False, f"Anthropic responded {status_code}."


_EXECUTOR_PROBE_SECONDS = 8.0


async def _check_kubernetes_writes(cluster: Any) -> Dict[str, Any]:
    """The write path: the executor MCP server and what the saved token may do."""
    from sre_agent.execution_context import (
        ExecutionContext,
        cluster_credentials,
        operator_mcp_endpoints,
    )
    from sre_agent.executor import _structured_payload, build_executor_tool_caller
    from sre_agent.namespace_scope import namespace_required

    name = "Kubernetes (writes)"
    namespace = (getattr(cluster, "namespace", None) or "").strip()
    if not namespace:
        if namespace_required():
            return _conn_row(name, False, False, "No namespace set, so the agent refuses to work on this cluster. Set one on the Infrastructure tab.")
        return _conn_row(name, False, None, "No namespace set. Set one on the Infrastructure tab to check the write path into it.")
    credentials = cluster_credentials(cluster)
    if not (credentials.get("k8s_api_server") and credentials.get("k8s_token")):
        return _conn_row(name, False, False, "No Kubernetes API server and token saved, so the agent can neither read nor change this cluster. Save them on the Infrastructure tab.")
    endpoint = operator_mcp_endpoints().get("executor")
    if not endpoint:
        return _conn_row(name, False, False, "This server has no executor configured (MCP_EXECUTOR_URI), so no write can run.")

    # Built here rather than by from_cluster, which also authorizes the LLM: a
    # missing model setting must not read as a broken Kubernetes connection.
    context = ExecutionContext(
        organization_id=str(cluster.org_id),
        cluster_id=str(cluster.id),
        mcp_endpoints={"executor": endpoint},
        credentials=credentials,
        namespace=namespace,
    )

    async def probe() -> Any:
        caller = await build_executor_tool_caller(context)
        return await caller("executor_health", {"namespace": namespace})

    try:
        response = await asyncio.wait_for(probe(), timeout=_EXECUTOR_PROBE_SECONDS)
    except asyncio.TimeoutError:
        return _conn_row(name, True, False, f"The executor did not answer within {_EXECUTOR_PROBE_SECONDS:g}s.")
    except Exception as exc:
        return _conn_row(name, True, False, f"Executor unreachable: {_failure_reason(exc)}.")
    ok, detail = _executor_verdict(_structured_payload(response), namespace)
    return _conn_row(name, True, ok, detail)


async def _check_llm(cluster: Any, client: httpx.AsyncClient) -> Dict[str, Any]:
    """The agent's model credential, resolved the way the runtime resolves it."""
    from urllib.parse import quote

    from sre_agent import model_catalog
    from sre_agent.anthropic_models import ANTHROPIC_API_BASE, ANTHROPIC_VERSION
    from sre_agent.cluster_context import (
        UnauthorizedLLMConfigError,
        model_endpoint,
        resolve_authorized_llm,
    )
    from sre_agent.provider_config import (
        ProviderConfigError,
        validate_provider_credentials,
    )

    name = "LLM (agent model)"
    try:
        llm = resolve_authorized_llm(cluster)
    except UnauthorizedLLMConfigError as exc:
        if not (getattr(cluster, "llm_provider", None) or "").strip():
            return _conn_row(name, False, False, "No provider set, so no investigation can start. Choose one on the AI & metrics tab.")
        return _conn_row(name, True, False, str(exc))

    key = llm.get("api_key")
    try:
        validate_provider_credentials(llm["provider"], api_key=key)
    except ProviderConfigError:
        return _conn_row(name, False, False, "No API key saved, so no investigation can start. Save one on the AI & metrics tab.")

    model, replaced = llm.get("model"), None
    if model:
        resolution = model_catalog.resolve(model)
        model = resolution.model_id.rsplit("/", 1)[-1]
        replaced = resolution.replaced.rsplit("/", 1)[-1] if resolution.replaced else None
    base = model_endpoint(llm.get("base_url"), key) or ANTHROPIC_API_BASE
    url = f"{base}/v1/models/{quote(model, safe='')}" if model else f"{base}/v1/models"
    try:
        r = await client.get(
            url,
            params=None if model else {"limit": 1},
            headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION},
        )
    except Exception as exc:
        return _conn_row(name, True, False, f"Unreachable: {_failure_reason(exc)}.")
    ok, detail = _llm_verdict(
        r.status_code,
        model=model,
        replaced=replaced,
        routed=bool(getattr(cluster, "llm_router_enabled", False)),
    )
    return _conn_row(name, True, ok, detail)


def _conn_row(name: str, configured: bool, ok: Optional[bool], detail: str) -> Dict[str, Any]:
    return {"name": name, "configured": configured, "ok": ok, "detail": detail}


async def _query_scalar(client: httpx.AsyncClient, base: str, promql: str) -> Optional[float]:
    try:
        resp = await client.get(f"{base}/api/v1/query", params={"query": promql})
        data = resp.json()
        if data.get("status") == "success" and data["data"]["result"]:
            return float(data["data"]["result"][0]["value"][1])
    except Exception:
        pass
    return None


async def _query_by_label(client: httpx.AsyncClient, base: str, promql: str, label: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    try:
        resp = await client.get(f"{base}/api/v1/query", params={"query": promql})
        data = resp.json()
        if data.get("status") == "success":
            for row in data["data"]["result"]:
                key = row.get("metric", {}).get(label)
                if not key:
                    continue
                try:
                    out[key] = float(row["value"][1])
                except (KeyError, ValueError, TypeError):
                    continue
    except Exception:
        pass
    return out


def _prom_base(cluster: models.Cluster) -> str:
    # No platform-wide fallback: each cluster states its own Prometheus URL,
    # or this feature is honestly "not configured" for it.
    return (cluster.prometheus_url or "").rstrip("/")


async def _load_cluster(cluster_id: uuid.UUID, user: models.User, db: AsyncSession) -> models.Cluster:
    cluster = await crud.get_cluster_by_id(db, cluster_id)
    if not cluster or cluster.org_id != user.org_id:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return cluster


def _status(error_pct: Optional[float], p95_ms: Optional[float]) -> str:
    e = error_pct or 0.0
    p = p95_ms or 0.0
    if e >= 5 or p >= 1000:
        return "crit"
    if e >= 1 or p >= 500:
        return "warn"
    return "ok"


async def fetch_service_health(cluster: models.Cluster) -> List[Dict[str, Any]]:
    """Per-service golden signals (RED) for a cluster, from its Prometheus + profile.
    Returns [] when no Prometheus endpoint is configured. Shared by the API
    endpoint and the continuous platform monitor."""
    base = _prom_base(cluster)
    if not base:
        return []

    try:
        cfg = mp.resolve(cluster.metrics_config, cluster.namespace)
    except mp.MetricsProfileNotConfigured:
        return []
    label = cfg["service_label"]

    async with tenant_client(6.0) as client:
        rps = await _query_by_label(client, base, mp.q_service_rps(cfg), label)
        total = await _query_by_label(client, base, mp.q_service_total(cfg), label)
        five = await _query_by_label(client, base, mp.q_service_errors(cfg), label)
        p95 = await _query_by_label(client, base, mp.q_service_latency(cfg, 0.95), label)
        p99 = await _query_by_label(client, base, mp.q_service_latency(cfg, 0.99), label)

    names = sorted(set(rps) | set(total) | set(p95) | set(p99))
    services: List[Dict[str, Any]] = []
    for name in names:
        tot = total.get(name, 0.0)
        err_pct = round((five.get(name, 0.0) / tot * 100.0), 2) if tot > 0 else 0.0
        p95_ms = round(p95[name]) if name in p95 and p95[name] == p95[name] else None
        p99_ms = round(p99[name]) if name in p99 and p99[name] == p99[name] else None
        services.append(
            {
                "name": name,
                "workload": name,
                "status": _status(err_pct, p95_ms),
                "rps": round(rps.get(name, 0.0), 1),
                "error_pct": err_pct,
                "p95_ms": p95_ms,
                "p99_ms": p99_ms,
            }
        )
    return services


@router.get("/{cluster_id}/services")
async def get_cluster_services(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> List[Dict[str, Any]]:
    """Per-service golden signals grouped by the cluster's configured service label."""
    cluster = await _load_cluster(cluster_id, user, db)
    if not _prom_base(cluster):
        raise HTTPException(status_code=503, detail="No Prometheus endpoint configured for this cluster.")
    try:
        mp.resolve(cluster.metrics_config, cluster.namespace)
    except mp.MetricsProfileNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Observability profile is not fully configured: missing {', '.join(exc.missing)}. Set these in Settings -> AI & metrics.",
        )
    return await fetch_service_health(cluster)


# One day, because demo sessions are too short for Prometheus to hold 30. The
# agent's severity uses burn rate, which does not depend on this window.
_BUDGET_DAYS = 1
_BUDGET_STEP_MINUTES = 5


async def _query_strict(client: httpx.AsyncClient, base: str, promql: str, label: str) -> Dict[str, float]:
    """An instant query by label that raises on failure. A failed read of the
    error count must never pass for "no errors", which would be a full budget."""
    resp = await client.get(f"{base}/api/v1/query", params={"query": promql})
    try:
        data = resp.json()
    except ValueError:
        raise ValueError(f"Prometheus responded {resp.status_code}") from None
    if data.get("status") != "success":
        raise ValueError(f"Prometheus rejected the query: {data.get('error') or 'no reason given'}")
    found = {
        row["metric"][label]: float(row["value"][1])
        for row in data["data"]["result"]
        if row.get("metric", {}).get(label)
    }
    return {name: value for name, value in found.items() if math.isfinite(value)}


@router.get("/{cluster_id}/budgets")
async def get_service_budgets(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """Each service's error budget against the cluster's availability target,
    the same target the agent measures burn rate against when it sets severity.

    ``target_percent`` is null when the cluster set none. ``measured_hours`` is
    how much of the window Prometheus holds for that service."""
    cluster = await _load_cluster(cluster_id, user, db)
    base = _prom_base(cluster)
    if not base:
        raise HTTPException(status_code=503, detail="No Prometheus endpoint configured for this cluster.")
    try:
        cfg = mp.resolve(cluster.metrics_config, cluster.namespace)
    except mp.MetricsProfileNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Observability profile is not fully configured: missing {', '.join(exc.missing)}. Set these in Settings -> AI & metrics.",
        )
    target = mp.slo_target(cfg)
    if target is None or not 0 < target < 1:
        return {"target_percent": None, "window_days": _BUDGET_DAYS, "services": []}

    window = f"{_BUDGET_DAYS}d"
    queries = (
        mp.q_service_requests(cfg, window),
        mp.q_service_requests(cfg, window, errors_only=True),
        mp.q_service_requests(cfg, "1h"),
        mp.q_service_requests(cfg, "1h", errors_only=True),
        f"count_over_time(({mp.q_service_total(cfg)})[{window}:{_BUDGET_STEP_MINUTES}m])",
    )
    try:
        async with tenant_client(10.0) as client:
            total, failed, hour_total, hour_failed, steps = await asyncio.gather(
                *(_query_strict(client, base, q, cfg["service_label"]) for q in queries)
            )
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Error budgets could not be read. {_failure_reason(exc)}")

    allowed = 1.0 - target

    def ratio(bad: Dict[str, float], every: Dict[str, float], name: str) -> Optional[float]:
        # No requests is no reading; requests with no error series is a real 0.
        return min(1.0, bad.get(name, 0.0) / every[name]) if every.get(name, 0.0) > 0 else None

    rows: List[Dict[str, Any]] = []
    for name in sorted(total):
        window_ratio, hour = ratio(failed, total, name), ratio(hour_failed, hour_total, name)
        rows.append(
            {
                "name": name,
                "failed_percent": None if window_ratio is None else round(window_ratio * 100, 3),
                "consumed_percent": None if window_ratio is None else round(window_ratio / allowed * 100, 1),
                "burn_rate_1h": None if hour is None else round(hour / allowed, 2),
                "measured_hours": round(steps.get(name, 0.0) * _BUDGET_STEP_MINUTES / 60, 1),
            }
        )
    return {"target_percent": round(target * 100, 4), "window_days": _BUDGET_DAYS, "services": rows}


# Hours on offer, and the seconds between points. Every query averages five
# minutes, so a wider step than that would skip over readings.
_TREND_STEPS = {1: 60, 6: 120, 24: 300, 72: 300}


def _trend_window(hours: int) -> range:
    step = _TREND_STEPS.get(hours)
    if step is None:
        raise HTTPException(status_code=400, detail=f"hours must be one of {', '.join(map(str, _TREND_STEPS))}.")
    end = int(time.time()) // step * step
    return range(end - hours * 3600, end + 1, step)


def _trend_series(points: Dict[int, float], stamps: range, dp: int) -> List[Optional[float]]:
    return [round(points[ts], dp) if ts in points else None for ts in stamps]


def _profile(cluster: models.Cluster) -> Dict[str, str]:
    try:
        return mp.resolve(cluster.metrics_config, cluster.namespace)
    except mp.MetricsProfileNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Observability profile is not fully configured: missing {', '.join(exc.missing)}. Set these in Settings -> AI & metrics.",
        )


async def _query_range(
    client: httpx.AsyncClient, base: str, promql: str, stamps: range, label: str = "", name: str = ""
) -> Dict[int, float]:
    """Points from a range query, by timestamp: one service's, or without a
    label the only series there is. Raises on failure."""
    resp = await client.get(
        f"{base}/api/v1/query_range",
        params={"query": promql, "start": stamps[0], "end": stamps[-1], "step": stamps.step},
    )
    try:
        data = resp.json()
    except ValueError:
        raise ValueError(f"Prometheus responded {resp.status_code}") from None
    if data.get("status") != "success":
        raise ValueError(f"Prometheus rejected the query: {data.get('error') or 'no reason given'}")
    for row in data["data"]["result"]:
        if not label or row.get("metric", {}).get(label) == name:
            points = {int(float(ts)): float(value) for ts, value in row["values"]}
            return {ts: value for ts, value in points.items() if math.isfinite(value)}
    return {}


@router.get("/{cluster_id}/services/{service}/trends")
async def get_service_trends(
    cluster_id: uuid.UUID,
    service: str,
    hours: int = 1,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """One service's golden signals over the last hours, and how many requests
    it served and failed in them.

    A step with no reading is null, never zero: "no traffic" and "no errors"
    are different facts.
    """
    cluster = await _load_cluster(cluster_id, user, db)
    base = _prom_base(cluster)
    if not base:
        raise HTTPException(status_code=503, detail="No Prometheus endpoint configured for this cluster.")
    cfg = _profile(cluster)
    stamps, label, window = _trend_window(hours), cfg["service_label"], f"{hours}h"
    queries = (
        mp.q_service_rps(cfg),
        mp.q_service_total(cfg),
        mp.q_service_errors(cfg),
        mp.q_service_latency(cfg, 0.95),
    )
    counts = (mp.q_service_requests(cfg, window), mp.q_service_requests(cfg, window, errors_only=True))
    try:
        async with tenant_client(10.0) as client:
            rps, total, errors, p95, requests, failed = await asyncio.gather(
                *(_query_range(client, base, q, stamps, label, service) for q in queries),
                *(_query_strict(client, base, q, label) for q in counts),
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Couldn't read the service's history: {_failure_reason(exc)}.")

    # No error series beside real traffic is a true zero: the counter for that
    # status code simply does not exist yet.
    error_pct = {ts: errors.get(ts, 0.0) / t * 100.0 for ts, t in total.items() if t > 0}
    served = requests.get(service)
    return {
        "start": stamps[0],
        "end": stamps[-1],
        "step_seconds": stamps.step,
        "rps": _trend_series(rps, stamps, 2),
        "error_pct": _trend_series(error_pct, stamps, 2),
        "p95_ms": _trend_series(p95, stamps, 0),
        "requests": None if served is None else round(served),
        "failed": None if served is None else round(failed.get(service, 0.0)),
    }


@router.get("/{cluster_id}/metrics/trends")
async def get_cluster_trends(
    cluster_id: uuid.UUID,
    hours: int = 1,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """The cluster-wide signals of `/metrics` over the last hours. One signal
    that cannot be read is empty; it does not take the others with it. CPU is
    left out when this cluster saved no query for it."""
    cluster = await _load_cluster(cluster_id, user, db)
    base = _prom_base(cluster)
    if not base:
        raise HTTPException(status_code=503, detail="No Prometheus endpoint configured for this cluster.")
    cfg = _profile(cluster)
    stamps = _trend_window(hours)
    queries = {"errors": mp.q_error_rate(cfg), "latency": mp.q_latency_p95(cfg)}
    if cpu_query := mp.q_cpu(cfg):
        queries["cpu"] = cpu_query
    async with tenant_client(10.0) as client:
        found = await asyncio.gather(
            *(_query_range(client, base, q, stamps) for q in queries.values()), return_exceptions=True
        )
    if all(isinstance(f, BaseException) for f in found):
        raise HTTPException(status_code=502, detail=f"Couldn't read the cluster's history: {_failure_reason(found[0])}.")
    digits = {"errors": 2, "latency": 0, "cpu": 2}
    return {
        "start": stamps[0],
        "end": stamps[-1],
        "step_seconds": stamps.step,
        **{
            name: _trend_series({} if isinstance(f, BaseException) else f, stamps, digits[name])
            for name, f in zip(queries, found)
        },
    }


@router.get("/{cluster_id}/alert-rules")
async def get_alert_rules(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> List[Dict[str, Any]]:
    """The alerting rules this cluster's Prometheus evaluates: what can open an
    incident, and so which services nothing watches.

    ``service`` is the rule's own label, the one an incident is titled with. It
    is null when the rule sets none or fills it in from whatever fires, which
    makes it a rule that may cover any service."""
    cluster = await _load_cluster(cluster_id, user, db)
    base = _prom_base(cluster)
    if not base:
        raise HTTPException(status_code=503, detail="No Prometheus endpoint configured for this cluster.")
    try:
        async with tenant_client(6.0) as client:
            resp = await client.get(f"{base}/api/v1/rules", params={"type": "alert"})
        data = resp.json() if resp.status_code == 200 else {}
        if data.get("status") != "success":
            raise ValueError(f"Prometheus responded {resp.status_code}")
        rules = [rule for group in data["data"]["groups"] for rule in group.get("rules") or []]
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Couldn't read the alert rules: {_failure_reason(exc)}.")

    rows = []
    for rule in rules:
        if rule.get("type", "alerting") != "alerting":
            continue
        labels = rule.get("labels") or {}
        service = mp.alert_service(
            labels, mp.service_label(cluster.metrics_config)
        ) or ""
        rows.append(
            {
                "name": rule.get("name"),
                "service": service if service and "{{" not in service else None,
                "severity": labels.get("severity"),
                "state": rule.get("state"),
                "for_seconds": rule.get("duration") or 0,
                "query": rule.get("query"),
            }
        )
    return rows


@router.get("/{cluster_id}/connections")
async def get_cluster_connections(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """Preflight for a cluster's integrations — actively checks whether Prometheus,
    Loki, GitHub, Notion, and Slack are reachable/authorized, whether Alertmanager
    has delivered anything, whether the executor may write to the cluster's
    namespace, and whether the agent's model key works. Lets a new user see at a
    glance if their setup is wired, instead of discovering it's broken only when
    an incident fails to open. It writes nothing and spends no model tokens."""
    from datetime import datetime, timezone

    cluster = await _load_cluster(cluster_id, user, db)
    prom = _prom_base(cluster)
    # No platform-wide fallback: each cluster states its own Loki URL.
    loki = (cluster.loki_url or "").rstrip("/")
    repo = cluster.github_repo
    gh_token = cluster.github_token
    notion_db = cluster.notion_database_id
    notion_key = cluster.notion_api_key
    org = await crud.get_org_by_id(db, user.org_id)
    slack_token = resolve_slack_bot_token(org) if org else None

    _row = _conn_row

    async def check_prometheus(client):
        if not prom:
            return _row("Prometheus", False, None, "Not set — add the URL in Settings (metrics won't be available).")
        try:
            r = await client.get(f"{prom}/api/v1/query", params={"query": "vector(1)"})
            if r.status_code == 200 and r.json().get("status") == "success":
                return _row("Prometheus", True, True, "Reachable and answering queries.")
            return _row("Prometheus", True, False, f"Responded {r.status_code}.")
        except Exception as e:
            return _row("Prometheus", True, False, f"Unreachable: {_failure_reason(e)}.")

    async def check_loki(client):
        if not loki:
            return _row("Loki (logs)", False, None, "Not set — the agent will investigate without logs.")
        try:
            r = await client.get(f"{loki}/ready")
            if r.status_code == 200:
                return _row("Loki (logs)", True, True, "Ready.")
            return _row("Loki (logs)", True, False, f"Responded {r.status_code}.")
        except Exception as e:
            return _row("Loki (logs)", True, False, f"Unreachable: {_failure_reason(e)}.")

    async def check_github(client):
        if not repo:
            return _row("GitHub", False, None, "No repo set — code context and revert PRs are off.")
        headers = {"Authorization": f"Bearer {gh_token}"} if gh_token else {}
        try:
            r = await client.get(f"https://api.github.com/repos/{repo}", headers=headers)
            healthy, detail = _github_verdict(
                r.status_code,
                saved_token=bool(gh_token),
            )
            return _row("GitHub", True, healthy, detail)
        except Exception as e:
            return _row("GitHub", True, False, f"Unreachable: {_failure_reason(e)}.")

    async def check_github_push(client):
        name = "GitHub (pull requests)"
        if not repo:
            return _row(name, False, None, "No repo set — the agent cannot propose code changes.")
        if not gh_token:
            return _row(name, False, None, "No token saved — the agent cannot open pull requests.")
        try:
            # What `git push` asks first. It answers whether a push would be
            # allowed and changes nothing.
            r = await client.get(
                f"https://github.com/{repo}.git/info/refs",
                params={"service": "git-receive-pack"},
                auth=("x-access-token", gh_token),
            )
            return _row(name, True, *_github_push_verdict(r.status_code))
        except Exception as e:
            return _row(name, True, False, f"Unreachable: {_failure_reason(e)}.")

    async def check_notion(client):
        if not (notion_db and notion_key):
            return _row("Notion runbooks", False, None, "Not set — no runbooks, so every remediation escalates.")
        try:
            r = await client.get(
                f"https://api.notion.com/v1/databases/{notion_db}",
                headers={"Authorization": f"Bearer {notion_key}", "Notion-Version": "2022-06-28"},
            )
            if r.status_code == 200:
                return _row("Notion runbooks", True, True, "Database accessible.")
            if r.status_code in (401, 403):
                return _row("Notion runbooks", True, False, "Token invalid, or the database isn't shared with the integration.")
            if r.status_code == 404:
                return _row("Notion runbooks", True, False, "Database not found — check the ID.")
            return _row("Notion runbooks", True, False, f"Responded {r.status_code}.")
        except Exception as e:
            return _row("Notion runbooks", True, False, f"Unreachable: {_failure_reason(e)}.")

    async def check_slack(client):
        if not slack_token:
            return _row("Slack", False, None, "Not connected — incident updates won't post to Slack.")
        try:
            r = await client.post(
                "https://slack.com/api/auth.test",
                headers={"Authorization": f"Bearer {slack_token}"},
            )
            payload = r.json()
            if payload.get("ok"):
                team = payload.get("team") or "workspace"
                return _row("Slack", True, True, f"Connected to {team}.")
            return _row("Slack", True, False, f"Auth failed: {payload.get('error', 'unknown_error')}.")
        except Exception as e:
            return _row("Slack", True, False, f"Unreachable: {_failure_reason(e)}.")

    def check_alerts():
        seen = cluster.last_alert_at
        if not seen:
            return _row("Alerts (Alertmanager)", True, None,
                        "No alerts received yet — point Alertmanager at the webhook with this cluster's token.")
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        secs = max(0, int((datetime.now(timezone.utc) - seen).total_seconds()))
        human = f"{secs}s" if secs < 60 else f"{secs // 60}m" if secs < 3600 else f"{secs // 3600}h"
        return _row("Alerts (Alertmanager)", True, True,
                    f"Last alert arrived {human} ago. Alertmanager only calls when an alert fires or resolves.")

    # Two clients: the cluster's own URLs get the guarded one. Following a
    # redirect from one of those would carry the model key to another host.
    async with (
        httpx.AsyncClient(timeout=4.0, follow_redirects=True) as client,
        tenant_client(4.0) as own,
    ):
        prom_r, loki_r, k8s_r, llm_r, gh_r, push_r, notion_r, slack_r = await asyncio.gather(
            check_prometheus(own),
            check_loki(own),
            _check_kubernetes_writes(cluster),
            _check_llm(cluster, own),
            check_github(client),
            check_github_push(client),
            check_notion(client),
            check_slack(client),
        )

    return {
        "checks": [prom_r, loki_r, check_alerts(), k8s_r, llm_r, gh_r, push_r, notion_r, slack_r],
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/{cluster_id}/metrics")
async def get_cluster_metrics(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """Cluster-wide golden signals (error %, p95 latency), and CPU and memory
    when this cluster saved a query for them."""
    cluster = await _load_cluster(cluster_id, user, db)
    base = _prom_base(cluster)
    if not base:
        raise HTTPException(status_code=503, detail="No Prometheus endpoint configured for this cluster.")

    try:
        cfg = mp.resolve(cluster.metrics_config, cluster.namespace)
    except mp.MetricsProfileNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Observability profile is not fully configured: missing {', '.join(exc.missing)}. Set these in Settings -> AI & metrics.",
        )
    async with tenant_client(6.0) as client:
        errors = await _query_scalar(client, base, mp.q_error_rate(cfg))
        latency = await _query_scalar(client, base, mp.q_latency_p95(cfg))
        usage = {
            name: await _query_scalar(client, base, query)
            for name, query in (("cpu", mp.q_cpu(cfg)), ("mem", mp.q_mem(cfg)))
            if query
        }

    def r(v: Optional[float], dp: int = 2) -> Optional[float]:
        return None if v is None or v != v else round(v, dp)

    return {"errors": r(errors), "latency": r(latency, 0), **{k: r(v) for k, v in usage.items()}}


def _window_seconds(window: Optional[str]) -> int:
    return int(window[:-1]) * {"m": 60, "h": 3600, "d": 86400, "s": 1}[window[-1]] if window else 0


@router.post("/{cluster_id}/query")
async def cluster_nl_query(
    cluster_id: uuid.UUID,
    payload: Dict[str, Any],
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
) -> Dict[str, Any]:
    """Natural-language metric query, planned from this cluster's own metrics
    profile. Translates the question to PromQL over the metric names the
    profile states, verifies it (only those identifiers, bounded window, never
    arbitrary code), then runs the *validated* query against this cluster's
    Prometheus. A cluster without a complete profile gets a reason, not an
    answer computed from some other application's metric names."""
    cluster = await _load_cluster(cluster_id, user, db)
    question = str((payload or {}).get("question", "")).strip()
    if not question:
        raise HTTPException(status_code=400, detail="question is required")
    return await ask_metrics(cluster, question)


async def ask_metrics(cluster: Any, question: str) -> Dict[str, Any]:
    """Plan, check and run one metric question on `cluster`. Also behind Slack."""
    from sre_agent.nl_query import plan_for_profile

    result: Dict[str, Any] = {
        "question": question,
        "promql": "",
        "valid": False,
        "executed": False,
        "data": None,
        "unit": None,
        "service": None,
        "kind": None,
        "window": None,
        "quantile": None,
        "by_service": False,
        "note": None,
        # How the measure moved, null when there is one number per service.
        "history": None,
        "error": None,
    }
    base = _prom_base(cluster)
    if not base:
        result["error"] = "No Prometheus endpoint configured for this cluster."
        return result
    try:
        cfg = mp.resolve(cluster.metrics_config, cluster.namespace)
    except mp.MetricsProfileNotConfigured as exc:
        result["error"] = (
            "This cluster's metrics profile is incomplete (missing "
            f"{', '.join(exc.missing)}). Finish it in Settings → AI & metrics."
        )
        return result
    except mp.MetricsProfileMalformed as exc:
        result["error"] = f"This cluster's metrics profile is malformed: {exc}"
        return result

    async with tenant_client(6.0) as client:
        services = sorted(
            await _query_by_label(client, base, mp.q_service_rps(cfg), cfg["service_label"])
        )
        plan = plan_for_profile(question, cfg, services)
        result.update(
            promql=plan.promql,
            valid=plan.valid,
            unit=plan.unit,
            service=plan.service,
            kind=plan.kind,
            window=plan.window,
            quantile=plan.intent.quantile if plan.intent else None,
            by_service=plan.by_service,
            note=plan.note or None,
        )
        if not plan.valid:
            result["error"] = plan.reason
            return result
        try:
            resp = await client.get(f"{base}/api/v1/query", params={"query": plan.promql})
            data = resp.json()
            if data.get("status") == "success":
                result["executed"] = True
                # A ratio over no requests is NaN, which is no reading.
                result["data"] = [row for row in data["data"]["result"] if math.isfinite(float(row["value"][1]))]
            else:
                result["error"] = f"Prometheus rejected the query: {data.get('error') or 'no reason given'}"
        except Exception as exc:
            result["error"] = f"Prometheus could not be read. {_failure_reason(exc)}"
        if result["data"] and plan.history:
            hours = min(h for h in _TREND_STEPS if h * 3600 >= _window_seconds(plan.window))
            stamps = _trend_window(hours)
            try:
                points = await _query_range(client, base, plan.history, stamps)
                result["history"] = {
                    "start": stamps[0],
                    "step_seconds": stamps.step,
                    "hours": hours,
                    "series": _trend_series(points, stamps, 3),
                }
            except Exception as exc:
                # The number asked for was read; only the drawing is missing.
                logger.warning("metrics question: history not read: %s", _failure_reason(exc))
    return result

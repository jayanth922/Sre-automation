"""Prometheus-backed discovery of candidate values for a cluster's
observability profile (sre_agent.metrics_profile).

This module never decides a cluster's profile — it only proposes candidates
for the admin to review and pick in Settings -> AI & metrics. Nothing here
is auto-applied or auto-saved; see metrics_profile.py's own fail-closed
philosophy, which this module must not undermine.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

import httpx

from .tenant_http import tenant_client

_TIMEOUT = 10.0
_MAX_CANDIDATES = 10
_MAX_SERVICES = 100


class MetricsDiscoveryError(Exception):
    """Raised when Prometheus itself cannot be reached or returns garbage.

    A failure to resolve any single field (e.g. no matching metric found)
    is NOT this error — it degrades that field to an empty candidate list
    with an explanatory note instead of failing the whole discovery.
    """

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


async def _get_json(client: httpx.AsyncClient, base: str, path: str, params: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(f"{base}{path}", params=params or {})
        data = resp.json()
    except Exception:
        return None
    if data.get("status") != "success":
        return None
    return data


# Metrics a language runtime or the monitoring stack reports about itself.
_RUNTIME_PREFIXES = (
    "alertmanager_", "container_", "go_", "jvm_", "kube_", "loki_", "net_conntrack_", "node_",
    "nodejs_", "process_", "prometheus_", "promhttp_", "python_", "scrape_",
)
# Labels that say where a series was scraped, not what it counts.
_SCRAPE_LABELS = frozenset({"namespace", "instance", "pod", "le", "quantile"})
_SERVICE_HINTS = ("service", "app", "job", "deployment", "container")
_STATUS_HINTS = ("status", "code", "outcome", "result")
_FAILURE_WORDS = re.compile(
    r"err|fail|fatal|crash|exception|timeout|timed.?out|unavailable|abort|panic",
    re.IGNORECASE,
)


def _hint_rank(name: str, hints: Sequence[str]) -> int:
    lowered = name.lower()
    return next((i for i, hint in enumerate(hints) if hint in lowered), len(hints))


def _rank(names: Iterable[str], hints: Sequence[str]) -> List[str]:
    """Every name, the familiar ones first. A name is a hint, never a filter:
    an application may call its metrics and labels anything."""
    return sorted(names, key=lambda n: (_hint_rank(n, hints), n))[:_MAX_CANDIDATES]


def _own_metrics(metric_names: List[str]) -> List[str]:
    return [n for n in metric_names if not n.startswith(_RUNTIME_PREFIXES)]


def _rank_request_metrics(metric_names: List[str]) -> List[str]:
    counters = [n for n in _own_metrics(metric_names) if n.endswith(("_total", "_count"))]
    return sorted(
        counters,
        key=lambda n: (_hint_rank(n, ("http", "request")), n.endswith("_count"), n),
    )[:_MAX_CANDIDATES]


def _rank_latency_histograms(metric_names: List[str]) -> List[str]:
    suffix = "_bucket"
    names = [n[: -len(suffix)] for n in _own_metrics(metric_names) if n.endswith(suffix)]
    hints = ("duration", "latency", "seconds")
    return sorted(names, key=lambda n: (_hint_rank(n, hints) == len(hints), n))[:_MAX_CANDIDATES]


async def _series_labels(client: httpx.AsyncClient, base: str, metric: str) -> List[str]:
    data = await _get_json(client, base, "/api/v1/series", {"match[]": metric})
    if not data:
        return []
    labels: set = set()
    for row in data.get("data", []):
        labels.update(row.keys())
    labels.discard("__name__")
    return sorted(labels)


async def _label_values(client: httpx.AsyncClient, base: str, label: str, metric: Optional[str] = None) -> List[str]:
    params = {"match[]": metric} if metric else None
    data = await _get_json(client, base, f"/api/v1/label/{label}/values", params)
    if not data:
        return []
    return [v for v in data.get("data", []) if isinstance(v, str)]


def _looks_like_http_status(values: List[str]) -> bool:
    return bool(values) and all(re.fullmatch(r"\d{3}", v) for v in values)


async def discover_metrics_profile(prometheus_url: str, namespace: Optional[str] = None) -> Dict[str, Any]:
    base = (prometheus_url or "").rstrip("/")
    if not base:
        raise MetricsDiscoveryError("Prometheus URL is required", status_code=400)

    result: Dict[str, Any] = {
        "service_label": {"candidates": [], "note": None},
        "request_metric": {"candidates": [], "note": None},
        "status_label": {"candidates": [], "note": None},
        "latency_histogram": {"candidates": [], "note": None},
        "error_regex": {"suggestion": None, "note": None},
        "cpu_query": {"suggestion": None, "note": None},
        "mem_query": {"suggestion": None, "note": None},
        # The names each service label carries, for marking the critical ones.
        "critical_services": {"by_label": {}, "note": None},
    }

    async with tenant_client(_TIMEOUT) as client:
        names_data = await _get_json(client, base, "/api/v1/label/__name__/values")
        if names_data is None:
            raise MetricsDiscoveryError(
                f"Could not reach Prometheus at {base}", status_code=400
            )
        metric_names: List[str] = [n for n in names_data.get("data", []) if isinstance(n, str)]

        # The application's own metrics, when its scrapes carry a namespace.
        own_names = metric_names
        if namespace:
            own_names = await _label_values(
                client, base, "__name__", f'{{namespace="{namespace}"}}'
            ) or metric_names

        request_candidates = _rank_request_metrics(own_names)
        result["request_metric"]["candidates"] = request_candidates
        if not request_candidates:
            result["request_metric"]["note"] = "No counter metric found"

        histogram_candidates = _rank_latency_histograms(own_names)
        result["latency_histogram"]["candidates"] = histogram_candidates
        if not histogram_candidates:
            result["latency_histogram"]["note"] = "No histogram metric found"

        top_request_metric = request_candidates[0] if request_candidates else None
        top_status_label: Optional[str] = None

        if top_request_metric:
            scoped = f'{top_request_metric}{{namespace="{namespace}"}}' if namespace else top_request_metric
            series_labels = await _series_labels(client, base, top_request_metric)
            own_labels = [n for n in series_labels if n not in _SCRAPE_LABELS]
            # A label that reads as a status is not a service, and the reverse.
            service_candidates = _rank(
                [n for n in own_labels if _hint_rank(n, _STATUS_HINTS) == len(_STATUS_HINTS)],
                _SERVICE_HINTS,
            )
            result["service_label"]["candidates"] = service_candidates
            for label in service_candidates:
                # Not every scrape carries a namespace label.
                names = await _label_values(client, base, label, scoped) or await _label_values(
                    client, base, label, top_request_metric
                )
                result["critical_services"]["by_label"][label] = names[:_MAX_SERVICES]
            if not service_candidates:
                result["service_label"]["note"] = f"No label on {top_request_metric} could be a service name"

            status_candidates = _rank(
                [n for n in own_labels if _hint_rank(n, _SERVICE_HINTS) == len(_SERVICE_HINTS)],
                _STATUS_HINTS,
            )
            result["status_label"]["candidates"] = status_candidates
            if status_candidates:
                top_status_label = status_candidates[0]
            else:
                result["status_label"]["note"] = f"No label on {top_request_metric} could be a status"
        else:
            result["service_label"]["note"] = "No request metric found to inspect for labels"
            result["status_label"]["note"] = "No request metric found to inspect for labels"

        if top_status_label:
            values = await _label_values(client, base, top_status_label, top_request_metric)
            if _looks_like_http_status(values) and any(v.startswith("5") for v in values):
                result["error_regex"]["suggestion"] = "5.."
            else:
                failures = [v for v in values if _FAILURE_WORDS.search(v)]
                if failures:
                    result["error_regex"]["suggestion"] = "|".join(
                        re.escape(v) for v in failures[:_MAX_CANDIDATES]
                    )
                else:
                    seen = ", ".join(values[:_MAX_CANDIDATES]) or "none"
                    result["error_regex"]["note"] = (
                        f"Choose the values of {top_status_label} that mean failure. Seen: {seen}"
                    )
        else:
            result["error_regex"]["note"] = "No status label found to inspect"

        ns_matcher = f'namespace="{namespace}"' if namespace else ""

        cpu_metric = next(
            (n for n in ("container_cpu_usage_seconds_total", "node_cpu_seconds_total") if n in metric_names),
            None,
        )
        if cpu_metric:
            sel = f"{{{ns_matcher}}}" if ns_matcher else ""
            result["cpu_query"]["suggestion"] = f"avg(rate({cpu_metric}{sel}[5m])) * 100"
        else:
            result["cpu_query"]["note"] = "No container/node CPU metric found"

        mem_metric = next(
            (n for n in ("container_memory_usage_bytes", "node_memory_MemAvailable_bytes") if n in metric_names),
            None,
        )
        if mem_metric:
            sel = f"{{{ns_matcher}}}" if ns_matcher else ""
            result["mem_query"]["suggestion"] = f"sum({mem_metric}{sel}) / (1024*1024*1024)"
        else:
            result["mem_query"]["note"] = "No container/node memory metric found"

    return result

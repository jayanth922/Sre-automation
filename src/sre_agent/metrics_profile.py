"""Per-cluster observability query profile.

The platform must not assume any one workload's metric schema. A cluster's
`metrics_config` (JSON) states its Prometheus conventions explicitly — there
is no platform-wide fallback, because silently substituting a guessed metric
name can return a confident-looking but wrong (or empty) result instead of an
honest "not configured". A cluster with an incomplete profile fails loudly
(`MetricsProfileNotConfigured`) rather than running queries built on guesses.
"""
from __future__ import annotations

import json
import math
from typing import Dict, FrozenSet, List, Optional, Tuple

# Every field a cluster must set explicitly in Settings -> AI & metrics before
# any Prometheus-backed query runs for it. (EXAMPLES below are shown in the UI
# as placeholder text only — they are never substituted into a real query.)
REQUIRED_KEYS: List[str] = [
    "service_label",
    "request_metric",
    "status_label",
    "error_regex",
    "latency_histogram",  # `_bucket` appended
]

# Whole queries that answer CPU and memory questions on Ask the metrics.
# and draw the Overview's CPU chart. Optional: not every Prometheus collects
# container metrics.
USAGE_KEYS: List[str] = ["cpu_query", "mem_query"]

EXAMPLES: Dict[str, str] = {
    "service_label": "service",
    "request_metric": "http_requests_total",
    "status_label": "status",
    "error_regex": "5..",
    "latency_histogram": "http_request_duration_seconds",
    "cpu_query": "avg(rate(container_cpu_usage_seconds_total[5m])) * 100",
    "mem_query": "sum(container_memory_usage_bytes) / (1024*1024*1024)",
}

# Extra fields the severity engine needs before it can classify urgency.
# Deliberately optional and deliberately separate from `cpu_query`.
#
# `cpu_query` cannot be reused for saturation: it is customer-authored with no
# declared unit (the example above returns a percentage, others return a
# ratio), while the severity engine wants 0.0–1.0. Guessing wrong by 100x in
# the low direction would understate urgency and make a plan *more* likely to
# run unattended, so saturation gets its own field with its unit stated rather
# than a conversion inferred from a number's magnitude.
#
# A cluster that sets neither keeps today's behaviour exactly: urgency stays
# unmeasured, severity escalates to UNKNOWN, and every plan needs a human.
# That is the safe direction to fail, so these stay optional.
SEVERITY_KEYS: List[str] = [
    "saturation_query",
    "memory_saturation_query",
    "slo_target",
    "latency_slo_seconds",
    "latency_slo_target",
]

SEVERITY_EXAMPLES: Dict[str, str] = {
    # Must return 0.0–1.0 (a ratio, not a percentage), and should return one
    # series. `$service` is substituted with the alerting service's name, so
    # the reading describes the service that is actually on fire rather than
    # a cluster-wide average that dilutes it. A query without `$service` is
    # used verbatim.
    #
    # The larger of CPU and memory: a service about to be OOM-killed is full
    # whatever its CPU reads. `label_replace` keeps the two ratios apart, since
    # `or` would drop the second of two series with the same empty label set;
    # either one alone still answers when the other is not exported.
    "saturation_query": (
        "max("
        'label_replace(avg(rate(process_cpu_seconds_total{job="$service"}[5m])) '
        '/ avg(kube_pod_container_resource_limits{resource="cpu",container="$service"}), '
        '"resource", "cpu", "", "")'
        " or "
        'label_replace(max(process_resident_memory_bytes{job="$service"}) '
        '/ max(kube_pod_container_resource_limits{resource="memory",container="$service"}), '
        '"resource", "memory", "", "")'
        ")"
    ),
    # Memory alone, as a fraction of the limit: 1.0 is the limit, where the
    # container is OOM-killed. The saturation ratio above cannot stand in for
    # it, because its outer `max` drops the `resource` label that says which
    # ratio won. Severity reads both this and its trend: a leak that has not
    # failed a request yet is still minutes from killing the service.
    "memory_saturation_query": (
        'max(process_resident_memory_bytes{job="$service"}) '
        '/ max(kube_pod_container_resource_limits{resource="memory",container="$service"})'
    ),
    # Availability target as a fraction, e.g. 0.99 for "99% of requests
    # succeed". The error budget is 1 - slo_target.
    "slo_target": "0.99",
    # The latency objective, read off `latency_histogram`: this fraction of
    # requests finishes within this many seconds. Without it severity sees
    # failures only, and a service that is slow but never fails measures as
    # healthy. Set both or neither; the seconds must be one of the
    # histogram's own bucket bounds, because no other value can be counted.
    "latency_slo_seconds": "1",
    "latency_slo_target": "0.95",
}

# Which services customers or revenue depend on, as a JSON list of the names
# `service_label` carries. Severity rates a failure of one of these higher.
CRITICAL_SERVICES_KEY = "critical_services"

_LATENCY_SLO_KEYS = ("latency_slo_seconds", "latency_slo_target")

# Numeric severity fields: exclusive upper bound (the lower is 0), and what to
# tell an operator whose value does not fit.
_FRACTION = "expected a fraction strictly between 0 and 1, such as 0.99"
_SEVERITY_NUMBERS: Dict[str, Tuple[float, str]] = {
    "slo_target": (1.0, _FRACTION),
    "latency_slo_target": (1.0, _FRACTION),
    "latency_slo_seconds": (math.inf, "expected a positive number of seconds"),
}

# Which Prometheus label carries the Kubernetes namespace. Not customer-
# configurable (no Settings field exists for it): Prometheus's own Kubernetes
# service-discovery relabeling universally emits this label as `namespace`,
# so this is a k8s-wide convention rather than a per-app guess.
NAMESPACE_LABEL = "namespace"


class MetricsProfileMalformed(ValueError):
    """Raised when an optional profile field is present but unusable.

    Distinct from `MetricsProfileNotConfigured`: "you did not set this" is a
    normal state with a safe default, while "you set this to something I
    cannot read" is a configuration error that must be surfaced rather than
    silently treated as absent.
    """

    def __init__(self, key: str, value: object, expectation: str):
        self.key = key
        self.value = value
        super().__init__(
            f"Observability profile field {key!r} is malformed "
            f"({value!r}): {expectation}"
        )


class MetricsProfileNotConfigured(ValueError):
    """Raised when a cluster's observability profile is missing required
    fields — callers must surface this as a clear "not configured" error,
    never swallow it and run queries against guessed metric names."""

    def __init__(self, missing: List[str]):
        self.missing = missing
        super().__init__(
            "Observability profile is not configured: missing " + ", ".join(missing)
        )


def resolve(raw: Optional[str], namespace: Optional[str] = None) -> Dict[str, str]:
    """Build this cluster's observability profile strictly from its stored
    config. Raises MetricsProfileNotConfigured if any required field is
    missing — never fills gaps with a guessed default."""
    cfg: Dict[str, str] = {}
    data = None
    if raw:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = None
        if isinstance(data, dict):
            for key in REQUIRED_KEYS:
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    cfg[key] = val.strip()

    missing = [k for k in REQUIRED_KEYS if k not in cfg]
    if missing:
        raise MetricsProfileNotConfigured(missing)

    if isinstance(data, dict):
        for key in USAGE_KEYS:
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                cfg[key] = val.strip()

    # Severity fields are optional, so an absent one is not an error — but a
    # present one that will not parse is. Dropping a malformed `slo_target`
    # silently would leave the burn rate unmeasured with no indication why.
    if isinstance(data, dict):
        for key in SEVERITY_KEYS:
            val = data.get(key)
            if val is None or (isinstance(val, str) and not val.strip()):
                continue
            if key in _SEVERITY_NUMBERS:
                upper, expectation = _SEVERITY_NUMBERS[key]
                try:
                    number = float(val)
                except (TypeError, ValueError):
                    raise MetricsProfileMalformed(key, val, expectation)
                if not 0.0 < number < upper:
                    raise MetricsProfileMalformed(key, val, expectation)
                cfg[key] = str(number)
            elif isinstance(val, str):
                cfg[key] = val.strip()
        # Half a latency objective measures nothing, and would look configured.
        for key, other in (_LATENCY_SLO_KEYS, _LATENCY_SLO_KEYS[::-1]):
            if key in cfg and other not in cfg:
                raise MetricsProfileMalformed(
                    other, data.get(other), f"required when {key!r} is set"
                )

    cfg["namespace_label"] = NAMESPACE_LABEL
    cfg["namespace"] = (namespace or "").strip()
    return cfg


def critical_services(raw: Optional[str]) -> Optional[FrozenSet[str]]:
    """The services this cluster marked critical, or None if it never said.

    An empty set means "none of them", which is an answer; None is not one, and
    the severity engine then treats every service as critical.
    """
    try:
        names = json.loads(json.loads(raw or "")[CRITICAL_SERVICES_KEY])
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(names, list):
        return None
    return frozenset(str(n).strip().lower() for n in names if str(n).strip())


def service_label(raw: Optional[str]) -> Optional[str]:
    """The label this cluster names its services with, or None if unset."""
    try:
        label = json.loads(raw or "")["service_label"]
    except (KeyError, TypeError, ValueError):
        return None
    return (label.strip() or None) if isinstance(label, str) else None


def alert_service(labels: Optional[Dict[str, str]], label: Optional[str]) -> Optional[str]:
    """The service an alert is about: the cluster's own label first, then the
    two names alert rules commonly use."""
    for key in (label, "service", "app"):
        value = str((labels or {}).get(key) or "").strip() if key else ""
        if value:
            return value
    return None


def _ns_matcher(c: Dict[str, str]) -> str:
    """`namespace="x"` when the cluster is namespace-scoped, else empty."""
    ns = c.get("namespace") or ""
    return f'{c.get("namespace_label", "namespace")}="{ns}"' if ns else ""


def _sel(c: Dict[str, str], *extra: str) -> str:
    """Build a `{...}` label selector, always including the namespace scope."""
    parts = [p for p in (_ns_matcher(c), *extra) if p]
    return "{" + ",".join(parts) + "}" if parts else ""


# ── Per-service (RED) ────────────────────────────────────────────────────────
def q_service_rps(c: Dict[str, str]) -> str:
    return f"sum by ({c['service_label']}) (rate({c['request_metric']}{_sel(c)}[1m]))"


def q_service_total(c: Dict[str, str]) -> str:
    return f"sum by ({c['service_label']}) (rate({c['request_metric']}{_sel(c)}[5m]))"


def q_service_errors(c: Dict[str, str]) -> str:
    sel = _sel(c, f'{c["status_label"]}=~"{c["error_regex"]}"')
    return f'sum by ({c["service_label"]}) (rate({c["request_metric"]}{sel}[5m]))'


def q_service_requests(c: Dict[str, str], window: str, errors_only: bool = False) -> str:
    """Each service's requests (or only its failed ones) over a whole window."""
    extra = (f'{c["status_label"]}=~"{c["error_regex"]}"',) if errors_only else ()
    return f"sum by ({c['service_label']}) (increase({c['request_metric']}{_sel(c, *extra)}[{window}]))"


def q_service_latency(c: Dict[str, str], quantile: float) -> str:
    return f"histogram_quantile({quantile}, sum by ({c['service_label']}, le) (rate({c['latency_histogram']}_bucket{_sel(c)}[5m]))) * 1000"


# ── Cluster-wide golden signals ──────────────────────────────────────────────
def q_error_rate(c: Dict[str, str]) -> str:
    err = _sel(c, f'{c["status_label"]}=~"{c["error_regex"]}"')
    return (
        f'sum(rate({c["request_metric"]}{err}[5m]))'
        f" / sum(rate({c['request_metric']}{_sel(c)}[5m])) * 100"
    )


def q_latency_p95(c: Dict[str, str]) -> str:
    return f"histogram_quantile(0.95, sum(rate({c['latency_histogram']}_bucket{_sel(c)}[5m])) by (le)) * 1000"


def q_cpu(c: Dict[str, str]) -> Optional[str]:
    return c.get("cpu_query")


def q_mem(c: Dict[str, str]) -> Optional[str]:
    return c.get("mem_query")


# ── Severity inputs, scoped to the incident's own service ────────────────────
# These feed the severity engine, so they are deliberately narrow: one
# service, one window, and the numerator/denominator kept apart. A single
# PromQL division would collapse "no requests at all" and "requests, none of
# them failing" into the same empty result, and those two mean opposite
# things — see `severity_telemetry.error_ratio`.
def q_sev_requests(
    c: Dict[str, str], service: str, window: str, offset: Optional[str] = None
) -> str:
    sel = _sel(c, f'{c["service_label"]}="{service}"')
    return f"sum(rate({c['request_metric']}{sel}[{window}]{_offset(offset)}))"


def q_sev_errors(
    c: Dict[str, str], service: str, window: str, offset: Optional[str] = None
) -> str:
    sel = _sel(
        c,
        f'{c["service_label"]}="{service}"',
        f'{c["status_label"]}=~"{c["error_regex"]}"',
    )
    return f"sum(rate({c['request_metric']}{sel}[{window}]{_offset(offset)}))"


def q_error_ratio(c: Dict[str, str], service: Optional[str], window: str) -> str:
    """The share of requests that failed, for one service or the whole cluster.

    An error counter has no series until its first error, so without
    `or vector(0)` a healthy service, or the fresh pod a rollback starts,
    answers nothing and cannot be verified. `> 0` keeps an idle or unscraped
    service empty: with no requests there is no ratio.
    """
    svc = f'{c["service_label"]}="{service}"' if service else ""
    err = _sel(c, svc, f'{c["status_label"]}=~"{c["error_regex"]}"')
    metric = c["request_metric"]
    return (
        f"(sum(rate({metric}{err}[{window}])) or vector(0)) "
        f"/ (sum(rate({metric}{_sel(c, svc)}[{window}])) > 0)"
    )


def _offset(offset: Optional[str]) -> str:
    return f" offset {offset}" if offset else ""


SERVICE_PLACEHOLDER = "$service"


def q_sev_saturation(c: Dict[str, str], service: str = "") -> Optional[str]:
    """The cluster's own saturation expression, or None if it set none.

    `$service` is substituted so the reading is scoped to the service the
    incident is about. Substitution is textual because the expression is the
    cluster's, not ours to parse — an operator who wants a cluster-wide
    number simply omits the placeholder.
    """
    return _scoped_query(c, "saturation_query", service)


def q_sev_memory_saturation(c: Dict[str, str], service: str = "") -> Optional[str]:
    """The cluster's memory-to-limit expression, scoped as `q_sev_saturation`
    is, or None if it set none."""
    return _scoped_query(c, "memory_saturation_query", service)


def q_trend_per_second(query: str, window: str, step: str = "30s") -> str:
    """The per-second slope of `query` over the last `window`."""
    return f"deriv(({query})[{window}:{step}])"


def _scoped_query(c: Dict[str, str], key: str, service: str) -> Optional[str]:
    query = c.get(key)
    if not query:
        return None
    if SERVICE_PLACEHOLDER not in query:
        return query
    # A scoped query with nothing to scope it to is not a query: sending the
    # placeholder through would be a PromQL parse error, and blanking it would
    # silently widen the match.
    return query.replace(SERVICE_PLACEHOLDER, service) if service else None


def slo_target(c: Dict[str, str]) -> Optional[float]:
    """Availability target as a fraction, or None if the cluster set none."""
    raw = c.get("slo_target")
    return float(raw) if raw else None


def latency_slo(c: Dict[str, str]) -> Optional[Tuple[float, float]]:
    """``(seconds, target fraction)``, or None if the cluster set none."""
    if not c.get("latency_slo_seconds"):
        return None
    return float(c["latency_slo_seconds"]), float(c["latency_slo_target"])


def q_sev_timed(c: Dict[str, str], service: str, window: str) -> str:
    """Rate of all requests the latency histogram counted."""
    sel = _sel(c, f'{c["service_label"]}="{service}"')
    return f"sum(rate({c['latency_histogram']}_count{sel}[{window}]))"


def q_sev_fast(c: Dict[str, str], service: str, window: str, seconds: float) -> str:
    """Rate of requests that finished within ``seconds``.

    Client libraries write a whole-number bound as `1` or as `1.0`, so both
    are matched; a histogram only ever carries one of them.
    """
    bound = f"{seconds:g}"
    spellings = [bound] if "." in bound else [bound, f"{bound}.0"]
    le = "|".join(x.replace(".", "\\\\.") for x in spellings)
    sel = _sel(c, f'{c["service_label"]}="{service}"', f'le=~"{le}"')
    return f"sum(rate({c['latency_histogram']}_bucket{sel}[{window}]))"

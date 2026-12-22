#!/usr/bin/env python3
"""
Real Prometheus MCP Server

This MCP server directly queries Prometheus using the prometheus_api_client
library instead of calling mock APIs. It provides production-ready metrics
querying through the Model Context Protocol.
"""

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional, Union

from mcp.server.fastmcp import FastMCP
from prometheus_api_client import PrometheusConnect
from pydantic import BaseModel, Field
from telemetry_target import Target, saved_target

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize Prometheus client
prom_client = None
last_connection_attempt = 0
CONNECTION_RETRY_INTERVAL = 10  # Seconds between retries

# A high-cardinality query (broad label matcher) crossed with a fine step over
# a long window can return thousands of series x thousands of points each —
# one real run blew a 1M-token LLM context by 2.4x from a single tool result.
# Cap what goes back to the agent; note when we've cut something so it knows
# the data is a sample, not the full series.
MAX_METRIC_SERIES = 20
MAX_POINTS_PER_SERIES = 120


def _iso_point(point: Any) -> Any:
    """A range sample with its time as RFC3339 in UTC, not epoch seconds.

    The model had to convert the epochs itself and got them wrong in three
    runs: it filed the sample of 04:12:40Z under 04:09:20Z, before the fault
    that caused it.
    """
    try:
        moment = datetime.fromtimestamp(float(point[0]), tz=timezone.utc)
    except (TypeError, ValueError, IndexError, OverflowError, OSError):
        return point
    return [moment.isoformat(timespec="seconds").replace("+00:00", "Z"), *point[1:]]


def _downsample_range_result(result: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Cap series count and points-per-series on a Prometheus range-query result."""
    total_series = len(result)
    series_truncated = total_series > MAX_METRIC_SERIES
    kept = result[:MAX_METRIC_SERIES]

    points_truncated = False
    downsampled = []
    for series in kept:
        values = series.get("values", [])
        if len(values) > MAX_POINTS_PER_SERIES:
            points_truncated = True
            # Evenly-spaced subsample so the shape of the series over time
            # is preserved instead of just keeping the earliest window.
            step = len(values) / MAX_POINTS_PER_SERIES
            values = [values[int(i * step)] for i in range(MAX_POINTS_PER_SERIES)]
        downsampled.append({**series, "values": [_iso_point(point) for point in values]})

    return {
        "result": downsampled,
        "series_returned": len(downsampled),
        "series_total": total_series,
        "series_truncated": series_truncated,
        "points_per_series_truncated": points_truncated,
        "points_per_series_cap": MAX_POINTS_PER_SERIES,
    }


# get_metric_range downsamples via _downsample_range_result above, but an
# instant/vector query (get_metric) has no time-axis to downsample — an
# under-filtered PromQL query can still match thousands of series and each
# one carries a full label set, so this caps series count the same way.
MAX_INSTANT_SERIES = 50


def _cap_vector_result(result: Any) -> Dict[str, Any]:
    """Cap series count (and, as a last resort, serialized size) on an
    instant PromQL query result so a broad/unfiltered match can't blow the
    LLM context the way an uncapped range query once did."""
    if not isinstance(result, list):
        return {"result": result}

    total = len(result)
    kept = result[:MAX_INSTANT_SERIES]
    payload = {
        "result": kept,
        "series_returned": len(kept),
        "series_total": total,
        "series_truncated": total > MAX_INSTANT_SERIES,
    }

    max_chars = 200_000
    while True:
        text = json.dumps(payload, separators=(",", ":"), default=str)
        if len(text) <= max_chars or len(payload["result"]) <= 1:
            return payload
        payload["result"] = payload["result"][: max(1, len(payload["result"]) // 2)]
        payload["series_truncated"] = True


NO_DATA_NOTE = (
    "NO DATA: no series matched this query. That is not a reading of zero and "
    "not evidence that the signal was normal: the metric or its labels may not "
    "exist here (list_metric_names shows what does), or the service may have "
    "stopped being scraped (up{job=\"<service>\"} reads 0). Report this signal "
    "as not measured."
)


def _mark_no_data(payload: Dict[str, Any], series: Any) -> Dict[str, Any]:
    """Say so in the payload when a query matched no series at all.

    An empty `result` reached the agent as `[]`, and three of five rehearsal
    diagnoses (2026-12-19) turned exactly that into "no CPU or memory
    pressure". Silence from a metric that does not exist reads the same as a
    healthy one unless the tool says which it is.
    """
    if isinstance(series, list) and not series:
        payload["no_data"] = True
        payload["no_data_note"] = NO_DATA_NOTE
    return payload


def _saturation_candidates(
    service: str, namespace: Optional[str], cpu_metric: str, memory_metric: str
) -> Dict[str, List[str]]:
    """PromQL for each saturation reading, best source first.

    cAdvisor's per-container series come first. Not every cluster scrapes it
    (Meridian scrapes its services and kube-state-metrics, nothing else), so the
    process metrics every official Prometheus client library exports follow,
    under the scrape job named for the service. Every candidate stays inside the
    namespace when one is given: a `namespace` label where the scrape attaches
    one, else a scrape target addressed as `<service>.<namespace>.svc`.
    """
    pods = f'pod=~"{service}.*",container!="",container!="POD"'
    job = f'job="{service}"'
    if namespace:
        pods += f',namespace="{namespace}"'
        process_scopes = [
            f'{job},namespace="{namespace}"',
            f'{job},instance=~"{service}[.]{namespace}[.]svc.*"',
        ]
    else:
        process_scopes = [job]
    limit_scope = f'pod=~"{service}.*"' + (
        f',namespace="{namespace}"' if namespace else ""
    )
    return {
        "cpu_cores": [f"sum(rate({cpu_metric}{{{pods}}}[5m]))"]
        + [f"sum(rate(process_cpu_seconds_total{{{s}}}[5m]))" for s in process_scopes],
        "memory_bytes": [f"sum({memory_metric}{{{pods}}})"]
        + [f"sum(process_resident_memory_bytes{{{s}}})" for s in process_scopes],
        "cpu_limit_cores": [
            f'sum(kube_pod_container_resource_limits{{resource="cpu",{limit_scope}}})'
        ],
        "memory_limit_bytes": [
            f'sum(kube_pod_container_resource_limits{{resource="memory",{limit_scope}}})'
        ],
    }


def _scrape_candidates(service: str, namespace: Optional[str]) -> List[str]:
    """PromQL for whether the service's own metrics are still being collected.

    A `rate(...[5m])` keeps answering for five minutes after scraping stops, so
    a service whose exporter has died reads as healthy with falling traffic. On
    2026-12-20 (incident 0e784c94) an investigation concluded from exactly that
    that the service "is being scraped" while `up` had read 0 all along.
    Prometheus writes `up` itself, so it carries the scrape job rather than the
    application's `service` label; the namespace is found the same two ways as
    for saturation.
    """
    job = f'job="{service}"'
    if not namespace:
        return [f"min(up{{{job}}})", f'min(up{{service="{service}"}})']
    return [
        f'min(up{{{job},namespace="{namespace}"}})',
        f'min(up{{{job},instance=~"{service}[.]{namespace}[.]svc.*"}})',
        f'min(up{{service="{service}",namespace="{namespace}"}})',
    ]


SCRAPE_DOWN_NOTE = (
    "NOT BEING SCRAPED: at least one of this service's scrape targets is down. "
    "A rate over 5m still covers the minutes before the scrape stopped, so the "
    "readings here may be old; they do not show how the service is doing now."
)

SATURATION_MEASURED_NOTE = (
    "Raw usage, not a verdict: saturation means usage near a limit, so compare "
    "cpu_cores with cpu_limit_cores and memory_bytes with memory_limit_bytes. A "
    "process_* reading covers the process the scrape reached, not every replica."
)
SATURATION_UNMEASURED_NOTE = (
    "NOT MEASURED: no CPU or memory usage series exists for this service under "
    "any query tried. Saturation is unknown; it was not observed to be normal."
)


def _reading_text(entry: Dict[str, Any]) -> str:
    """One golden-signal reading as a few characters: its first sample, or why
    there is none. A failed or empty query must never print as a number."""
    if not isinstance(entry, dict):
        return "unreadable"
    if "value" not in entry:
        return "query failed" if "error" in entry else "no data"
    if entry.get("no_data"):
        return "no data"
    rows = (entry.get("value") or {}).get("result")
    if not isinstance(rows, list) or not rows:
        return "no data"
    sample = rows[0].get("value") if isinstance(rows[0], dict) else None
    if not isinstance(sample, (list, tuple)) or len(sample) < 2:
        return "unreadable"
    try:
        text = f"{float(sample[1]):.4g}"
    except (TypeError, ValueError):
        text = str(sample[1])
    return text if len(rows) == 1 else f"{text} (first of {len(rows)} series)"


def _golden_signals_summary(results: Dict[str, Any]) -> str:
    """Every reading on one line, placed first in the tool's answer.

    The full answer is long: each signal carries its query and label set, and
    saturation comes last. A specialist cut short at its wall-clock limit
    reports each tool result in about 600 characters, and in rehearsal 5
    (2026-12-19, incident 2bcb326e) that cut fell inside the traffic reading.
    The supervisor never saw the measured CPU and memory and wrote "no
    CPU/memory utilization was queried". A summary first survives any cut.
    """
    saturation = results.get("saturation") or {}
    parts = [
        f"latency_p99_seconds={_reading_text(results.get('latency', {}))}",
        f"traffic_rps={_reading_text(results.get('traffic', {}))}",
        f"errors_5xx_rps={_reading_text(results.get('errors', {}))}",
    ]
    if saturation.get("measured"):
        parts.append(
            "saturation MEASURED: "
            f"cpu_cores={_reading_text(saturation.get('cpu_cores', {}))} "
            f"of limit {_reading_text(saturation.get('cpu_limit_cores', {}))}, "
            f"memory_bytes={_reading_text(saturation.get('memory_bytes', {}))} "
            f"of limit {_reading_text(saturation.get('memory_limit_bytes', {}))}"
        )
    else:
        parts.append("saturation NOT MEASURED (no usage series under any query tried)")
    scrape = results.get("scrape") or {}
    parts.append(
        f"scrape_up={_reading_text(scrape)}"
        + (" NOT BEING SCRAPED, readings may be old" if "note" in scrape else "")
    )
    return "; ".join(parts)


@lru_cache(maxsize=8)
def _saved_client(target: Target) -> PrometheusConnect:
    return PrometheusConnect(url=target.url, session=target.session)


def _prometheus_get() -> "tuple[Optional[str], Any]":
    """(base URL, GET function) for this request. Call it before entering a
    worker thread, which does not see which cluster is asking."""
    import requests

    target = saved_target("prometheus_url")
    if target is not None:
        return target.url, target.session.get
    return (os.getenv("PROMETHEUS_URL") or "").rstrip("/") or None, requests.get


def get_prom_client() -> Optional[PrometheusConnect]:
    """
    Get Prometheus client, attempting to initialize if necessary.
    Implements lazy loading and backoff to handle startup race conditions.

    A cluster that saved its own Prometheus gets a client for that one. This
    raises when it saved one that may not be called: the deployment's own
    describes another system, so it is never read instead.
    """
    target = saved_target("prometheus_url")
    if target is not None:
        return _saved_client(target)

    global prom_client, last_connection_attempt

    if prom_client:
        return prom_client
        
    # Check if we should retry
    now = time.time()
    if now - last_connection_attempt < CONNECTION_RETRY_INTERVAL:
        logger.warning(f"⚠️ Prometheus client not ready, waiting for retry interval ({int(CONNECTION_RETRY_INTERVAL - (now - last_connection_attempt))}s)")
        return None
        
    last_connection_attempt = now
    
    prometheus_url = os.getenv("PROMETHEUS_URL")
    if not prometheus_url:
        logger.warning("⚠️ PROMETHEUS_URL not set, server will not function")
        return None

    try:
        logger.info(f"🔄 Attempting to connect to Prometheus at {prometheus_url}...")
        client = PrometheusConnect(url=prometheus_url, disable_ssl=False)
        # Test connection
        if client.check_prometheus_connection():
            logger.info(f"✅ Connected to Prometheus at {prometheus_url}")
            prom_client = client
            return prom_client
        else:
            logger.error(f"❌ Connection check failed for {prometheus_url}")
            return None
    except Exception as e:
        logger.error(f"❌ Failed to connect to Prometheus: {e}")
        return None


def _coerce_with_reason(
    value: Union[str, int, float, datetime, None]
) -> "tuple[datetime, Optional[str]]":
    """Coerce an LLM-supplied time argument, and say when the coercion gave up.

    The prometheus_api_client library expects datetime objects for
    custom_query_range (it calls .timestamp() on them). LLMs pass strings
    (RFC3339, unix epoch, relative like "5m"/"1h"), which previously
    triggered "'str' object has no attribute 'timestamp'" 500-style errors.
    This helper accepts any of the common formats and always returns a
    timezone-aware datetime (UTC).

    The last-resort fallback is now(), so a malformed argument cannot crash the
    call. That is the right behaviour and the wrong silence: the caller asked
    about one moment and was answered about another, with nothing in the result
    saying so. Return the reason alongside, so callers can put it in the result.
    """
    if value is None or value == "":
        return datetime.now(timezone.utc), None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)), None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc), None
    if isinstance(value, str):
        s = value.strip()
        # The investigation guard asks for an explicit time and offers "now"
        # for the current value; it must not then read as an unparseable one.
        if s.lower() == "now":
            return datetime.now(timezone.utc), None
        # Relative shorthand: "5m", "1h", "30s", "2h30m"
        if s and s[0] != "-" and s[-1] in {"s", "m", "h", "d"}:
            try:
                total_seconds = 0
                num = ""
                for ch in s:
                    if ch.isdigit():
                        num += ch
                    elif ch in {"s", "m", "h", "d"} and num:
                        n = int(num)
                        total_seconds += n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[ch]
                        num = ""
                if total_seconds > 0:
                    return (
                        datetime.now(timezone.utc) - timedelta(seconds=total_seconds),
                        None,
                    )
            except Exception:
                pass
        # Unix timestamp
        try:
            return datetime.fromtimestamp(float(s), tz=timezone.utc), None
        except (ValueError, OSError):
            pass
        # RFC3339 / ISO-8601
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)), None
        except ValueError:
            pass
    # Last resort: now() so the call doesn't crash; the agent will see
    # an empty result rather than a tool error.
    logger.warning(f"Could not coerce {value!r} to datetime; defaulting to now().")
    return datetime.now(timezone.utc), f"could not parse time={value!r}"


def _coerce_to_datetime(value: Union[str, int, float, datetime, None]) -> datetime:
    """Coerce LLM-supplied time arguments into a real datetime."""
    resolved, _reason = _coerce_with_reason(value)
    return resolved


def _sample_timestamp(result: Any) -> Optional[float]:
    """The instant Prometheus itself stamped on the sample it returned.

    This is the authoritative answer to "when is this value from" — better than
    the client's clock, and the only way to see that a query answered about a
    moment other than the one that was asked for.
    """
    if not isinstance(result, list) or not result:
        return None
    first = result[0]
    if not isinstance(first, dict):
        return None
    value = first.get("value")
    if isinstance(value, (list, tuple)) and value:
        try:
            return float(value[0])
        except (TypeError, ValueError):
            return None
    return None


def _evaluation_stamp(
    result: Any,
    *,
    time_argument: Any,
    requested: Optional[datetime],
    coerce_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Say which single moment an instant query actually answered about.

    An instant vector is a number with no visible timestamp once it reaches the
    agent's transcript. A specialist reconstructing an incident that ended ten
    minutes ago, who omits `time`, is handed the value NOW and has nothing in
    the result to warn them it is not the incident's value. Trial 5 did exactly
    that and reported "we're missing the live measurement" while holding one.
    """
    stamp: Dict[str, Any] = {"time_argument": time_argument or None}

    sampled = _sample_timestamp(result)
    if sampled is not None:
        moment, source = sampled, "prometheus sample"
    elif requested is not None:
        moment, source = requested.timestamp(), "requested time (query returned no sample)"
    else:
        moment, source = datetime.now(timezone.utc).timestamp(), (
            "client clock (query returned no sample)"
        )
    stamp["evaluated_at"] = datetime.fromtimestamp(moment, timezone.utc).isoformat()
    stamp["evaluated_at_source"] = source

    if coerce_error:
        stamp["warning"] = (
            f"TIME ARGUMENT IGNORED: {coerce_error}. This is the value NOW, not at "
            f"the moment you asked for, so it is NOT evidence about a past window. "
            f"Re-run with an RFC3339 timestamp (2026-09-23T02:32:08Z) or a unix "
            f"epoch."
        )
    elif not time_argument:
        stamp["warning"] = (
            "No time= was given, so this is the value NOW. If you are "
            "investigating a window that has already passed, this number does "
            "not describe that window and is not evidence about it. Re-run with "
            "time=<RFC3339 at the incident>, or use get_metric_range to see the "
            "window itself."
        )
    return stamp


# Create FastMCP server with host/port from environment
port = int(os.getenv("HTTP_PORT", "3000"))
host = os.getenv("HOST", "0.0.0.0")

mcp = FastMCP("prometheus-real-mcp-server", host=host, port=port)


# Tool implementations

@mcp.tool()
async def check_prometheus_health() -> str:
    """
    Check the health of the Prometheus connection.
    Returns the status and URL being used.
    """
    client = get_prom_client()
    url = os.getenv("PROMETHEUS_URL", "NOT_SET")
    target = saved_target("prometheus_url")
    if target is not None:
        url = target.url
        try:
            # Not check_prometheus_connection(): it asks for "/", which
            # Prometheus answers with a redirect to its web page.
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: target.session.get(
                    f"{target.url}/api/v1/query", params={"query": "1"}, timeout=10
                ),
            )
            response.raise_for_status()
        except Exception as e:
            logger.warning(f"Saved Prometheus is unreachable: {e}")
            client = None
    
    if client:
        return json.dumps({
            "status": "healthy",
            "url": url,
            "message": "Connected to Prometheus"
        }, separators=(",", ":"))
    else:
        return json.dumps({
            "status": "unhealthy",
            "url": url,
            "message": "Failed to connect to Prometheus. Check PROMETHEUS_URL and network connectivity."
        }, separators=(",", ":"))

@mcp.tool()
async def get_metric(query: str, time: str = None) -> str:
    """
    Query a Prometheus metric using PromQL at a single instant.
    
    Args:
        query: PromQL query string (e.g., 'cpu_usage{namespace="production"}')
        time: RFC3339 timestamp, unix timestamp, a relative offset such as
            "10m", or "now". Always pass it: an investigation refuses a call
            without it. When you are reconstructing an incident that has
            already passed, pass the incident's timestamp — "now" reads the
            value NOW, which is not evidence about that window.

    The result always carries `evaluated_at`: the instant the returned sample is
    stamped with. A value can then never be read as describing a moment it does
    not describe.
    """
    client = get_prom_client()
    if not client:
        return "Error: Could not connect to Prometheus. Please check infrastructure status."

    logger.info(f"Querying Prometheus: {query} (time={time})")

    # Run in thread pool to avoid blocking
    loop = asyncio.get_event_loop()
    try:
        # prometheus_api_client.custom_query(query, params=None) takes a
        # DICT for params (positional second arg). Passing `time` directly
        # was producing "'str' object is not a mapping" errors. The HTTP
        # /api/v1/query endpoint accepts a `time=` query param (unix epoch).
        requested_dt = None
        coerce_error = None
        if time:
            requested_dt, coerce_error = _coerce_with_reason(time)
            params = {"time": str(int(requested_dt.timestamp()))}
            result = await loop.run_in_executor(
                None, lambda: client.custom_query(query, params=params)
            )
        else:
            result = await loop.run_in_executor(None, client.custom_query, query)

        payload = _mark_no_data(_cap_vector_result(result), result)
        payload.update(
            _evaluation_stamp(
                result,
                time_argument=time,
                requested=requested_dt,
                coerce_error=coerce_error,
            )
        )
        return json.dumps(payload, separators=(",", ":"), default=str)
    except Exception as e:
        # Try to expose HTTP status / body so the agent can distinguish
        # "your PromQL is malformed" (400/422 from Prometheus) from
        # "Prometheus is unreachable" (connection error / 5xx). Without
        # this the agent only saw a generic "Error" string and tended to
        # blame "monitoring is broken".
        status = getattr(getattr(e, "response", None), "status_code", None)
        body = ""
        try:
            body = getattr(e, "response", None).text[:300] if getattr(e, "response", None) else ""
        except Exception:
            body = ""
        logger.error(f"Error querying metric (status={status}, body={body!r}): {e}")
        if status and 400 <= status < 500:
            return (
                f"Error querying metric: query was rejected by Prometheus "
                f"(HTTP {status}). The PromQL is likely malformed or uses "
                f"unknown labels. query={query!r}; body={body[:200]!r}"
            )
        if status and status >= 500:
            return (
                f"Error querying metric: Prometheus returned HTTP {status} "
                f"(server-side issue, NOT a problem with the metrics pipeline). "
                f"query={query!r}; body={body[:200]!r}"
            )
        return f"Error querying metric: {e}"


@mcp.tool()
async def get_metric_range(query: str, start_time: str, end_time: str, step: str = "15s") -> str:
    """
    Query a Prometheus metric over a time range using PromQL. Returns time series data,
    each sample as [UTC time, value].

    Args:
        query: PromQL query string
        start_time: Start time (RFC3339 or unix timestamp)
        end_time: End time (RFC3339 or unix timestamp)
        step: Query resolution step width (default: 15s)
    """
    client = get_prom_client()
    if not client:
        return "Error: Could not connect to Prometheus. Please check infrastructure status."

    # The prometheus_api_client library expects datetime objects for
    # start_time / end_time and calls .timestamp() on them. LLMs pass
    # strings (RFC3339, "5m", unix epoch), so we coerce here.
    start_dt = _coerce_to_datetime(start_time)
    end_dt = _coerce_to_datetime(end_time)

    logger.info(
        f"Querying Prometheus range: {query} from {start_dt.isoformat()} "
        f"to {end_dt.isoformat()} (step={step})"
    )

    # Run in thread pool to avoid blocking
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(
            None,
            client.custom_query_range,
            query,
            start_dt,
            end_dt,
            step,
        )
        payload = _mark_no_data(_downsample_range_result(result), result)
        text = json.dumps(payload, separators=(",", ":"), default=str)
        # Last-resort safety net: even a capped series/points count can be
        # huge if label sets are verbose. Hard-cap the serialized size too.
        max_chars = 200_000
        if len(text) > max_chars:
            payload["result"] = payload["result"][: max(1, len(payload["result"]) // 2)]
            payload["series_truncated"] = True
            text = json.dumps(payload, separators=(",", ":"), default=str)[:max_chars]
        return text
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        body = ""
        try:
            body = getattr(e, "response", None).text[:300] if getattr(e, "response", None) else ""
        except Exception:
            body = ""
        logger.error(
            f"Error querying metric range (status={status}, body={body!r}): {e}"
        )
        if status and 400 <= status < 500:
            return (
                f"Error querying metric range: query rejected by Prometheus "
                f"(HTTP {status}). PromQL is likely malformed or label set is wrong. "
                f"query={query!r}; body={body[:200]!r}"
            )
        if status and status >= 500:
            return (
                f"Error querying metric range: Prometheus returned HTTP {status} "
                f"(server-side issue, NOT a metrics-pipeline failure). "
                f"query={query!r}; body={body[:200]!r}"
            )
        return f"Error querying metric range: {e}"


@mcp.tool()
async def get_golden_signals(service: str, namespace: str = None, time: str = None) -> str:
    """
    Get Golden Signals (Latency, Traffic, Errors, Saturation) for a service.

    Metric names are configurable via environment variables:
    - PROM_LATENCY_METRIC: histogram metric for latency (default: http_request_duration_seconds_bucket)
    - PROM_TRAFFIC_METRIC: counter metric for traffic (default: http_requests_total)
    - PROM_CPU_METRIC: per-container CPU-seconds counter (default: container_cpu_usage_seconds_total)
    - PROM_MEMORY_METRIC: per-container memory gauge (default: container_memory_working_set_bytes)
    - PROM_SERVICE_LABEL: label name for service filtering (default: service)

    Saturation is reported as readings, not a verdict: `cpu_cores`,
    `memory_bytes` and, where kube-state-metrics runs, the limits they are
    measured against. When the container metrics do not exist, the service's
    own process metrics are tried. `saturation.measured` is false when no
    usage series exists at all, which means saturation is unknown, not normal.
    A signal whose query matched nothing carries `no_data: true`.
    `scrape` is Prometheus's own `up` for the service: 0 means its metrics have
    stopped arriving and the other readings may be minutes old.

    Args:
        service: Service name to query
        namespace: Namespace (optional)
        time: RFC3339 or unix timestamp, a relative offset such as "10m",
            or "now". Always pass it: an investigation refuses a call without
            it. When reconstructing a past incident, pass its timestamp. The
            result carries `query_scope.evaluated_at` saying which instant you got.
    """
    client = get_prom_client()
    if not client:
        return "Error: Could not connect to Prometheus. Please check infrastructure status."

    logger.info(f"Getting Golden Signals for service: {service}")

    # Configurable metric names — adapt to any Prometheus deployment
    latency_metric = os.getenv("PROM_LATENCY_METRIC", "http_request_duration_seconds_bucket")
    traffic_metric = os.getenv("PROM_TRAFFIC_METRIC", "http_requests_total")
    cpu_metric = os.getenv("PROM_CPU_METRIC", "container_cpu_usage_seconds_total")
    memory_metric = os.getenv("PROM_MEMORY_METRIC", "container_memory_working_set_bytes")
    service_label = os.getenv("PROM_SERVICE_LABEL", "service")

    namespace_filter = f',namespace="{namespace}"' if namespace else ""

    # Build PromQL queries for Golden Signals. Saturation is not one of them:
    # `avg(<cpu-seconds counter>)` averaged a counter (a meaningless number when
    # it matched) and on a cluster without cAdvisor matched nothing, which the
    # agent then read as "saturation normal". It is measured below.
    #
    # Errors carry a fallback because a counter has no 5xx series until the
    # first 5xx: rehearsal 8 (2026-12-20) read a healthy service as "errors not
    # measured". Requests that were counted with a status, none of them 5xx,
    # are a measured zero. `status!=""` keeps the fallback honest: a metric
    # without that label cannot show a 5xx, so it still answers "no data".
    target = f'{service_label}="{service}"{namespace_filter}'
    queries = {
        "latency": f'histogram_quantile(0.99, rate({latency_metric}{{{service_label}="{service}"{namespace_filter}}}[5m]))',
        "traffic": f'sum(rate({traffic_metric}{{{service_label}="{service}"{namespace_filter}}}[5m]))',
        "errors": (
            f'sum(rate({traffic_metric}{{{target},status=~"5.."}}[5m]))'
            f' or 0 * sum(rate({traffic_metric}{{{target},status!=""}}[5m]))'
        ),
    }

    # Query all signals
    loop = asyncio.get_event_loop()
    results = {}
    time_params = None
    requested_dt = None
    coerce_error = None
    if time:
        try:
            requested_dt, coerce_error = _coerce_with_reason(time)
            time_params = {"time": str(int(requested_dt.timestamp()))}
        except Exception as coerce_err:
            coerce_error = f"could not parse time={time!r} ({coerce_err})"
            logger.warning(f"Could not coerce time={time!r}: {coerce_err}")
    first_sample: Any = None

    async def run(query: str) -> Any:
        if time_params:
            return await loop.run_in_executor(
                None, lambda: client.custom_query(query, params=time_params)
            )
        return await loop.run_in_executor(None, client.custom_query, query)

    for signal_name, query in queries.items():
        try:
            result = await run(query)
            if first_sample is None and _sample_timestamp(result) is not None:
                first_sample = result
            results[signal_name] = _mark_no_data(
                {"query": query, "value": _cap_vector_result(result)}, result
            )
        except Exception as e:
            logger.warning(f"Failed to query {signal_name}: {e}")
            results[signal_name] = {
                "query": query,
                "error": str(e),
            }

    async def first_answer(reading: str, candidates: List[str]) -> Dict[str, Any]:
        """The first candidate query that matches a series, or why none did."""
        nonlocal first_sample
        tried: List[str] = []
        entry: Dict[str, Any] = {}
        for query in candidates:
            try:
                result = await run(query)
            except Exception as e:
                logger.warning(f"Failed to query {reading}: {e}")
                entry = {"query": query, "error": str(e)}
                continue
            if isinstance(result, list) and result:
                if first_sample is None and _sample_timestamp(result) is not None:
                    first_sample = result
                entry = {"query": query, "value": _cap_vector_result(result)}
                break
            tried.append(query)
        if "value" not in entry:
            entry = _mark_no_data(dict(entry), [])
        if tried:
            entry["tried_without_data"] = tried
        return entry

    saturation: Dict[str, Any] = {}
    for reading, candidates in _saturation_candidates(
        service, namespace, cpu_metric, memory_metric
    ).items():
        saturation[reading] = await first_answer(f"saturation {reading}", candidates)
    measured = any(
        "value" in saturation.get(reading, {}) for reading in ("cpu_cores", "memory_bytes")
    )
    results["saturation"] = {
        "measured": measured,
        "note": SATURATION_MEASURED_NOTE if measured else SATURATION_UNMEASURED_NOTE,
        **saturation,
    }

    scrape = await first_answer("scrape", _scrape_candidates(service, namespace))
    if _reading_text(scrape) == "0":
        scrape["note"] = SCRAPE_DOWN_NOTE
    results["scrape"] = scrape

    results["query_scope"] = _evaluation_stamp(
        first_sample,
        time_argument=time,
        requested=requested_dt,
        coerce_error=coerce_error,
    )
    # First key, so a cut answer still carries every reading.
    results = {"summary": _golden_signals_summary(results), **results}
    return json.dumps(results, separators=(",", ":"), default=str)


MAX_ALERT_RULES = 5


def _format_duration(seconds: Any) -> str:
    """Prometheus's rule `duration` (seconds) as the `for:` it was written as."""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return str(seconds)
    if total <= 0:
        return "0s"
    for unit, size in (("h", 3600), ("m", 60)):
        if total % size == 0:
            return f"{total // size}{unit}"
    return f"{total}s"


def _alert_rules_named(payload: Any, alert_name: str) -> List[Dict[str, Any]]:
    """The alerting rules called `alert_name` in a /api/v1/rules answer."""
    groups = ((payload or {}).get("data") or {}).get("groups") or []
    found: List[Dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        for rule in group.get("rules") or []:
            if not isinstance(rule, dict) or rule.get("type", "alerting") != "alerting":
                continue
            if str(rule.get("name") or "") != alert_name:
                continue
            found.append(
                {
                    "group": group.get("name"),
                    "expr": rule.get("query"),
                    "for": _format_duration(rule.get("duration", 0)),
                    "labels": rule.get("labels") or {},
                    "annotations": rule.get("annotations") or {},
                    "health": rule.get("health"),
                    "state": rule.get("state"),
                }
            )
    return found[:MAX_ALERT_RULES]


@mcp.tool()
async def get_alert_rule(alert_name: str) -> str:
    """
    The alerting rule that raises `alert_name`: its PromQL expression, how
    long that expression must hold before the alert fires (`for`), and its
    labels, annotations and health.

    The rule's own comparison is the threshold that fired the alert. A
    runbook's thresholds say when to act or when a fix has worked; they are not
    the alert's, and the alert can fire well below them.
    """
    try:
        prometheus_url, http_get = _prometheus_get()
        if not prometheus_url:
            return json.dumps({"alert_name": alert_name, "rules": [], "error": "PROMETHEUS_URL not set"})

        loop = asyncio.get_event_loop()
        resp = await loop.run_in_executor(
            None,
            lambda: http_get(
                f"{prometheus_url}/api/v1/rules",
                params={"type": "alert"},
                timeout=10,
            ),
        )
        resp.raise_for_status()
        rules = _alert_rules_named(resp.json(), alert_name)
    except Exception as e:
        logger.warning(f"Alert rule lookup failed for {alert_name!r}: {e}")
        return json.dumps(
            {"alert_name": alert_name, "rules": [], "error": f"rule lookup failed: {e}"}
        )
    return json.dumps(
        {"alert_name": alert_name, "rules": rules, "found": len(rules)},
        separators=(",", ":"),
        default=str,
    )


@mcp.tool()
async def list_metric_names() -> str:
    """
    List every metric name currently exposed by this Prometheus (its live
    catalog), so a caller can validate a generated PromQL query against what
    this cluster actually has rather than a fixed guess.
    """
    client = get_prom_client()
    if not client:
        return json.dumps({"metric_names": [], "error": "Could not connect to Prometheus"})

    try:
        loop = asyncio.get_event_loop()
        names = await loop.run_in_executor(None, client.all_metrics)
        return json.dumps({"metric_names": sorted(names)})
    except Exception as e:
        logger.warning(f"Failed to list metric names: {e}")
        return json.dumps({"metric_names": [], "error": str(e)})


@mcp.tool()
async def validate_promql_syntax(query: str) -> str:
    """
    Validate a PromQL query's grammar using Prometheus's own parser
    (GET /api/v1/format_query), rather than a regex approximation. Returns
    {"valid": true} on success, or {"valid": false, "error": "..."} with
    Prometheus's own parse error otherwise.
    """
    try:
        prometheus_url, http_get = _prometheus_get()
        if not prometheus_url:
            return json.dumps({"valid": False, "error": "PROMETHEUS_URL not set"})

        loop = asyncio.get_event_loop()
        resp = await loop.run_in_executor(
            None,
            lambda: http_get(
                f"{prometheus_url}/api/v1/format_query",
                params={"query": query},
                timeout=10,
            ),
        )
        if resp.status_code == 200:
            return json.dumps({"valid": True})
        try:
            body = resp.json()
            error = body.get("error", resp.text)
        except ValueError:
            error = resp.text
        return json.dumps({"valid": False, "error": error})
    except Exception as e:
        logger.warning(f"PromQL syntax validation request failed: {e}")
        return json.dumps({"valid": False, "error": f"validation request failed: {e}"})


if __name__ == "__main__":
    logger.info("Starting FastMCP server execution...")
    
    # Try initial connection non-blocking intended, but get_prom_client is sync for now
    # We can try once at startup to warm up
    get_prom_client()
    
    from mcp_auth import run_authenticated_sse
    run_authenticated_sse(mcp, host=host, port=port)

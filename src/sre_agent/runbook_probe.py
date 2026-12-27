#!/usr/bin/env python3
"""Run the runbook's own PromQL before the specialist's first model turn.

Quoting the runbook's query to the model got it executed — and still lost the
incident. In the 2026-09-22 slow-query trial the metrics lane
ran the runbook's ``db_query_duration_seconds_bucket`` p90 *at the alert
timestamp*, because the brief said to query around the alert and never to
query "now". The harness stamps that alert at the instant the fault is
injected, so the five-minute rate window held only pre-fault traffic: 0.0221s
against a 1.0s threshold, which is the runbook's healthy branch. A live 2.1s
regression was escalated as "no action required"; the metric crossed the
threshold 35 seconds later.

Choosing the evaluation instant for a rate window is arithmetic, not
judgement, so it should not be a model's to get wrong. This module evaluates
the runbook's own expressions over ``[alert - lookback, now]`` and reports
first, peak and latest for each, before the lane spends a turn:

* the window covers the fault wherever the alert happens to be stamped;
* the expressions run exactly as the runbook wrote them, so no relabelling
  turns a matching series into an empty result;
* it costs no model call — extraction is text matching (``runbook_queries``)
  and the probe is a direct tool call.

A probe that fails, times out or returns nothing says so and never blocks the
lane: the model keeps every tool it had before.

Results come back from the tenant's own Prometheus, so the caller wraps them
as untrusted content before they reach a model.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from .prompt_guard import wrap_untrusted
from .runbook_queries import extract_promql

logger = logging.getLogger(__name__)

# Two queries answer "is the alerting signal actually over threshold?" for
# every runbook in the corpus; the rest of a runbook's PromQL belongs to
# branches the lane has not reached yet.
MAX_PROBED_QUERIES = 2
# Enough lead-in to show what the signal looked like before the fault.
PROBE_LOOKBACK = timedelta(minutes=5)
# namespace_scope caps an investigation read at 30 minutes; stay inside it.
MAX_PROBE_WINDOW = timedelta(minutes=28)
PROBE_STEP = "30s"
PROBE_TIMEOUT_SECONDS = 20.0
_MAX_SERIES = 3
_MAX_LABEL_CHARS = 120
_MAX_ERROR_CHARS = 200
_METRIC_RANGE_TOOL = "get_metric_range"
_GOLDEN_SIGNALS_TOOL = "get_golden_signals"
# The envelope sources these probes write and `probe_payload` reads back.
RUNBOOK_PROBE_SOURCE = "runbook_query_probe"
GOLDEN_SIGNALS_PROBE_SOURCE = "golden_signals_probe"
# A golden-signals answer without its one-line summary (an older server, or
# an error) is shown raw, up to this many characters.
_MAX_RAW_GOLDEN_CHARS = 600
# str -> content blocks -> str -> {"result": [...]} is four unwraps deep.
_MAX_UNWRAP_DEPTH = 6


def probe_window(
    alert_started_at: Optional[datetime], *, now: datetime
) -> Tuple[datetime, datetime]:
    """``[alert - 5m, now]``, clamped to the runtime's investigation cap.

    Ending at *now* is the whole point: an alert stamped at fault injection
    has no fault inside its own rate window. Starting before the alert keeps
    the healthy baseline visible, so "it changed" is readable from one probe.
    """
    end = now
    start = end - MAX_PROBE_WINDOW
    if alert_started_at is not None:
        candidate = alert_started_at - PROBE_LOOKBACK
        if candidate > start:
            start = candidate
    # Clock skew, or an alert stamped in the future, must not invert the range.
    if start >= end:
        start = end - PROBE_LOOKBACK
    return start, end


def _is_content_block(item: Any) -> bool:
    """A LangChain/MCP content block, not a Prometheus series.

    Both arrive as a list of dicts, so tell them apart by what a series
    always carries and a content block never does.
    """
    return (
        isinstance(item, dict)
        and isinstance(item.get("text"), str)
        and "values" not in item
        and "value" not in item
        and "metric" not in item
    )


def _content_block_text(payload: Any) -> Optional[str]:
    """The joined text of a content-block list, or None if it isn't one."""
    blocks = [payload] if isinstance(payload, dict) else payload
    if not isinstance(blocks, list) or not blocks:
        return None
    if not all(_is_content_block(item) for item in blocks):
        return None
    return "".join(item["text"] for item in blocks)


def _looks_like_series(item: Dict[str, Any]) -> bool:
    return "values" in item or "value" in item or "metric" in item


def _payload_series(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """Best-effort read of the metrics MCP payload as a list of series.

    The bound tool declares ``response_format="content_and_artifact"``, so
    ``ainvoke`` hands back LangChain content blocks -- a *list of dicts*,
    exactly the shape a series list has. Unwrap before parsing, or every
    block is read as a series with no samples and a live fault reports
    healthy.
    """
    payload: Any = raw
    for _ in range(_MAX_UNWRAP_DEPTH):
        # response_format="content_and_artifact" can also surface as a
        # (content, artifact) pair.
        if isinstance(payload, tuple) and payload:
            payload = payload[0]
            continue
        if isinstance(payload, str):
            text = payload.strip()
            if not text or text.lower().startswith("error"):
                return None
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                return None
            continue
        block_text = _content_block_text(payload)
        if block_text is not None:
            payload = block_text
            continue
        # The MCP server wraps the list as {"result": [...]}, and
        # Prometheus' own envelope ({"data": {"result": [...]}}) survives a
        # passthrough.
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            payload = payload["data"]
            continue
        if isinstance(payload, dict) and isinstance(payload.get("result"), list):
            payload = payload["result"]
            continue
        break

    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        return None
    series = [item for item in payload if isinstance(item, dict)]
    if series and not any(_looks_like_series(item) for item in series):
        # Whatever this is, it is not a series list. Calling it "no samples"
        # would report a live fault as healthy; surface the raw text so the
        # lane sees an unreadable answer for what it is.
        return None
    return series


def _epoch(stamp: Any) -> float:
    """A sample's time in epoch seconds. `get_metric_range` writes RFC3339;
    Prometheus itself, and older recorded results, write epoch seconds."""
    try:
        return float(stamp)
    except (TypeError, ValueError):
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()


def _points(series: Dict[str, Any]) -> List[Tuple[float, float]]:
    raw_points: Sequence[Any]
    if isinstance(series.get("values"), list):
        raw_points = series["values"]
    elif isinstance(series.get("value"), (list, tuple)):
        raw_points = [series["value"]]
    else:
        return []
    points: List[Tuple[float, float]] = []
    for item in raw_points:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            timestamp, value = _epoch(item[0]), float(item[1])
        except (TypeError, ValueError):
            continue
        # "NaN" and "+Inf" are real Prometheus answers and float() accepts
        # both; a single one of them would make the reported peak "nan".
        if not math.isfinite(value):
            continue
        points.append((timestamp, value))
    return points


def _clock(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%H:%M:%SZ")


def _labels(series: Dict[str, Any]) -> str:
    metric = series.get("metric")
    if not isinstance(metric, dict) or not metric:
        return "{}"
    rendered = ",".join(
        f'{key}="{value}"' for key, value in sorted(metric.items()) if key != "__name__"
    )
    if len(rendered) > _MAX_LABEL_CHARS:
        rendered = rendered[:_MAX_LABEL_CHARS] + "…"
    return "{" + rendered + "}"


def summarize_probe(raw: Any) -> str:
    """First, peak and latest per series — the shape a threshold is read from.

    A hundred raw samples per series would cost more context than the lane's
    whole brief and still leave the model to find the maximum. These three
    numbers answer "was it ever over the line, and is it over it now?".
    """
    series_list = _payload_series(raw)
    if series_list is None:
        text = str(raw or "").strip()
        if not text:
            return "no result returned"
        return text[:_MAX_ERROR_CHARS]
    if not series_list:
        return "no series returned (the query matched nothing over this window)"
    lines: List[str] = []
    for series in series_list[:_MAX_SERIES]:
        points = _points(series)
        if not points:
            lines.append(f"{_labels(series)}: no samples")
            continue
        peak_at, peak = max(points, key=lambda point: point[1])
        first_at, first = points[0]
        last_at, last = points[-1]
        lines.append(
            f"{_labels(series)}: first {first:.4g} at {_clock(first_at)}, "
            f"peak {peak:.4g} at {_clock(peak_at)}, "
            f"latest {last:.4g} at {_clock(last_at)} ({len(points)} samples)"
        )
    dropped = len(series_list) - len(lines)
    if dropped > 0:
        lines.append(f"({dropped} further series not shown)")
    return "\n".join(lines)


def metrics_probe_caller(
    tools: Optional[Sequence[Any]],
    *,
    required: str = _METRIC_RANGE_TOOL,
) -> Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]]:
    """An async caller over the lane's *already bound* metrics tools.

    Reusing the bound tool keeps the probe inside the same tenant scoping,
    argument gate and audit trail as any model-issued call, and opens no
    second MCP connection. None when the lane does not hold `required`.
    """
    by_name = {getattr(tool, "name", ""): tool for tool in tools or []}
    if required not in by_name:
        return None

    async def _call(tool_name: str, args: Dict[str, Any]) -> Any:
        tool = by_name.get(tool_name)
        if tool is None:
            raise RuntimeError(f"tool '{tool_name}' is not bound to this lane")
        invoke = getattr(tool, "ainvoke", None)
        if invoke is not None:
            return await invoke(args)
        return tool.invoke(args)

    return _call


def _alert_service_first(queries: Sequence[str], service: Optional[str]) -> List[str]:
    """Queries that select the alerting service first, otherwise in runbook order.

    A runbook shared by several services lists them in whatever order reads
    well. One runbook put the caller's error ratio before
    the alerting service's, so the two-query budget measured the provider and
    the caller, never the ratio the alert is about. E2E Run 5 (2026-09-30):
    with no measured ratio in front of it, every lane took the
    alert's claimed 11.8% at face value on a negative control that measured
    under 2%.
    """
    if not service:
        return list(queries)
    selector = f'"{service}"'
    return sorted(queries, key=lambda query: selector not in query)


async def probe_runbook_queries(
    runbook_text: str,
    *,
    tool_caller: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]],
    alert_started_at: Optional[datetime] = None,
    alert_service: Optional[str] = None,
    now: Optional[datetime] = None,
    limit: int = MAX_PROBED_QUERIES,
    timeout_seconds: float = PROBE_TIMEOUT_SECONDS,
) -> str:
    """Evaluate the runbook's own PromQL over the incident window.

    Returns a brief-ready block, or ``""`` when there is nothing to say —
    no runbook query, no metrics tool, or every probe failed.
    """
    if tool_caller is None:
        return ""
    queries = _alert_service_first(extract_promql(runbook_text), alert_service)[
        : max(0, int(limit))
    ]
    if not queries:
        return ""
    start, end = probe_window(alert_started_at, now=now or datetime.now(timezone.utc))
    results: List[str] = []
    measured = 0
    for query in queries:
        try:
            raw = await asyncio.wait_for(
                tool_caller(
                    _METRIC_RANGE_TOOL,
                    {
                        "query": query,
                        "start_time": start.isoformat(),
                        "end_time": end.isoformat(),
                        "step": PROBE_STEP,
                    },
                ),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            logger.warning("Runbook probe timed out after %.0fs: %s", timeout_seconds, query)
            results.append(f"{query}\n  probe timed out after {timeout_seconds:.0f}s")
            continue
        except Exception as exc:  # a probe is never allowed to fail the lane
            logger.warning("Runbook probe failed (%s): %s", type(exc).__name__, exc)
            detail = str(exc)[:_MAX_ERROR_CHARS]
            results.append(f"{query}\n  probe failed: {type(exc).__name__}: {detail}")
            continue
        measured += 1
        summary = summarize_probe(raw)
        indented = "\n".join(f"  {line}" for line in summary.splitlines())
        results.append(f"{query}\n{indented}")
    if not measured:
        # Every probe errored; the model still has the tools, and saying
        # "probe failed" is more honest than a silent omission.
        logger.info("Runbook probe produced no measurements for this lane")
    if not results:
        return ""
    payload = "\n".join(results)
    return "\n".join(
        [
            "Runbook queries already executed for you over "
            f"{start.isoformat(timespec='seconds')} → "
            f"{end.isoformat(timespec='seconds')} (UTC), verbatim, with the "
            "window covering the alert and everything since. Read the "
            "runbook's thresholds against THESE numbers. An instant query "
            "stamped at the alert time would evaluate a rate window that "
            "mostly precedes the fault and can read healthy while the "
            "incident is live, so do not re-run these at the alert "
            "timestamp; re-run one only to check a change you have made.",
            wrap_untrusted(
                RUNBOOK_PROBE_SOURCE, payload, max_len=len(payload) + 1
            ),
        ]
    )


def _decoded_tool_answer(raw: Any) -> Any:
    """A bound tool's answer without its LangChain/MCP wrapping.

    The decoded JSON value, or the stripped text when the answer is not JSON
    (the metrics server reports a failure as a plain "Error: ..." string).
    """
    payload: Any = raw
    for _ in range(_MAX_UNWRAP_DEPTH):
        if isinstance(payload, tuple) and payload:
            payload = payload[0]
            continue
        block_text = _content_block_text(payload)
        if block_text is not None:
            payload = block_text
            continue
        if isinstance(payload, str):
            text = payload.strip()
            try:
                decoded = json.loads(text)
            except (TypeError, ValueError):
                return text
            if isinstance(decoded, str):
                return decoded.strip()
            payload = decoded
            continue
        break
    return payload


# The other services' latency is read over this window: long enough to hold
# each service's own level from before the alert, inside the runtime's 30m cap.
OTHER_SERVICES_WINDOW = timedelta(minutes=20)
_OTHER_SERVICES_STEP = "60s"
_MAX_OTHER_SERVICES = 8
# The latency query get_golden_signals says it ran: quantile, histogram, label.
_LATENCY_QUERY = re.compile(
    r"histogram_quantile\(\s*([\d.]+)\s*,\s*rate\(\s*([A-Za-z_:][\w:]*)_bucket"
    r"\{\s*([A-Za-z_]\w*)\s*="
)


def _all_services_latency_query(raw: Any) -> Tuple[str, str]:
    """The overview's own latency query, asked of every service, and its label.

    Built from the query the tool ran, so the names are this cluster's. The
    quantile stays the overview's p99: on 2026-12-27 one request in twenty took
    two seconds and p95 did not move.
    """
    answer = _decoded_tool_answer(raw)
    latency = answer.get("latency") if isinstance(answer, dict) else None
    query = latency.get("query") if isinstance(latency, dict) else None
    found = _LATENCY_QUERY.search(query) if isinstance(query, str) else None
    if found is None:
        return "", ""
    quantile, histogram, label = found.groups()
    return (
        f"histogram_quantile({quantile}, sum by (le, {label}) "
        f'(rate({histogram}_bucket{{{label}=~".+"}}[5m])))'
    ), label


def _other_services_lines(raw: Any, service: str, label: str) -> List[str]:
    """Each other service's lowest, peak and latest latency, largest change first."""
    changed: List[Tuple[float, str]] = []
    unread: List[str] = []
    for series in _payload_series(raw) or []:
        metric = series.get("metric")
        name = str((metric if isinstance(metric, dict) else {}).get(label) or "")
        if not name or name == service:
            continue
        name = name[:_MAX_LABEL_CHARS]
        points = _points(series)
        if not points:
            unread.append(f"{name}: no requests measured")
            continue
        low_at, low = min(points, key=lambda point: point[1])
        peak_at, peak = max(points, key=lambda point: point[1])
        last_at, last = points[-1]
        changed.append(
            (
                peak - low,
                f"{name}: lowest {low:.4g} at {_clock(low_at)}, "
                f"peak {peak:.4g} at {_clock(peak_at)}, "
                f"latest {last:.4g} at {_clock(last_at)}",
            )
        )
    changed.sort(key=lambda item: item[0], reverse=True)
    lines = [text for _, text in changed[:_MAX_OTHER_SERVICES]]
    if len(changed) > _MAX_OTHER_SERVICES:
        lines.append(f"({len(changed) - _MAX_OTHER_SERVICES} more changed less than these)")
    return lines + unread[:_MAX_OTHER_SERVICES]


async def _probe_other_services(
    golden_answer: Any,
    service: str,
    *,
    tool_caller: Callable[[str, Dict[str, Any]], Awaitable[Any]],
    timeout_seconds: float,
) -> Tuple[str, bool]:
    """Every other service's latency beside the alerting one's.

    The specialist was asked to make this comparison and could not: it was
    told to take the query from the overview, and the overview's one line does
    not carry it (2026-12-27, incident c7eabbdb). Like the overview, it is a
    fixed cost, so the runtime makes it. Returns the lines and whether
    anything was read; ("", False) when there is no latency query to ask.
    """
    query, label = _all_services_latency_query(golden_answer)
    if not query:
        return "", False
    end = datetime.now(timezone.utc)
    start = end - OTHER_SERVICES_WINDOW
    lines: List[str] = []
    try:
        raw = await asyncio.wait_for(
            tool_caller(
                _METRIC_RANGE_TOOL,
                {
                    "query": query,
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                    "step": _OTHER_SERVICES_STEP,
                },
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        reason = f"timed out after {timeout_seconds:.0f}s"
    except Exception as exc:  # a probe is never allowed to fail the lane
        reason = f"{type(exc).__name__}: {str(exc)[:_MAX_ERROR_CHARS]}"
    else:
        lines = _other_services_lines(raw, service, label)
        answer = _decoded_tool_answer(raw)
        if isinstance(answer, dict) and answer.get("series_truncated"):
            returned = len(_payload_series(raw) or [])
            missing = int(answer.get("series_total") or returned) - returned
            lines.append(f"{missing} services were not returned and are not read")
        reason = (
            answer[:_MAX_ERROR_CHARS]
            if isinstance(answer, str) and answer
            else "no series for another service"
        )
    if not lines:
        logger.warning("Other services' latency was not read: %s", reason)
        return f"other services: not read ({reason})\n  query: {query}", False
    body = "\n".join(f"  {line}" for line in lines)
    return (
        "other services, the same latency in seconds from "
        f"{_clock(start.timestamp())} to {_clock(end.timestamp())}, largest change "
        f"first:\n{body}\n  query: {query}"
    ), True


def _golden_signals_reading(raw: Any) -> Tuple[str, bool]:
    """The tool's one-line summary and the instant it read, or why there is none.

    The full answer repeats every PromQL and label set and runs to a few
    thousand characters. Its first key is a summary of every reading, built
    so that a cut answer still carries them all, and that line plus the
    evaluated instant is what a threshold is read from. The flag says
    whether the tool answered with readings at all.
    """
    answer = _decoded_tool_answer(raw)
    if isinstance(answer, dict):
        summary = answer.get("summary")
        if isinstance(summary, str) and summary.strip():
            scope = answer.get("query_scope")
            scope = scope if isinstance(scope, dict) else {}
            lines = [summary.strip()]
            evaluated_at = scope.get("evaluated_at")
            if evaluated_at:
                source = scope.get("evaluated_at_source") or "source not stated"
                lines.append(f"evaluated at {evaluated_at} ({source})")
            warning = scope.get("warning")
            if isinstance(warning, str) and warning.strip():
                lines.append(f"warning: {warning.strip()[:_MAX_ERROR_CHARS]}")
            return "\n".join(lines), True
        text = json.dumps(answer, separators=(",", ":"), default=str)
    else:
        text = str(answer if answer is not None else "").strip()
    if not text:
        return "no result returned", False
    if len(text) > _MAX_RAW_GOLDEN_CHARS:
        text = text[:_MAX_RAW_GOLDEN_CHARS] + "…"
    return text, False


async def probe_golden_signals(
    service: Optional[str],
    *,
    tool_caller: Optional[Callable[[str, Dict[str, Any]], Awaitable[Any]]],
    timeout_seconds: float = PROBE_TIMEOUT_SECONDS,
) -> str:
    """Read the alerting service's golden signals before the lane's first turn.

    In rehearsal 6 (2026-12-19, incident 0cfa5abd) the metrics lane spent its
    first round on nine `get_metric_range` calls and never called
    `get_golden_signals`. The reviewing step then found latency and
    saturation never measured and paid for a second metrics round to read
    them. One overview call per lane is a fixed cost, so it is the runtime's
    to make, not a model's to remember.

    Read at "now", like the runbook probe's window end: the question is
    whether the service is degraded while the lane is looking. The other
    services' latency follows it, so a slowdown beside the fault is seen
    whether or not a model thinks to look. Returns a
    brief-ready block, or "" when there is no service or no tool to ask.
    """
    service = (service or "").strip()
    if tool_caller is None or not service:
        return ""
    call = f'get_golden_signals(service="{service}", time="now")'
    measured = False
    others, others_read = "", False
    try:
        raw = await asyncio.wait_for(
            tool_caller(_GOLDEN_SIGNALS_TOOL, {"service": service, "time": "now"}),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        logger.warning("Golden-signals probe timed out after %.0fs", timeout_seconds)
        reading = f"probe timed out after {timeout_seconds:.0f}s"
    except Exception as exc:  # a probe is never allowed to fail the lane
        logger.warning("Golden-signals probe failed (%s): %s", type(exc).__name__, exc)
        reading = f"probe failed: {type(exc).__name__}: {str(exc)[:_MAX_ERROR_CHARS]}"
    else:
        reading, measured = _golden_signals_reading(raw)
        if measured:
            others, others_read = await _probe_other_services(
                raw,
                service,
                tool_caller=tool_caller,
                timeout_seconds=timeout_seconds,
            )
    indented = "\n".join(f"  {line}" for line in reading.splitlines())
    payload = "\n".join(part for part in (f"{call}\n{indented}", others) if part)
    if measured:
        intro = (
            "get_golden_signals has already been called for you for the "
            "alerting service at the current time, so this overview cost "
            "you no turn: p99 latency, traffic, errors, and CPU and "
            "memory against their limits. Do not call it again for this "
            "service this round unless you need a different instant, such "
            "as the alert's start; spend your turns on the runbook's queries "
            "and on the signal that separates the competing explanations. "
            "Its latency comes from this cluster's one configured latency "
            "histogram, so for an alert raised on another metric it can read "
            "healthy while the incident is live, and the runbook's own "
            'queries outrank it. A reading of "no data" or "NOT MEASURED" '
            "measured nothing: report that signal as not measured, never as "
            "normal."
        )
        if others_read:
            intro += (
                " The comparison of all services' latency is already done, "
                "below it: do not run it again. Report each other service "
                "that rose well above its own lowest reading, with the values "
                "and the times, also when it looks harmless, and claim "
                "nothing about a service that is not listed."
            )
        elif others:
            intro += (
                " The comparison of all services' latency failed, below it: "
                "run its query once yourself, and if it fails again report "
                "the other services as not read, never as normal."
            )
    else:
        intro = (
            "The runtime called get_golden_signals for the alerting service "
            "before your first turn and got no readings back (below). You "
            "may call it once yourself. Until something measures them, "
            "report latency and saturation as not measured, never as normal."
        )
    return "\n".join(
        [
            intro,
            wrap_untrusted(
                GOLDEN_SIGNALS_PROBE_SOURCE, payload, max_len=len(payload) + 1
            ),
        ]
    )


def probe_payload(block: str, source: str = RUNBOOK_PROBE_SOURCE) -> str:
    """The measurement lines back out of a block built above.

    The probe runs before the lane's first turn and its numbers are the
    runtime's own arithmetic, not a model's claim. They were reaching the
    model only as prompt text, so when a lane produced nothing the
    measurement died with it -- on 2026-09-23 that discarded a p90 of
    2.023s against a 1.0s branch threshold, the one number the incident
    turned on. Callers use this to keep it.

    The envelope is ours and deterministic, so this reads it rather than
    guessing: one JSON object on its own line between the two markers. A
    lane can carry both probes' blocks, so every envelope is checked and
    the first one written by `source` is read.
    """
    if not block:
        return ""
    lines = block.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("<<UNTRUSTED_EVIDENCE_V1"):
            continue
        if index + 1 >= len(lines):
            return ""
        try:
            decoded = json.loads(lines[index + 1])
        except (ValueError, TypeError):
            continue
        if not isinstance(decoded, dict) or decoded.get("source") != source:
            continue
        content = decoded.get("content")
        return content.strip() if isinstance(content, str) else ""
    return ""

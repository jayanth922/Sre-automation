#!/usr/bin/env python3
"""
Real Loki MCP Server (Native FastMCP)

This MCP server directly queries Grafana Loki using the HTTP API.
Uses standard mcp.server.fastmcp implementation.
"""

import json
import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from mcp_runtime import EdgeMCP, READ_ONLY
from telemetry_target import saved_target

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

LOKI_QUERY_ENDPOINT = "/loki/api/v1/query_range"
LOKI_LABELS_ENDPOINT = "/loki/api/v1/labels"
LOKI_LABEL_VALUES_ENDPOINT = "/loki/api/v1/label/{name}/values"


def _loki_get(endpoint: str, *, params: dict, timeout: int) -> requests.Response:
    """GET one of the paths above, on the Loki this request's cluster saved.

    Raises when it saved none or one that cannot be used: logs from another
    system are worse than no logs.
    """
    target = saved_target("loki_url")
    return target.session.get(target.url + endpoint, params=params, timeout=timeout)


# Initialize FastMCP server
port = int(os.getenv("HTTP_PORT", "3000"))
host = os.getenv("HOST", "0.0.0.0")

mcp = EdgeMCP("Loki Logs", host=host, port=port)

MAX_MESSAGE_CHARS = 2000
MAX_RESPONSE_CHARS = 200_000
MAX_PATTERN_CHARS = 120


def _cap_logs(logs: list, total_count: int) -> dict:
    """Cap per-message length and total serialized size so a crash-looping
    pod spewing large repeated stack traces can't blow the LLM context."""
    capped = []
    message_truncated = False
    for entry in logs:
        msg = entry.get("message", "")
        if len(msg) > MAX_MESSAGE_CHARS:
            entry = {**entry, "message": msg[:MAX_MESSAGE_CHARS] + " …[truncated]"}
            message_truncated = True
        capped.append(entry)

    logs_truncated = False
    while True:
        payload = {
            "logs": capped,
            "count": total_count,
            "logs_returned": len(capped),
            "logs_truncated": logs_truncated,
            "message_truncated": message_truncated,
        }
        if len(json.dumps(payload, separators=(",", ":"))) <= MAX_RESPONSE_CHARS or len(capped) <= 1:
            return payload
        capped = capped[: max(1, len(capped) // 2)]
        logs_truncated = True


def _partial_result(fetched: int, limit: int, shown: int) -> dict:
    """Say so when a result holds only the newest matching lines.

    Loki answers newest first and stops at the limit. Unmarked, the oldest line
    of such an answer reads as the first occurrence and its length as a total:
    the 2026-12-19 rehearsal reported both as facts."""
    limit_reached = fetched >= limit
    result: dict = {"limit_reached": limit_reached}
    if limit_reached or shown < fetched:
        result["partial_result"] = (
            f"PARTIAL: this covers only the newest {shown} matching lines. Older "
            "matching lines were left out, so the oldest one here is NOT the "
            "first occurrence"
            + (
                f" and {fetched} is the limit, NOT a total."
                if limit_reached
                else f" ({fetched} lines matched in all)."
            )
            + " The first matching line in the window is `first_match_in_window`."
        )
    return result


def _iso_ns(ns: int) -> str:
    """A Loki nanosecond stamp as RFC3339 to the millisecond, in UTC."""
    seconds, rest = divmod(int(ns), 1_000_000_000)
    moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{rest // 1_000_000:03d}Z"


# An onset is read off this field, so each way of having none says which it is.
_METRIC_HAS_NO_FIRST_MATCH = {
    "first_match_in_window": None,
    "first_match_note": (
        "UNKNOWN: this is a metric query, so its rows are samples and not log "
        "lines. Query the lines themselves to learn when they began."
    ),
}


def _filters_lines(logql: str) -> bool:
    """Whether anything after the stream selector can drop a line. Every line
    or label filter needs one of these signs; `| json` alone drops nothing."""
    selector = _split_selector(logql)
    pipeline = logql[logql.find(selector) + len(selector) :]
    return any(sign in pipeline for sign in "=~<>")


def _first_match(
    logql: str,
    logs: list,
    limit_reached: bool,
    start_ns: int,
    end_ns: int,
    pattern_re: Optional[re.Pattern] = None,
) -> dict:
    """When this call's first matching line in its window was logged: matching
    the query and, when the caller searches for a pattern, the pattern too.

    The answer is newest first, so once it stops at its limit its oldest line
    is only where the cut fell. Two rehearsals (2026-12-19) still reported that
    line as when errors began, with the PARTIAL notice in hand. A notice asks
    the reader to run a second query; this runs it, so the onset arrives as a
    field instead of as an inference. A first match at the window's own start
    says nothing about onset either: the window may have opened mid-incident.

    Two more took the first line of any kind for the first error, because the
    pattern was not part of the search. It is now, and a call that filters
    nothing says that its first line is just a line.

    The line's own text goes with its time. A pattern with several alternatives
    matched a config change, and its time was reported as the first slow query.
    """
    if not logs:
        return {}
    searched_from = _iso_ns(start_ns)
    in_hand = [
        (int(entry["timestamp"]), entry["message"])
        for entry in logs
        if pattern_re is None or pattern_re.search(entry["message"])
    ]
    found = in_hand
    if limit_reached:
        lookup = logql
        if pattern_re is not None:
            # LogQL quotes a string as JSON does. (?i): the search ignores case.
            lookup += " |~ " + json.dumps("(?i)" + pattern_re.pattern, ensure_ascii=False)
        found = _edge_lines(lookup, start_ns, end_ns, "forward")
        # Loki may refuse a pattern that Python accepts, or read it differently.
        # A lookup that misses a line already in hand has not found the first.
        if found is None or (
            in_hand and min(found, default=(end_ns, ""))[0] > min(in_hand)[0]
        ):
            return {
                "first_match_in_window": None,
                "searched_from": searched_from,
                "first_match_note": (
                    "UNKNOWN: the oldest-first lookup failed, so when matching "
                    "lines began is not known. The oldest line shown is NOT the "
                    "first."
                ),
            }
    what = "line matched" + (
        f" the pattern `{_clip(pattern_re.pattern)}`" if pattern_re is not None else ""
    )
    if not found:
        return {
            "first_match_in_window": None,
            "searched_from": searched_from,
            "first_match_note": (
                f"NONE: no {what} from {searched_from} to {_iso_ns(end_ns)}."
            ),
        }
    first_ns, first_line = min(found)
    first = _iso_ns(first_ns)
    if first_ns - start_ns <= _COVERAGE_SLACK_NS:
        note = (
            f"The first match ({first}) is within a minute of the window start "
            f"({searched_from}), so matching lines may have begun before it. "
            "Query a window that starts earlier before naming an onset."
        )
    else:
        note = (
            f"No {what} from {searched_from} until {first}: this is the "
            "first matching line in the window."
        )
    if pattern_re is None and not _filters_lines(logql):
        note += (
            " The query filters nothing, so this is the first line of ANY kind, "
            "NOT the first error."
        )
    return {
        "first_match_in_window": first,
        "first_match_line": _clip(_log_text(first_line)),
        "searched_from": searched_from,
        "first_match_note": note,
    }


def _log_text(message: str) -> str:
    """The application's own text, out of the container runtime's and the
    service's JSON envelopes, so lines group by what they say and not by time."""
    text = message
    for key in ("log", "message"):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            break
        if not isinstance(parsed, dict) or not isinstance(parsed.get(key), str):
            break
        text = parsed[key].strip()
    return text


# An address, or a token of 6+ characters holding a digit: an order id, a pod
# hash. A status code or a version is shorter and stays readable.
_ID_RE = re.compile(r"\d+(?:\.\d+){3}(?::\d+)?|\b(?=[\w-]*\d)[\w-]{6,}")


def _clip(text: str) -> str:
    """Shorten a group key visibly: an unmarked cut invites a guessed ending."""
    if len(text) <= MAX_PATTERN_CHARS:
        return text
    return text[:MAX_PATTERN_CHARS] + "…[cut]"


_MATCHER_RE = re.compile(r'(\w+)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')


def _split_selector(logql: str) -> str:
    """Return the bare stream selector - the outermost {...} - dropping every
    pipeline stage after it. Returns "" if there is no parsable selector."""
    start = logql.find("{")
    if start == -1:
        return ""
    in_quotes = False
    escaped = False
    for idx in range(start, len(logql)):
        char = logql[idx]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            in_quotes = not in_quotes
        elif char == "}" and not in_quotes:
            return logql[start : idx + 1]
    return ""


def _get_json(url: str, params: dict) -> Optional[dict]:
    """Best-effort GET. Returns None on any transport or decode failure so the
    caller reports "could not tell" rather than inventing a verdict."""
    try:
        response = _loki_get(url, params=params, timeout=10)
        response.raise_for_status()
        return response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None


_COVERAGE_LOOKBACK_NS = int(24 * 3600 * 1e9)
_COVERAGE_SLACK_NS = int(60 * 1e9)


def _edge_lines(
    selector: str, start_ns: int, end_ns: int, direction: str
) -> Optional[list[tuple[int, str]]]:
    """When one line matching `selector` was logged, and its text: the first in
    the range going forward, the last going backward. Empty if no line matches,
    None if Loki gave no answer."""
    payload = _get_json(
        LOKI_QUERY_ENDPOINT,
        {
            "start": start_ns,
            "end": end_ns,
            "query": selector,
            "limit": 1,
            "direction": direction,
        },
    )
    if not payload or payload.get("status") != "success":
        return None
    return [
        (int(value[0]), str(value[1]) if len(value) > 1 else "")
        for stream in (payload.get("data") or {}).get("result") or []
        for value in stream.get("values") or []
    ]


def _one_line_time(selector: str, start_ns: int, end_ns: int, direction: str) -> Optional[int]:
    """`_edge_lines` for a caller to whom no line and no answer are the same."""
    lines = _edge_lines(selector, start_ns, end_ns, direction)
    return min(lines)[0] if lines else None


def _collection_gap(selector: str, start_ns: int, end_ns: int) -> Optional[str]:
    """What Loki cannot vouch for in this window, or None if it covers it.

    An empty window is silence only if the log store was already collecting. A
    line from before the window shows that it was. Without one, the window may
    predate collection: a store rebuilt an hour ago answers for yesterday with
    the same zero lines as a service that said nothing.
    """
    if _one_line_time(selector, start_ns - _COVERAGE_LOOKBACK_NS, start_ns, "backward"):
        return None
    now_ns = int(datetime.now(timezone.utc).timestamp() * 1e9)
    oldest = _one_line_time(selector, start_ns, max(now_ns, end_ns), "forward")
    if oldest is None:
        return f"Loki holds no line for {selector} from the 24 hours before this window or since."
    if oldest <= start_ns + _COVERAGE_SLACK_NS:
        return None
    since = datetime.fromtimestamp(oldest / 1e9, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return (
        f"The oldest line Loki holds for {selector} is from {since}, after this "
        "window starts. Anything logged before that was not collected or is gone."
    )


def _diagnose_empty_result(logql: str, start_ns: int, end_ns: int) -> dict:
    """Decide *why* a query came back empty, so the caller never has to guess.

    An empty Loki result means one of two opposite things: the query was broken
    (a label name or value that does not exist can never match a stream), or the
    query was sound and nothing was logged. Only the second is evidence. This
    probes Loki's own label index to say which one happened, and phrases the
    broken case so it cannot be read as silence.
    """
    selector = _split_selector(logql)
    if not selector:
        return {
            "selector_valid": None,
            "empty_result_reason": "unparsed_selector",
            "warning": (
                "Query returned no lines and its stream selector could not be "
                "parsed, so it is unknown whether the query was even valid. Do "
                "NOT treat this as evidence that the service was quiet."
            ),
        }

    window = {"start": start_ns, "end": end_ns}

    # If the query carries filters, ask whether the selector *alone* matches
    # anything. If it does, the filters did the excluding and the emptiness is
    # a real observation about the logs.
    if selector != logql.strip():
        probe = _get_json(
            LOKI_QUERY_ENDPOINT, {**window, "query": selector, "limit": 1}
        )
        if probe and probe.get("data", {}).get("result"):
            gap = _collection_gap(selector, start_ns, end_ns)
            if gap:
                return {
                    "selector_valid": True,
                    "empty_result_reason": "window_partly_uncollected",
                    "warning": (
                        f"No line matched, but this window is only partly covered. "
                        f"{gap} Do NOT treat this as evidence about the time "
                        "before that."
                    ),
                }
            return {
                "selector_valid": True,
                "empty_result_reason": "filters_excluded_all_lines",
                "note": (
                    f"The stream selector {selector} does match live streams in "
                    "this window; the filters after it excluded every line. This "
                    "IS genuine evidence that no matching line was logged."
                ),
            }

    # Nothing matched even the bare selector. Ask Loki whether that is because
    # the selector is wrong or because the streams are genuinely silent.
    labels_payload = _get_json(LOKI_LABELS_ENDPOINT, window)
    known_labels = (labels_payload or {}).get("data")
    if not known_labels:
        return {
            "selector_valid": None,
            "empty_result_reason": "label_probe_unavailable",
            "warning": (
                "Query matched zero streams, and Loki's label index could not be "
                "read to say why. Do NOT treat this as evidence of silence; "
                "verify the selector or retry before drawing any conclusion."
            ),
        }

    matchers = _MATCHER_RE.findall(selector)
    available = ", ".join(sorted(known_labels))

    for name, _operator, _value in matchers:
        if name not in known_labels:
            return {
                "selector_valid": False,
                "empty_result_reason": "unknown_label",
                "invalid_label": name,
                "available_labels": sorted(known_labels),
                "warning": (
                    f"INVALID QUERY, NOT EVIDENCE: label '{name}' does not exist "
                    f"in Loki for this window, so {selector} can never match a "
                    "stream no matter what the service logged. This result is "
                    "NOT evidence that the service was quiet. Available labels: "
                    f"{available}. Re-run with a valid label before drawing any "
                    "conclusion from the logs."
                ),
            }

    for name, operator, value in matchers:
        if operator != "=":
            continue  # only exact matches are checkable against the value index
        values_payload = _get_json(
            LOKI_LABEL_VALUES_ENDPOINT.format(name=name), window
        )
        known_values = (values_payload or {}).get("data")
        if known_values and value not in known_values:
            shown = ", ".join(sorted(known_values)[:20])
            return {
                "selector_valid": False,
                "empty_result_reason": "unknown_label_value",
                "invalid_label": name,
                "invalid_value": value,
                "available_values": sorted(known_values)[:50],
                "warning": (
                    f"INVALID QUERY, NOT EVIDENCE: label '{name}' has no value "
                    f"'{value}' in this window, so {selector} can never match a "
                    "stream no matter what the service logged. This result is "
                    f"NOT evidence that the service was quiet. Values for "
                    f"'{name}': {shown}. Re-run with a valid value before "
                    "drawing any conclusion from the logs."
                ),
            }

    gap = _collection_gap(selector, start_ns, end_ns)
    if gap:
        return {
            "selector_valid": True,
            "empty_result_reason": "window_not_collected",
            "warning": (
                f"No line matched, and this window may predate log collection. "
                f"{gap} Do NOT treat this as evidence that the service was quiet."
            ),
        }

    return {
        "selector_valid": True,
        "empty_result_reason": "no_lines_in_window",
        "note": (
            f"Every label in {selector} exists in Loki for this window and no "
            "line was logged against it. This IS genuine evidence of silence."
        ),
    }


def _parse_time(time_str: Optional[str]) -> int:
    """
    Parse time string to nanoseconds since epoch.
    
    Supports:
    - RFC3339: "2024-01-01T00:00:00Z"
    - Relative: "1h", "30m", "2h30m"
    - Unix timestamp: "1704067200"
    """
    if not time_str:
        return int(datetime.now(timezone.utc).timestamp() * 1e9)

    # Try relative time (e.g., "1h", "30m")
    if time_str.endswith("h") or time_str.endswith("m") or time_str.endswith("s"):
        try:
            now = datetime.now(timezone.utc)
            if time_str.endswith("h"):
                hours = int(time_str[:-1])
                delta = timedelta(hours=hours)
            elif time_str.endswith("m"):
                minutes = int(time_str[:-1])
                delta = timedelta(minutes=minutes)
            elif time_str.endswith("s"):
                seconds = int(time_str[:-1])
                delta = timedelta(seconds=seconds)
            else:
                delta = timedelta(0)
            
            target_time = now - delta
            return int(target_time.timestamp() * 1e9)
        except ValueError:
            pass

    # Try RFC3339
    try:
        dt = datetime.fromisoformat(time_str.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1e9)
    except ValueError:
        pass

    # Try Unix timestamp
    try:
        ts = float(time_str)
        return int(ts * 1e9)
    except ValueError:
        pass

    # Default to now
    return int(datetime.now(timezone.utc).timestamp() * 1e9)


def _fetch_logs(
    logql: str,
    limit: int,
    start_time: Optional[str],
    end_time: Optional[str],
    pattern_re: Optional[re.Pattern] = None,
) -> dict:
    """Run one query and return every line it fetched, newest first, uncapped.
    `pattern_re` drops no line: it is what `first_match` looks for."""
    end_ns = _parse_time(end_time) if end_time else int(
        datetime.now(timezone.utc).timestamp() * 1e9
    )
    start_ns = _parse_time(start_time) if start_time else end_ns - int(
        1 * 3600 * 1e9
    )  # Default: last 1 hour

    bounded_limit = min(max(limit, 1), 1000)
    response = _loki_get(
        LOKI_QUERY_ENDPOINT,
        params={
            "query": logql,
            "start": start_ns,
            "end": end_ns,
            "limit": bounded_limit,
        },
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()

    logs = []
    streams_matched = 0
    is_metric = False
    if data.get("status") == "success" and "data" in data:
        result = data["data"].get("result", [])
        streams_matched = len(result)
        is_metric = data["data"].get("resultType") == "matrix"
        for stream in result:
            for value in stream.get("values", []):
                # value is [timestamp_ns, log_line]
                logs.append({
                    "timestamp": value[0],
                    "labels": stream.get("stream", {}),
                    "message": value[1],
                })
    # Loki orders lines within a stream only. Across a rollout there are two, and
    # a cap on the joined list would drop one pod's lines instead of the oldest.
    logs.sort(key=lambda entry: int(entry["timestamp"]), reverse=True)

    # An empty result is ambiguous: a selector naming a label that does not
    # exist returns exactly what a genuinely quiet service returns. Left
    # undistinguished, a typo reads as positive evidence of silence - which
    # is how trial 6's logs lane concluded the service was quiet from five
    # queries that could never have matched. Decide which case this is.
    kept = logs[:bounded_limit]
    if is_metric:
        # Its samples carry unix seconds: as nanoseconds they date to 1970.
        first_match = dict(_METRIC_HAS_NO_FIRST_MATCH) if kept else {}
    else:
        first_match = _first_match(
            logql, kept, len(kept) >= bounded_limit, start_ns, end_ns, pattern_re
        )
    return {
        "logs": kept,
        "limit": bounded_limit,
        "streams_matched": streams_matched,
        "diagnosis": {} if logs else _diagnose_empty_result(logql, start_ns, end_ns),
        "first_match": first_match,
    }


# Labels log collectors commonly name a service with, tried in this order.
_SERVICE_LABELS = (
    "service", "service_name", "app", "app_kubernetes_io_name", "job", "container",
)
# Labels whose value is never a service, even when it spells the same.
_NOT_SERVICE_LABELS = frozenset({"namespace", "filename", "level", "stream", "pod"})


def _service_label(name: str, start_time: Optional[str], end_time: Optional[str]) -> str:
    """The label under which this cluster's Loki knows the service `name`.

    When none holds it, the first usual label that exists: the empty result then
    lists the values that label does have, instead of an unknown label.
    """
    window: dict = {"start": _parse_time(start_time)} if start_time else {}
    if end_time:
        window["end"] = _parse_time(end_time)
    known = (_get_json(LOKI_LABELS_ENDPOINT, window) or {}).get("data") or []
    usual = [label for label in _SERVICE_LABELS if label in known]
    others = sorted(set(known) - set(usual) - _NOT_SERVICE_LABELS)
    for label in usual + others[:10]:
        values = _get_json(LOKI_LABEL_VALUES_ENDPOINT.format(name=label), window)
        if name in ((values or {}).get("data") or []):
            return label
    return usual[0] if usual else "service"


@mcp.tool(annotations=READ_ONLY)
def query_logs(
    logql: str,
    limit: int = 100,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> str:
    """
    Query logs from Loki using LogQL syntax.
    
    Args:
        logql: LogQL query string. Streams are selected by label, and the
            label that holds the service name differs between clusters: use
            the one in the `query` that get_error_logs returned, e.g.
            '{service="<service>"} |= "error"'. A selector naming a label
            that does not exist matches nothing and proves nothing; the
            result then lists the labels that do.
        limit: Maximum number of log lines (1-1000)
        start_time: Start time (RFC3339, relative like '1h', or unix timestamp)
        end_time: End time (RFC3339, relative, or unix timestamp)
    
    Returns:
        JSON string with query results, newest lines first. `partial_result` is
        present when older matching lines were left out. `first_match_in_window`
        is when the first matching line in the window was logged, found by an
        oldest-first lookup when the result was cut: take an onset from it, never
        from the oldest line shown, and only when the query selects the errors.
        `first_match_line` is that line: check that it is the event you mean.
    """
    logger.info(f"Querying Loki: {logql}")

    try:
        fetched = _fetch_logs(logql, limit, start_time, end_time)
        logs = fetched["logs"]
        capped = _cap_logs(logs, len(logs))
        result = {
            "query": logql,
            "streams_matched": fetched["streams_matched"],
            # Before the lines: a reader that cuts a long answer cuts its end.
            **_partial_result(len(logs), fetched["limit"], capped["logs_returned"]),
            **fetched["first_match"],
            **capped,
            **fetched["diagnosis"],
        }
        return json.dumps(result, separators=(",", ":"))

    except requests.exceptions.RequestException as e:
        logger.error(f"Loki API error: {e}")
        return json.dumps({"error": f"Loki query failed: {str(e)}"})


@mcp.tool(annotations=READ_ONLY)
def get_error_logs(
    app: Optional[str] = None,
    namespace: Optional[str] = None,
    level: str = "error",
    limit: int = 100,
    since: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> str:
    """
    Get error logs filtered by application, namespace, and log level.
    
    Args:
        app: Service name; matched against whichever label holds it here. The
            returned `query` shows that label
        namespace: Namespace filter
        level: Log level (error, warn, fatal)
        limit: Maximum number of log lines (1-1000)
        since: Relative start time for legacy callers (e.g., '30m')
        start_time: Explicit incident-window start (preferred)
        end_time: Explicit incident-window end (preferred)
    
    Returns:
        JSON string with error logs
    """
    logger.info(f"Getting error logs: app={app}, namespace={namespace}, level={level}")

    start_time = start_time or since or "1h"

    # Build LogQL query
    label_filters = []
    if app:
        label = _service_label(app, start_time, end_time)
        label_filters.append(f"{label}={json.dumps(app)}")
    if namespace:
        label_filters.append(f'namespace="{namespace}"')

    label_query = "{" + ",".join(label_filters) + "}" if label_filters else "{}"
    
    # Add level filter
    # Any letter case, as a whole word: `error_rate` is not an error line.
    word = {"warn": "warn(ing)?"}.get(level.lower(), re.escape(level)) if level else ""
    level_filter = "|~ " + json.dumps(rf"(?i)\b{word}\b") if word else ""
    
    logql_query = f'{label_query} {level_filter}'

    # Use query_logs with since parameter
    return query_logs(
        logql=logql_query,
        limit=limit,
        start_time=start_time,
        end_time=end_time,
    )


@mcp.tool(annotations=READ_ONLY)
def analyze_log_patterns(
    logql: str,
    pattern: Optional[str] = None,
    limit: int = 1000,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> str:
    """
    Analyze log patterns by querying logs and searching for regex patterns.
    
    Args:
        logql: LogQL query string
        pattern: Regex pattern to search for
        limit: Maximum number of log lines to analyze (1-1000)
        start_time: Explicit incident-window start
        end_time: Explicit incident-window end
    
    Returns:
        JSON string with pattern analysis results. `match_counts` counts what the
        pattern matched (its first group, if any) over every line analyzed;
        `sample_matches` is at most 10 of them. In `top_patterns`, `#` stands for
        an id or address. `partial_result` is present when older lines were left
        out; `first_match_in_window` is when the first line in the window that
        matches both the query and the pattern was logged, whether or not the
        result was cut. `first_match_line` is that line: a pattern with several
        alternatives may have matched another event than the one you mean.
    """
    logger.info(f"Analyzing log patterns: {logql}")
    pattern_re = re.compile(pattern, re.IGNORECASE) if pattern else None

    # Count every fetched line. Going through query_logs counted what was left
    # after its response-size cap, which halves the list until it fits: in the
    # 2026-12-19 rehearsal five 1000-line queries came back as total_logs=250
    # with nothing to say so.
    try:
        fetched = _fetch_logs(logql, limit, start_time or "1h", end_time, pattern_re)
    except requests.exceptions.RequestException as e:
        logger.error(f"Loki API error: {e}")
        return json.dumps({"error": f"Loki query failed: {str(e)}"})
    logs = fetched["logs"]

    # What the pattern matched, counted over every line: its first group when it
    # has one. Ten samples cannot show that a value is absent; this can.
    matched = []
    match_counts: Counter = Counter()
    if pattern_re is not None:
        for log in logs:
            found = pattern_re.search(log["message"])
            if found:
                matched.append(log)
                match_counts[_clip((found.group(1) if found.re.groups else None) or found.group(0))] += 1

    message_counts = Counter(
        _clip(_ID_RE.sub("#", _log_text(log["message"]))) for log in logs
    )

    result = {
        "query": logql,
        "pattern": pattern,
        "total_logs": len(logs),
        **_partial_result(len(logs), fetched["limit"], len(logs)),
        **fetched["first_match"],
        "pattern_matches": len(matched),
        "match_counts": [
            {"match": text, "count": count} for text, count in match_counts.most_common(20)
        ],
        "distinct_matches": len(match_counts),
        "top_patterns": [
            {"message": text, "count": count} for text, count in message_counts.most_common(10)
        ],
        "sample_matches": _cap_logs(matched[:10], len(matched))["logs"],
        "streams_matched": fetched["streams_matched"],
        # An empty result carries its verdict: without it a selector that matched
        # nothing arrives as a bare total_logs=0 and reads as silence.
        **fetched["diagnosis"],
    }

    return json.dumps(result, separators=(",", ":"))


if __name__ == "__main__":
    logger.info(f"Starting Loki MCP Server on {host}:{port}")
    from mcp_auth import run_authenticated
    run_authenticated(mcp, host=host, port=port)

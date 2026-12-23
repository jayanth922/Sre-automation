#!/usr/bin/env python3
"""
Natural-language → verified metric query (project #3: Slack + AI / PromptQL).

PromptQL's core idea is that an NL question is turned into a *plan* that generates
a query in a constrained language, which is then **verified** and executed
deterministically — so you get reliable answers instead of NL-to-SQL
hallucination. This module applies that to the SRE agent: an on-call engineer
(in chat) asks "what's the checkout error rate over the last hour?" and gets a
validated PromQL query executed against the Prometheus MCP.

Pipeline (the "plan"):
    parse intent → generate PromQL → **validate** (allow-listed metrics/functions,
    bounded window, balanced syntax) → execute (only if valid).

Deterministic templates cover the common intents (error rate, error count,
latency, database latency, traffic, saturation, payment failures, dependency
status) so the core is reliable and fully testable; an LLM fallback can be
layered on for out-of-pattern questions. Chat transport (Slack/Buzz) is a thin
outer layer — see ``docs/operations/slack-incident-threads.md``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Allow-listed metrics (common app service metrics) and PromQL functions.
_ALLOWED_METRICS = {
    "http_requests_total", "http_errors_total", "http_request_duration_seconds_bucket",
    "payment_failures_total", "payment_provider_up", "process_memory_bytes_simulated",
    "db_query_duration_seconds_bucket",
}
_ALLOWED_FUNCS = {
    "rate", "sum", "avg", "max", "min", "histogram_quantile", "by", "without",
    "increase",
    # clamp_min guards a ratio against a zero denominator. Every error-ratio
    # recovery probe in the v2 benchmark uses it, so without it the agent
    # cannot run the very query its runbook tells it to run to confirm
    # recovery — it would have to improvise a different one.
    "clamp_min", "clamp_max",
}

_KNOWN_SERVICES = {
    "checkout": "checkout-service", "checkout-service": "checkout-service",
    "inventory": "inventory-service", "inventory-service": "inventory-service",
    "payment": "payment-service", "payment-service": "payment-service",
    "gateway": "api-gateway", "api-gateway": "api-gateway", "api gateway": "api-gateway",
}

_MAX_WINDOW_HOURS = 24


@dataclass
class QueryIntent:
    metric_kind: str            # error_rate | error_count | latency | db_latency | traffic
                                 # | saturation | payment_failures | dependency_status
    service: Optional[str]
    window: str = "5m"
    quantile: float = 0.95


@dataclass
class QueryPlan:
    question: str
    steps: List[str]
    intent: Optional[QueryIntent]
    promql: str
    valid: bool
    reason: str = ""
    generated_by: str = "template"  # "template" | "llm"
    # Set by plan_for_profile: the answer's unit, and the service it is scoped
    # to (None = the whole cluster), so the console can say what it answered.
    unit: Optional[str] = None
    service: Optional[str] = None
    # Also set by plan_for_profile, so the console can state what was read
    # rather than leave a misread question to look like an answer.
    kind: Optional[str] = None
    window: Optional[str] = None
    by_service: bool = False
    note: str = ""
    # The same measure as a five-minute reading, to draw how it moved.
    history: str = ""


@dataclass
class NLQueryResult:
    question: str
    plan: QueryPlan
    executed: bool = False
    data: Any = None
    error: str = ""


# ── Intent parsing ───────────────────────────────────────────────────────────
def _parse_service(q: str) -> Optional[str]:
    for key, svc in _KNOWN_SERVICES.items():
        if key in q:
            return svc
    return None


def _parse_window(q: str) -> str:
    m = re.search(r"last\s+(\d+)\s*(second|sec|minute|min|hour|hr|day)s?", q)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        code = {"second": "s", "sec": "s", "minute": "m", "min": "m",
                "hour": "h", "hr": "h", "day": "d"}[unit]
        return f"{n}{code}"
    if "hour" in q or "hr" in q:
        return "1h"
    if "day" in q:
        return "1d"
    return "5m"


def _parse_quantile(q: str) -> float:
    if "p99" in q or "99th" in q:
        return 0.99
    if "median" in q or "p50" in q or "50th" in q:
        return 0.50
    return 0.95


def parse_intent(question: str) -> Optional[QueryIntent]:
    q = " ".join(question.lower().split())
    q_words = q.split()
    service = _parse_service(q)
    window = _parse_window(q)
    quantile = _parse_quantile(q)

    if "payment" in q and ("fail" in q or "failure" in q):
        return QueryIntent("payment_failures", service, window, quantile)
    if "payment" in q and any(w in q for w in ("up", "down", "outage", "healthy", "status", "available")):
        return QueryIntent("dependency_status", service, window, quantile)
    if q.startswith("how many") and any(w in q for w in ("error", "failure", "failing")):
        return QueryIntent("error_count", service, window, quantile)
    if any(w in q for w in ("error rate", "error", "5xx", "failing", "failure")):
        return QueryIntent("error_rate", service, window, quantile)
    if ("database" in q or "db" in q_words) and any(
        w in q for w in ("latency", "slow", "duration", "query time")
    ):
        return QueryIntent("db_latency", service, window, quantile)
    if any(w in q for w in ("latency", "slow", "response time", "p95", "p99", "duration")):
        return QueryIntent("latency", service, window, quantile)
    if any(w in q for w in ("traffic", "throughput", "rps", "request rate", "requests per")):
        return QueryIntent("traffic", service, window, quantile)
    if any(w in q for w in ("memory", "saturation", "cpu", "resource")):
        return QueryIntent("saturation", service, window, quantile)
    return None


# ── PromQL generation ────────────────────────────────────────────────────────
def _sel(service: Optional[str], base: str = "") -> str:
    if service:
        inner = f'service="{service}"' + (f",{base}" if base else "")
        return "{" + inner + "}"
    return "{" + base + "}" if base else ""


def build_promql(intent: QueryIntent) -> str:
    s, w = intent.service, intent.window
    if intent.metric_kind == "error_rate":
        # An error counter has no series until its first error, so without
        # `or vector(0)` a healthy service, or the fresh pod a rollback starts,
        # answers nothing and cannot be verified. `> 0` keeps an idle or
        # unscraped service empty: with no requests there is no ratio.
        return (f"(sum(rate(http_errors_total{_sel(s)}[{w}])) or vector(0)) "
                f"/ (sum(rate(http_requests_total{_sel(s)}[{w}])) > 0)")
    if intent.metric_kind == "error_count":
        return f"sum(increase(http_errors_total{_sel(s)}[{w}]))"
    if intent.metric_kind == "latency":
        return f"histogram_quantile({intent.quantile}, rate(http_request_duration_seconds_bucket{_sel(s)}[{w}]))"
    if intent.metric_kind == "db_latency":
        return f"histogram_quantile({intent.quantile}, rate(db_query_duration_seconds_bucket{_sel(s)}[{w}]))"
    if intent.metric_kind == "traffic":
        return f"sum(rate(http_requests_total{_sel(s)}[{w}]))"
    if intent.metric_kind == "saturation":
        return f"process_memory_bytes_simulated{_sel(s)}"
    if intent.metric_kind == "payment_failures":
        return f"rate(payment_failures_total[{w}])"
    if intent.metric_kind == "dependency_status":
        return "payment_provider_up"
    return ""


# ── Verification (the PromptQL-style guarantee) ──────────────────────────────
def _identifiers_to_check(query: str) -> List[str]:
    """Metric/function identifiers only — with label keys/values and range
    windows stripped out so we don't mistake a label key (e.g. `service`) for a
    metric name."""
    q = re.sub(r'"[^"]*"', "", query)      # strip quoted label values
    q = re.sub(r"\{[^}]*\}", "", q)         # strip label-selector blocks (label keys)
    q = re.sub(r"\[[^\]]*\]", "", q)         # strip range windows
    # Grouping clauses name label keys too, just in parentheses rather than
    # braces: `sum by (le)` is the standard way to aggregate a histogram
    # before histogram_quantile. Leaving `le` in place made it look like an
    # unknown metric and rejected every percentile query in the benchmark.
    q = re.sub(r"\b(?:by|without)\s*\([^)]*\)", " by ", q)
    # `or vector(0)` is the only way in PromQL to turn the empty vector an
    # absent counter returns into a zero, which every error-ratio recovery
    # probe needs to have a baseline at all. Only that exact clause is
    # stripped: a bare `or` between two selectors stays an unknown identifier
    # and is still rejected, so a union can only ever name metrics the catalog
    # already vouches for.
    q = re.sub(r"\bor\s+vector\s*\(\s*[0-9.]+\s*\)", " ", q)
    return re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", q)


def validate_promql(
    query: str, allowed_metrics: Optional[FrozenSet[str]] = None
) -> Tuple[bool, str]:
    """The 'verify' step: only run queries we can vouch for.

    allowed_metrics: when given, replaces the static _ALLOWED_METRICS allow-list
    with a live metric catalog (see fetch_metric_catalog) — grounding validation
    in what this cluster's Prometheus actually has, rather than a fixed set
    that only covers the demo app. Defaults to the static set so existing
    offline callers/tests are unaffected.
    """
    if not query or not query.strip():
        return False, "empty query"
    if query.count("{") != query.count("}") or query.count("(") != query.count(")"):
        return False, "unbalanced braces/parentheses"
    if ";" in query or "\n" in query.strip():
        return False, "illegal characters"

    # Windows must be bounded.
    for n, unit in re.findall(r"\[(\d+)([smhd])\]", query):
        hours = int(n) * {"s": 1 / 3600, "m": 1 / 60, "h": 1, "d": 24}[unit]
        if hours > _MAX_WINDOW_HOURS:
            return False, f"time window exceeds {_MAX_WINDOW_HOURS}h cap"

    # Every referenced identifier must be an allowed metric or function.
    metrics = allowed_metrics if allowed_metrics is not None else _ALLOWED_METRICS
    unknown = set(_identifiers_to_check(query)) - metrics - _ALLOWED_FUNCS
    if unknown:
        return False, f"references non-allow-listed identifiers: {sorted(unknown)}"

    return True, "ok"


def plan_and_generate(question: str) -> QueryPlan:
    """Produce the full plan: parse → generate → validate (no execution).

    Deterministic-only (template intents, static allow-list, regex-based
    validation) — no I/O, always available, what run_nl_query uses unless a
    caller explicitly opts into the live/LLM-augmented pipeline below via
    tool_caller/llm/use_live_* on run_nl_query.
    """
    steps = ["parse intent", "generate PromQL", "validate query", "execute"]
    intent = parse_intent(question)
    if intent is None:
        return QueryPlan(question, steps, None, "", False, "could not map question to a known metric intent")
    promql = build_promql(intent)
    valid, reason = validate_promql(promql)
    return QueryPlan(question, steps, intent, promql, valid, reason)


# ── Profile-driven planning: the console's question box ──────────────────────
#
# The templates above name the demo application's metrics, and
# _KNOWN_SERVICES names its services. A cluster that has saved an
# observability profile has told the platform its own metric names, so the
# console plans from those: the same intents, rendered against this cluster's
# request counter, status label, latency histogram and CPU/memory queries, and
# validated against exactly the identifiers that profile names. Questions only
# the demo app could answer (payment failures, a payment provider's status, a
# database histogram) are refused rather than answered from metrics the
# cluster may not have.

# Each rule below exists because the shared parser's guess would answer another
# question: a whole-cluster total for "each service", p95 for "p90". What cannot
# be answered as asked is refused with a reason.

_WHAT_IT_READS = (
    "Ask about error rate, failed requests, response time, traffic, CPU or memory: "
    "those are the signals this cluster's metrics profile names."
)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# What a service name often ends or starts with, and people leave out.
_GENERIC_NAME_PARTS = {"service", "svc", "api", "app", "server"}


def match_service(question: str, services: List[str]) -> Optional[str]:
    """The longest of `services` named as a whole word in the question."""
    q = " ".join(question.lower().split())
    hits = [s for s in services if s and _word(s.lower()).search(q)]
    return max(hits, key=len) if hits else None


def _label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _word(text: str) -> "re.Pattern[str]":
    return re.compile(rf"(?<![\w-]){re.escape(text)}(?![\w-])")


def _named_services(q: str, services: List[str]) -> Tuple[List[str], str]:
    """Every service the question names, and the question without the names, so
    "payment-service" is not read as a question about payments."""
    found: List[str] = []
    for name in sorted((s for s in services if s), key=len, reverse=True):
        rest = _word(name.lower()).sub(" ", q)
        if rest != q:
            found.append(name)
            q = rest
    short: Dict[str, List[str]] = {}
    for name in services:
        parts = [p for p in name.lower().split("-") if p]
        core = "-".join(p for p in parts if p not in _GENERIC_NAME_PARTS)
        # "checkout" for checkout-service, "gateway" for api-gateway.
        if core and core != name.lower():
            short.setdefault(core, []).append(name)
    for core, names in short.items():
        pattern = re.compile(rf"(?<![\w-]){re.escape(core)}s?(?![\w-])")
        if len(names) == 1 and pattern.search(q):
            q = pattern.sub(" ", q)
            if names[0] not in found:
                found.append(names[0])
    return sorted(found), " ".join(q.split())


def _console_window(q: str) -> Tuple[Optional[str], str]:
    """(window, "") or (None, why the period cannot be read)."""
    if re.search(r"\b(yesterday|ago|since|between|week|weeks|month|months|year)\b", q):
        return None, "It can only look back from now, for a time window of 24 hours at most. Try \"over the last 6 hours\"."
    if re.search(r"\bhalf (an )?hour\b", q):
        return "30m", ""
    m = re.search(r"(?<!\w)(\d+)\s*-?\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)\b", q)
    if m:
        window = f"{int(m.group(1))}{m.group(2)[0]}"
        seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)[0]]
        if seconds > _MAX_WINDOW_HOURS * 3600:
            return None, "The time window can be 24 hours at most."
        if seconds < 60:
            return None, "The time window must be at least 1 minute."
        return window, ""
    if re.search(r"\b(today|day)\b", q):
        return "24h", ""
    if re.search(r"(?<!per )\b(hour|hr)\b", q):
        return "1h", ""
    return "5m", ""


def _console_kind(q: str) -> Optional[str]:
    failed = re.search(r"\b(fail(s|ed|ing|ures?)?|errors?|5xx)\b", q)
    how_many = re.search(r"\b(how many|number of|count)\b", q)
    if failed:
        return "error_count" if how_many else "error_rate"
    if re.search(r"\b(latency|slow|slower|slowest|fastest|response times?|duration|p\d\d)\b", q):
        return "latency"
    if how_many and "request" in q:
        return "request_count"
    if re.search(r"\b(traffic|throughput|rps|request rate|requests per|busiest)\b", q):
        return "traffic"
    if "cpu" in q:
        return "cpu"
    return "memory" if "memory" in q else None


def _console_quantile(q: str) -> Tuple[Optional[float], str]:
    if re.search(r"\b(average|avg|mean)\b", q):
        return None, "It reads response time as a percentile, not an average. Ask for the median, p95 or p99."
    if "median" in q:
        return 0.5, ""
    m = re.search(r"\bp(\d\d)\b|\b(\d\d)th\b", q)
    return (int(m.group(1) or m.group(2)) / 100 if m else 0.95), ""


def plan_for_profile(
    question: str, cfg: Dict[str, str], services: Optional[List[str]] = None
) -> QueryPlan:
    """Plan a console question from a resolved metrics profile
    (``metrics_profile.resolve``). No I/O: `services` is the cluster's own
    service-label values, fetched by the caller."""
    from sre_agent import metrics_profile as mp

    steps = ["parse intent", "generate PromQL from this cluster's profile", "validate query", "execute"]

    def refuse(reason: str) -> QueryPlan:
        return QueryPlan(question, steps, None, "", False, reason)

    known = services or []
    named, q = _named_services(" ".join(question.lower().split()), known)
    if re.search(r"\bwhy\b", q):
        return refuse("This page reads numbers and cannot explain a cause. The incident page shows what the agent found.")
    if re.search(r"\b(database|db|provider)\b", q):
        return refuse(_WHAT_IT_READS)
    kind = _console_kind(q)
    if kind is None or (not named and re.search(r"(?<![\w-])payments?(?![\w-])", q)):
        return refuse(_WHAT_IT_READS)
    unknown = re.search(r"(?<![\w-])[\w-]+-(?:service|svc|api|gateway)(?![\w-])", q)
    if unknown and known:
        return refuse(
            f"No service called {unknown.group(0)} has had requests lately. "
            f"The ones it can see are {', '.join(sorted(known))}."
        )
    if unknown:
        # The list of services could not be read, so the name cannot be checked.
        # Ask for it as written: a wrong one comes back as "no reading".
        named = [unknown.group(0)]
    window, why = _console_window(q)
    if window is None:
        return refuse(why)
    quantile, why = _console_quantile(q) if kind == "latency" else (0.95, "")
    if quantile is None:
        return refuse(why)

    label = cfg["service_label"]
    by_service = len(named) > 1 or (
        not named
        and bool(re.search(r"\bservices\b|\b(each|every|per|by|which|what|any) service\b|\b(slowest|fastest|busiest)\b", q))
    )
    service = named[0] if len(named) == 1 else None
    if service:
        svc = f'{label}="{_label_value(service)}"'
    elif named:
        svc = f'{label}=~"{_label_value("|".join(re.escape(n) for n in named))}"'
    else:
        svc = ""
    sel = mp._sel(cfg, svc)
    err = mp._sel(cfg, svc, f'{cfg["status_label"]}=~"{_label_value(cfg["error_regex"])}"')
    req, hist = cfg["request_metric"], f'{cfg["latency_histogram"]}_bucket'
    allowed = {req, hist}
    total = f"sum by ({label})" if by_service else "sum"
    note = ""

    def failures(fn: str, w: str) -> str:
        # The error counter has no series until the first failure. Beside real
        # traffic that is a zero; with no traffic it stays "no reading".
        if by_service:
            return f"({total} ({fn}({req}{err}[{w}])) or {total} ({fn}({req}{sel}[{w}])) * 0)"
        return f"({total}({fn}({req}{err}[{w}])) or vector(0))"

    def render(w: str) -> str:
        every = f"{total} (rate({req}{sel}[{w}]))" if by_service else f"{total}(rate({req}{sel}[{w}]))"
        if kind in ("error_rate", "error_count"):
            return f"{failures('rate', w)} / ({every} > 0) * 100"
        if kind == "latency":
            le = f"{label}, le" if by_service else "le"
            return f"histogram_quantile({quantile:g}, sum by ({le}) (rate({hist}{sel}[{w}]))) * 1000"
        return every

    unit: Optional[str]
    if kind in ("cpu", "memory"):
        # The profile's CPU and memory queries are whole expressions the admin
        # wrote, cluster-wide by construction; they run as saved, and may use
        # only the identifiers they already contain.
        promql = history = cfg["cpu_query" if kind == "cpu" else "mem_query"]
        allowed = set(_identifiers_to_check(promql))
        unit = None
        if named or by_service:
            note = f"The saved {'CPU' if kind == 'cpu' else 'memory'} query covers the whole cluster, so this is not split by service."
        service, by_service, window = None, False, None
    else:
        history = render("5m")
        if kind == "error_count":
            promql, unit = failures("increase", window), "failed"
        elif kind == "request_count":
            requests = f"{total} (increase({req}{sel}[{window}]))" if by_service else f"{total}(increase({req}{sel}[{window}]))"
            promql, unit = requests, "requests"
        else:
            promql = render(window)
            unit = {"error_rate": "%", "latency": "ms", "traffic": "req/s"}[kind]
        if by_service:
            allowed.add("or")  # only the grouped template above writes one
    valid, reason = validate_promql(promql, frozenset(allowed))
    if valid and not by_service:
        valid, reason = validate_promql(history, frozenset(allowed))
    return QueryPlan(
        question, steps, QueryIntent(kind, service, window or "5m", quantile), promql, valid, reason,
        unit=unit, service=service, kind=kind, window=window, by_service=by_service, note=note,
        history="" if by_service else history,
    )


# ── Production-grade augmentation: live catalog, real parser, LLM fallback ──
#
# The deterministic path above is intentionally closed (fixed intents, fixed
# metric allow-list, regex structural checks) — reliable and fully testable
# with no I/O. The functions below extend it without replacing it: they
# ground validation in the cluster's *actual* live metric catalog and a real
# PromQL parser (Prometheus's own /api/v1/format_query), and add an LLM
# generation path for questions that don't map to a known template — while
# keeping the PromptQL guarantee intact, since an LLM-generated query still
# has to pass the same verify step (now stricter, not weaker) before it can
# execute.

def _parsed_tool_result(raw: Any) -> Any:
    """Unwrap and parse an MCP tool_caller's return value.

    MCP tool callers built via `build_mcp_tool_caller`/`build_metrics_tool_caller`
    (langchain_mcp_adapters) return a list of content blocks (e.g.
    `[{"type": "text", "text": "<json>"}]`), not a bare string or dict — the
    same shape that silently broke live-catalog grounding in
    `service_topology.py` until that unwrap was added there. Test doubles
    that return a plain dict/string directly still work unchanged.
    """
    if isinstance(raw, list) and raw:
        first = raw[0]
        if isinstance(first, dict) and "text" in first:
            raw = first["text"]
        elif hasattr(first, "text"):
            raw = first.text
    return json.loads(raw) if isinstance(raw, str) else raw


async def fetch_metric_catalog(
    tool_caller: Callable[[str, Dict[str, Any]], Any],
) -> Optional[FrozenSet[str]]:
    """Fetch the live metric catalog from Prometheus (list_metric_names MCP
    tool). Returns None (not raises) if the tool is unavailable or the call
    fails — callers should fall back to the static allow-list, since a
    missing catalog must never block validation, only make it less precise.
    """
    try:
        raw = await tool_caller("list_metric_names", {})
        data = _parsed_tool_result(raw)
        names = data.get("metric_names") if isinstance(data, dict) else None
        if not names:
            return None
        return frozenset(names)
    except Exception as e:
        logger.warning(f"NLQuery: live metric catalog fetch failed, using static allow-list ({e})")
        return None


async def validate_promql_syntax_live(
    query: str, tool_caller: Callable[[str, Dict[str, Any]], Any]
) -> Tuple[bool, str]:
    """Real-parser syntax check via Prometheus's /api/v1/format_query
    (validate_promql_syntax MCP tool), layered on top of (not instead of) the
    structural checks in validate_promql. Defense in depth: the regex checks
    catch injection/unbounded-window issues cheaply with no I/O; this catches
    genuine PromQL grammar errors the regex approach can't detect.

    Fails open — (True, "...") — when the tool is unavailable/unreachable,
    since this is an additional guarantee, not the only one.
    """
    try:
        raw = await tool_caller("validate_promql_syntax", {"query": query})
        data = _parsed_tool_result(raw)
        if not isinstance(data, dict):
            return True, "live syntax check returned unexpected shape; skipped"
        if data.get("valid"):
            return True, "ok"
        return False, str(data.get("error", "rejected by Prometheus parser"))
    except Exception as e:
        logger.warning(f"NLQuery: live PromQL syntax check unavailable, skipping ({e})")
        return True, "live syntax check unavailable"


_FEW_SHOT_EXAMPLES = (
    'Q: "checkout error rate over the last hour"\n'
    'PromQL: (sum(rate(http_errors_total{service="checkout-service"}[1h])) or vector(0)) '
    '/ (sum(rate(http_requests_total{service="checkout-service"}[1h])) > 0)\n\n'
    'Q: "p99 latency for inventory over the last 15 minutes"\n'
    'PromQL: histogram_quantile(0.99, rate(http_request_duration_seconds_bucket'
    '{service="inventory-service"}[15m]))\n'
)


async def generate_promql_llm(
    question: str, llm: Any, allowed_metrics: Optional[FrozenSet[str]] = None
) -> Optional[str]:
    """LLM-generated PromQL for questions the deterministic templates can't
    map, grounded in the live (or static-fallback) metric catalog. The
    output still has to pass validate_promql / validate_promql_syntax_live
    before it can ever execute — this only widens what can be *proposed*,
    it does not weaken what can be *run*.
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    metrics = sorted(allowed_metrics) if allowed_metrics else sorted(_ALLOWED_METRICS)
    system = (
        "You translate an SRE's natural-language question into exactly one PromQL query.\n"
        f"Only use these metric names: {', '.join(metrics)}\n"
        f"Only use these functions: {', '.join(sorted(_ALLOWED_FUNCS))}\n"
        f"Range windows must not exceed {_MAX_WINDOW_HOURS}h.\n"
        "Output ONLY the PromQL query on a single line — no markdown fences, no explanation.\n\n"
        f"{_FEW_SHOT_EXAMPLES}"
    )
    try:
        resp = await llm.ainvoke([SystemMessage(content=system), HumanMessage(content=question)])
        text = str(getattr(resp, "content", resp)).strip()
        # Strip an accidental code fence — models do this even when told not to.
        text = re.sub(r"^```[a-zA-Z]*\n?|```$", "", text).strip()
        first_line = text.splitlines()[0].strip() if text else ""
        return first_line or None
    except Exception as e:
        logger.warning(f"NLQuery: LLM PromQL generation failed ({e})")
        return None


async def plan_and_generate_verified(
    question: str,
    *,
    tool_caller: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    llm: Optional[Any] = None,
    use_live_catalog: bool = False,
    use_live_syntax_check: bool = False,
) -> QueryPlan:
    """Production pipeline: parse → (template | LLM fallback) → verify
    (structural + live catalog + real parser) — no execution.

    Strictly additive over plan_and_generate: with every optional arg at its
    default this produces the identical deterministic-only plan.
    """
    steps = ["parse intent", "generate PromQL", "validate query", "execute"]

    allowed_metrics: Optional[FrozenSet[str]] = None
    if use_live_catalog and tool_caller is not None:
        allowed_metrics = await fetch_metric_catalog(tool_caller)

    intent = parse_intent(question)
    if intent is not None:
        promql, generated_by = build_promql(intent), "template"
    elif llm is not None:
        promql = await generate_promql_llm(question, llm, allowed_metrics)
        generated_by = "llm"
        if not promql:
            return QueryPlan(
                question, steps, None, "", False,
                "could not map question to a known metric intent, and LLM generation failed",
                generated_by="llm",
            )
    else:
        return QueryPlan(
            question, steps, None, "", False,
            "could not map question to a known metric intent", generated_by="template",
        )

    valid, reason = validate_promql(promql, allowed_metrics=allowed_metrics)
    if valid and use_live_syntax_check and tool_caller is not None:
        live_valid, live_reason = await validate_promql_syntax_live(promql, tool_caller)
        if not live_valid:
            valid, reason = False, f"rejected by Prometheus parser: {live_reason}"

    return QueryPlan(question, steps, intent, promql, valid, reason, generated_by=generated_by)


async def run_nl_query(
    question: str,
    tool_caller: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    execute: bool = True,
    metric_tool: str = "get_metric",
    *,
    llm: Optional[Any] = None,
    use_live_catalog: bool = False,
    use_live_syntax_check: bool = False,
) -> NLQueryResult:
    """Plan → generate → verify → (execute). Only executes a validated query.

    llm/use_live_catalog/use_live_syntax_check are strictly opt-in: with all
    three at their defaults this calls the same deterministic-only
    plan_and_generate as before, and — for a tool_caller — the same one
    metric_tool call on success or zero calls on an invalid plan, unchanged
    from prior behavior. Passing any of them routes through
    plan_and_generate_verified instead, which only ever *adds* calls
    (catalog fetch, live syntax check) beyond the final metric_tool call.
    """
    if llm is None and not use_live_catalog and not use_live_syntax_check:
        plan = plan_and_generate(question)
    else:
        plan = await plan_and_generate_verified(
            question,
            tool_caller=tool_caller,
            llm=llm,
            use_live_catalog=use_live_catalog,
            use_live_syntax_check=use_live_syntax_check,
        )
    logger.info(f"NLQuery: '{question}' → {plan.promql!r} valid={plan.valid}")

    if not plan.valid:
        return NLQueryResult(question, plan, executed=False, error=plan.reason)
    if not execute or tool_caller is None:
        return NLQueryResult(question, plan, executed=False, error="not executed (no tool_caller)")

    try:
        data = await tool_caller(metric_tool, {"query": plan.promql})
        return NLQueryResult(question, plan, executed=True, data=data)
    except Exception as e:
        return NLQueryResult(question, plan, executed=False, error=f"execution failed: {e}")


# ── Chat routing (the Slack/Buzz "AI member" behavior) ───────────────────────
def classify_chat_message(text: str) -> Dict[str, Any]:
    """Route a chat message to: a data query, an incident steer, or a greeting.

    This is the logic behind "tag the SRE agent in Slack/Buzz and it responds":
    a data question runs an NL query; a steer feeds the existing human-checkpoint
    queue; a greeting is acknowledged.
    """
    t = " ".join((text or "").lower().split())
    if not t or t in {"hi", "hello", "hey", "thanks", "thank you", "ok", "cool"}:
        return {"mode": "greeting"}
    if any(w in t for w in ("focus", "pause", "stop", "prioritize", "skip", "rollback now", "check logs")):
        return {"mode": "steer"}
    if parse_intent(t) is not None and any(t.startswith(w) for w in ("show", "what", "how", "get", "give", "is ")):
        return {"mode": "query"}
    return {"mode": "steer"}  # default: treat as an instruction to the investigation


# ── Ad hoc chat (no tracked incident): genuine LLM conversation ──────────────
# In-thread replies inside a tracked incident already get a real, memory-backed
# conversation via mission_control.handle_incident_message (see war_room.py).
# This is the *other* case: a bare @mention or DM with no incident context,
# which used to silently fall through classify_chat_message's default "steer"
# branch and get answered with a misleading "I'll fold that into the live
# investigation" reply even though there's no investigation to fold into.
_CHAT_SYSTEM_PROMPT = (
    "You are Sentinel, an on-call SRE assistant embedded in Slack. Reply "
    "conversationally and concisely (2-4 sentences, plain text — no markdown "
    "headers). You are not currently inside a tracked incident investigation, "
    "so never claim to be investigating, executing, or steering anything; if "
    "the user wants to steer or ask about a live incident, tell them to "
    "mention you inside that incident's thread instead. Answer general "
    "SRE/on-call questions helpfully, and say so plainly if you don't know "
    "something rather than inventing details."
)

_CHAT_HISTORY_TURNS = 6  # user+assistant pairs of memory kept per session

_CHAT_FALLBACK_REPLY = (
    "I don't have a live LLM connection configured right now, so I can't hold "
    "a full conversation — but I'm listening. Mention me inside an incident "
    "thread to steer or ask about that investigation, or ask a direct metric "
    "question (e.g. \"what's the checkout error rate?\")."
)


async def generate_chat_reply_llm(
    text: str, *, history: Optional[List[str]] = None, llm: Any = None
) -> Optional[str]:
    """Generate a conversational reply for ad hoc chat (no tracked incident).

    Best-effort: returns None (never raises) if no LLM is available or the
    call fails, so callers can fall back to a graceful canned reply.
    """
    if llm is None:
        return None
    try:
        from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    except Exception:
        return None

    messages: List[Any] = [SystemMessage(content=_CHAT_SYSTEM_PROMPT)]
    for line in (history or [])[-_CHAT_HISTORY_TURNS * 2 :]:
        if line.startswith("assistant: "):
            messages.append(AIMessage(content=line[len("assistant: ") :]))
        elif line.startswith("user: "):
            messages.append(HumanMessage(content=line[len("user: ") :]))
    messages.append(HumanMessage(content=text))

    try:
        response = await llm.ainvoke(messages)
        reply = (getattr(response, "content", "") or "").strip()
        return reply or None
    except Exception as e:
        logger.warning(f"NLQuery: chat reply generation failed ({e})")
        return None


async def _handle_ad_hoc_chat(
    text: str, *, llm: Any = None, session_key: Optional[str] = None
) -> Dict[str, Any]:
    """The 'chat' mode: no tracked incident, so hold a genuine short-memory
    conversation instead of pretending to steer an investigation."""
    history: List[str] = []
    store = None
    if session_key:
        try:
            from .redis_state_store import get_state_store

            store = get_state_store()
            history = store.get_logs(session_key)
        except Exception as e:
            logger.warning(f"NLQuery: chat history unavailable ({e})")

    resolved_llm = llm
    if resolved_llm is None:
        try:
            # Through the router, like the console's chat: a bare
            # create_llm_with_fallback() reads ANTHROPIC_MODEL, which once
            # named a retired model and failed every Slack chat reply.
            from .model_router import TaskType, route_llm

            resolved_llm = route_llm(TaskType.NARRATION, use_fallback=True)
        except Exception as e:
            logger.warning(f"NLQuery: no LLM available for chat reply ({e})")

    reply = await generate_chat_reply_llm(text, history=history, llm=resolved_llm)
    if reply is None:
        return {"mode": "chat", "reply": _CHAT_FALLBACK_REPLY, "llm_used": False}

    if store is not None:
        try:
            store.append_log(session_key, f"user: {text}")
            store.append_log(session_key, f"assistant: {reply}")
        except Exception as e:
            logger.warning(f"NLQuery: failed to persist chat history ({e})")

    return {"mode": "chat", "reply": reply, "llm_used": True}


# ── Runtime integration ──────────────────────────────────────────────────────
async def answer_metric_question(question: str, metrics_uri: Optional[str] = None) -> NLQueryResult:
    """End-to-end: run an NL query against the live Prometheus MCP server.

    Opts into the full production pipeline (live metric catalog, real-parser
    validation, LLM fallback for unmapped questions). The LLM is constructed
    best-effort through the model router; if that fails (no provider
    creds configured, etc.) this still runs the deterministic-only path —
    same as calling run_nl_query with no extra kwargs.
    """
    from .executor import build_metrics_tool_caller  # lazy (MCP adapter)

    caller = await build_metrics_tool_caller(uri=metrics_uri)

    llm = None
    try:
        from .model_router import TaskType, route_llm

        llm = route_llm(TaskType.SPECIALIST, use_fallback=True)
    except Exception as e:
        logger.warning(f"NLQuery: no LLM available for fallback generation, template-only ({e})")

    return await run_nl_query(
        question,
        tool_caller=caller,
        llm=llm,
        use_live_catalog=True,
        use_live_syntax_check=True,
    )


async def handle_chat_message(
    text: str,
    incident_id: Optional[str] = None,
    *,
    llm: Any = None,
    session_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch a chat message (the Slack/Buzz 'AI member' behavior).

    - query    → run a verified NL metric query and return the result.
    - steer    → acknowledge an instruction aimed at a tracked incident. The
                 conversational turn itself happens on a reply inside the
                 incident's thread (war_room.route_thread_reply), not here.
    - chat     → no tracked incident: a genuine LLM-driven conversational reply
                 with short-term memory (see _handle_ad_hoc_chat).
    - greeting → acknowledge.
    The chat transport calls this; the transport itself is deployment-specific.
    `llm`/`session_key` are optional: without them the 'chat' path degrades to
    a graceful canned reply (no crash, no misleading "steer" language).
    """
    route = classify_chat_message(text)
    mode = route["mode"]

    if mode == "query":
        result = await answer_metric_question(text)
        return {
            "mode": "query",
            "promql": result.plan.promql,
            "valid": result.plan.valid,
            "executed": result.executed,
            "data": result.data,
            "error": result.error,
        }
    if mode == "steer" and incident_id:
        # No POST descriptor. This used to address
        # `POST /api/v1/incidents/{id}/message`, which is removed, and no
        # transport ever dispatched it anyway. The real conversational turn
        # happens when the operator replies *in* the incident thread, which
        # `war_room.route_thread_reply` routes into the handler directly.
        return {"mode": "steer"}
    if mode == "steer" and not incident_id:
        return await _handle_ad_hoc_chat(text, llm=llm, session_key=session_key)
    return {"mode": mode}

#!/usr/bin/env python3
"""
A question in plain words → a checked metric query.

The model is not trusted to write queries here: a question is read into one of a
few known measures, rendered against the metric names the cluster saved in its
own settings, checked (only those names, a bounded window, balanced syntax), and
only then run. What cannot be answered as asked is refused with a reason.

The console's question box and Slack both plan with :func:`plan_for_profile`,
so the same question gets the same answer in either place. The rest of the
module is what the bot says to someone outside an incident thread.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_ALLOWED_FUNCS = {
    "rate", "sum", "avg", "max", "min", "histogram_quantile", "by", "without",
    "increase",
    "clamp_min", "clamp_max",
}

_MAX_WINDOW_HOURS = 24


@dataclass
class QueryIntent:
    metric_kind: str  # error_rate | error_count | latency | request_count | traffic | cpu | memory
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
    # The answer's unit, and the service it is scoped to (None = the whole
    # cluster), so the console can say what it answered.
    unit: Optional[str] = None
    service: Optional[str] = None
    # So the console can state what was read rather than leave a misread
    # question to look like an answer.
    kind: Optional[str] = None
    window: Optional[str] = None
    by_service: bool = False
    note: str = ""
    # The same measure as a five-minute reading, to draw how it moved.
    history: str = ""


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


def validate_promql(query: str, allowed_metrics: FrozenSet[str]) -> Tuple[bool, str]:
    """The 'verify' step: only run queries that name `allowed_metrics`."""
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
    unknown = set(_identifiers_to_check(query)) - allowed_metrics - _ALLOWED_FUNCS
    if unknown:
        return False, f"references non-allow-listed identifiers: {sorted(unknown)}"

    return True, "ok"


# ── Planning from the cluster's own metric names ─────────────────────────────
# Each rule below exists because a looser guess would answer another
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
    "error-tracker" is not read as a question about errors."""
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
        # "search" for search-service, "edge" for edge-gateway.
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


_MEASURE = r"(?:failures?|errors?|error rate|latency|response times?|traffic|throughput|requests?|cpu|memory)"
# Words that may stand right before a measure without naming what it is about.
_PLAIN_WORDS = set(
    "a about all an and any are average avg between by can check compare compared count current do does during "
    "each error every failed failing fetch for from get give had has have high highest how http in incoming is "
    "last latest latency list low lowest many max maximum me mean median memory min minimum more most much my new "
    "no now number of on or our overall per percentile percentage please rate recent request requests see "
    "server service services show slow some tell than that the their there these this those to total traffic "
    "us use versus vs was were what when which with".split()
)


def _unknown_subject(q: str) -> Optional[str]:
    """What a measure is asked about when no service has that name, as in
    "invoice errors". Answering it for the whole cluster would misread it."""
    for m in re.finditer(rf"(?<![\w-])([a-z][\w-]*) (?={_MEASURE}\b)", q):
        word = m.group(1)
        if word not in _PLAIN_WORDS and not re.fullmatch(r"p\d\d|[345]xx", word):
            return word
    return None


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
        # Nothing in the profile reads a dependency on its own.
        return refuse(_WHAT_IT_READS)
    kind = _console_kind(q)
    if kind is None:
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
    subject = _unknown_subject(q) if known and not named else None
    if subject:
        return refuse(
            f"It does not know what \"{subject}\" is here. {_WHAT_IT_READS} "
            f"The services it can see are {', '.join(sorted(known))}."
        )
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
        name = "CPU" if kind == "cpu" else "memory"
        saved = cfg.get("cpu_query" if kind == "cpu" else "mem_query")
        if not saved:
            return refuse(
                f"This cluster has no {name} query saved, so it cannot read {name} use. "
                "An admin can add one in Settings, under AI & metrics."
            )
        promql = history = saved
        allowed = set(_identifiers_to_check(promql))
        unit = None
        if named or by_service:
            note = f"The saved {name} query covers the whole cluster, so this is not split by service."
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


# ── Chat routing (the Slack/Buzz "AI member" behavior) ───────────────────────
def classify_chat_message(text: str) -> str:
    """What a chat message is: "greeting", "query" (a metric question) or "chat"."""
    t = " ".join((text or "").lower().split())
    if not t or t in {"hi", "hello", "hey", "thanks", "thank you", "ok", "cool"}:
        return "greeting"
    asks = ("show", "what", "how", "get", "give", "is ", "which", "are ")
    if _console_kind(t) is not None and t.startswith(asks):
        return "query"
    return "chat"


# ── Ad hoc chat (no tracked incident): genuine LLM conversation ──────────────
# In-thread replies inside a tracked incident already get a real, memory-backed
# conversation via mission_control.handle_incident_message (see war_room.py).
# This is the *other* case: a bare @mention or DM with no incident context.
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
    "I can't reach a model right now, so I can't hold a conversation. Mention me inside an incident "
    "thread to steer or ask about that investigation, or ask a direct metric "
    "question (e.g. \"what's the error rate?\")."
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
    text: str, *, llm: Any = None, session_key: Optional[str] = None, clusters: Sequence[Any] = ()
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
        resolved_llm = _cluster_llm(clusters)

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


def _cluster_llm(clusters: Sequence[Any]) -> Any:
    """The chat model on the key of the first cluster that can use one."""
    from .cluster_context import cluster_llm
    from .model_router import TaskType, route_llm

    for cluster in clusters:
        try:
            with cluster_llm(cluster):
                return route_llm(
                    TaskType.NARRATION,
                    use_fallback=True,
                    router_enabled=cluster.llm_router_enabled,
                )
        except Exception as e:
            logger.warning(f"NLQuery: no model for the chat reply on this cluster ({type(e).__name__})")
    return None


def pick_cluster(text: str, clusters: Sequence[Any]) -> Tuple[Any, str]:
    """(the cluster a question is about, the question without its name)."""
    q = " ".join(text.split())
    for cluster in sorted(clusters, key=lambda c: len(c.name or ""), reverse=True):
        name = " ".join((cluster.name or "").split())
        pattern = re.compile(
            rf"(?:\b(?:on|in|for|of)\s+)?(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE
        )
        if name and pattern.search(q):
            return cluster, " ".join(pattern.sub(" ", q).split())
    return (clusters[0] if len(clusters) == 1 else None), q


async def answer_metric_question(question: str, clusters: Sequence[Any]) -> Dict[str, Any]:
    """Answer from one connected cluster, exactly as its Services page would."""
    if not clusters:
        return {"mode": "query", "error": "No cluster is connected yet."}
    cluster, asked = pick_cluster(question, clusters)
    if cluster is None:
        names = ", ".join(sorted(c.name for c in clusters))
        return {"mode": "query", "error": f"Say which cluster you mean. The connected ones are {names}."}
    from .api.v1.services import ask_metrics

    return {"mode": "query", "cluster": cluster.name, **await ask_metrics(cluster, asked)}


async def _organization_clusters(organization: Any) -> List[Any]:
    if organization is None:
        return []
    from backend import crud, database

    try:
        async with database.AsyncSessionLocal() as db:
            return list(await crud.get_clusters_for_org(db, organization.id))
    except Exception as e:
        logger.warning(f"NLQuery: the clusters could not be read ({type(e).__name__})")
        return []


async def handle_chat_message(
    text: str,
    incident_id: Optional[str] = None,
    *,
    llm: Any = None,
    session_key: Optional[str] = None,
    organization: Any = None,
) -> Dict[str, Any]:
    """Answer someone who mentioned the bot outside an incident thread.

    - query    → read the number from the organization's own cluster.
    - chat     → a conversational reply with short-term memory.
    - greeting → acknowledge.
    - steer    → an instruction for a tracked incident. The turn itself happens
                 on a reply inside that incident's thread
                 (war_room.route_thread_reply), not here.
    """
    mode = classify_chat_message(text)
    if mode == "greeting":
        return {"mode": mode}
    if mode == "chat" and incident_id:
        return {"mode": "steer"}
    clusters = await _organization_clusters(organization)
    if mode == "query":
        return await answer_metric_question(text, clusters)
    return await _handle_ad_hoc_chat(
        text, llm=llm, session_key=session_key, clusters=clusters
    )

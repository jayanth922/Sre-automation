"""Whether what the diagnosis cites is something the agent actually read.

The reflector writes its evidence list from the specialists' reports, so a
reference it made up reads exactly like a real one. Each reference is looked up
in the tool calls that really ran: the stored specialist transcripts, plus the
measurements the runtime took itself. A model's own prose is never accepted as
support for its citation.

This checks that the source exists, not that the claim about it is right: a
citation can name a real query and misread the answer. Matching is by query
text and identifiers, because references are written for a person ("window
03:44Z-03:58Z, single match") and never repeat a call exactly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .evidence_artifacts import load_evidence_artifact

logger = logging.getLogger(__name__)

MATCHED = "matched"
RUNBOOK = "runbook"
ALERT = "alert"
UNMATCHED = "unmatched"

_RUNBOOK_TOOLS = ("search_runbooks", "get_runbook_content")
_QUERY_ARGS = ("query", "logql", "promql")
_MIN_QUERY_CHARS = 8
_MIN_IDENTIFIERS = 2
_MIN_IDENTIFIER_SHARE = 0.8
# Where a reference stops naming its source and starts describing the reading.
_READING_STARTS = re.compile(r"\s(?:—|–|--|->|→|=>)\s")
_QUOTED = re.compile(r'"([^"]+)"')
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*(?:[-.][a-z0-9_]+)*")
# Words that label a citation rather than name what was read.
_LABELS = frozenset(
    "a an and at by end_time executed execution for from golden in instant now of "
    "on or over probe prometheus loki kubernetes github query record runbook "
    "runtime runtime-executed signals start_time step the time to window z".split()
)
# `agent_nodes` appends these notes itself; the readings run to a blank line.
_RUNTIME_NOTE = re.compile(
    r"^(?:Runbook query|Golden signals) probe -- measured by the runtime[^\n]*:\n"
    r"((?:[^\n]+\n?)+)",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Reading:
    """One tool call that answered, with everything it was asked and returned."""

    text: str
    queries: tuple[str, ...] = ()
    runbook: bool = False
    # Only what came back, without the question that was asked.
    answer: str = ""


def _norm(value: Any) -> str:
    return re.sub(r"\s+", "", str(value).replace("\\", "").replace("'", '"')).casefold()


def contains_text(haystack: Any, needle: Any) -> bool:
    """Whether ``needle`` appears in ``haystack``, however a log escaped it."""
    wanted = _norm(needle)
    return bool(wanted) and wanted in _norm(haystack)


def _identifiers(text: str) -> set[str]:
    return {
        word
        for word in _IDENTIFIER.findall(text.replace("\\", "").casefold())
        if len(word) > 1 and word not in _LABELS
    }


def _message(message: Any) -> tuple[str, Mapping[str, Any]]:
    """Type and fields of a stored message or a live LangChain one."""
    if isinstance(message, Mapping):
        data = message.get("data")
        return str(message.get("type") or ""), data if isinstance(data, Mapping) else message
    return str(getattr(message, "type", "")), {
        name: getattr(message, name, None)
        for name in ("content", "name", "tool_call_id", "status", "tool_calls")
    }


def readings_from_trace(messages: Iterable[Any], raw_response: str = "") -> List[Reading]:
    """The calls in one specialist transcript that came back with an answer."""
    calls: Dict[str, Mapping[str, Any]] = {}
    readings: List[Reading] = []
    for item in messages or ():
        kind, data = _message(item)
        for call in data.get("tool_calls") or ():
            calls[str(call.get("id"))] = call
        # Stored transcripts name the class; live messages carry the wire type.
        if kind not in ("tool", "ToolMessage") or data.get("status") == "error":
            continue
        call = calls.get(str(data.get("tool_call_id"))) or {}
        name = str(call.get("name") or data.get("name") or "")
        args = call.get("args") if isinstance(call.get("args"), Mapping) else {}
        content = data.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, default=str)
        readings.append(
            Reading(
                text=" ".join([name, *(f"{k}={v}" for k, v in args.items()), content]),
                queries=tuple(
                    query
                    for key in _QUERY_ARGS
                    if len(query := _norm(args.get(key) or "")) >= _MIN_QUERY_CHARS
                ),
                runbook=name.endswith(_RUNBOOK_TOOLS),
                answer=content,
            )
        )
    readings.extend(
        Reading(text=note, answer=note) for note in _RUNTIME_NOTE.findall(str(raw_response or ""))
    )
    return readings


def _supports(reference: str, reading: Reading) -> bool:
    cited = _norm(reference)
    if any(query in cited for query in reading.queries):
        return True
    asked = _norm(reading.text)
    locator = _READING_STARTS.split(reference, maxsplit=1)[0].strip()
    if len(_norm(locator)) >= _MIN_QUERY_CHARS and _norm(locator) in asked:
        return True
    # A quoted value (which service, which log text) is what tells two otherwise
    # identical calls apart, so one that is absent rules the call out.
    if any(_norm(v) not in asked for v in _QUOTED.findall(locator.replace("'", '"'))):
        return False
    named = _identifiers(locator)
    if len(named) < _MIN_IDENTIFIERS:
        return False
    found = named & _identifiers(reading.text)
    return len(found) / len(named) >= _MIN_IDENTIFIER_SHARE


def check_citations(
    references: Sequence[str], readings: Sequence[Reading], alert_text: str = ""
) -> List[str]:
    """One verdict per reference, in order."""
    live = [item for item in readings if not item.runbook]
    runbooks = [item for item in readings if item.runbook]
    alert = Reading(text=alert_text)
    verdicts = []
    for reference in references:
        if any(_supports(reference, item) for item in live):
            verdicts.append(MATCHED)
        elif any(_supports(reference, item) for item in runbooks):
            verdicts.append(RUNBOOK)
        elif alert_text and _supports(reference, alert):
            verdicts.append(ALERT)
        else:
            verdicts.append(UNMATCHED)
    return verdicts


async def _load_readings(
    metadata: Mapping[str, Any], incident_id: Optional[str]
) -> Optional[List[Reading]]:
    """Every reading of this run, or None if any transcript cannot be read.

    A missing transcript could hold the very call a citation names, so a
    partial set is not enough to call one unsupported.
    """
    wanted = []
    for history in (metadata.get("evidence_artifact_refs") or {}).values():
        for item in [history] if isinstance(history, Mapping) else history or ():
            wanted.append(
                load_evidence_artifact(
                    incident_id=str(incident_id), artifact_id=item["artifact_id"]
                )
            )
    loaded = await asyncio.gather(*wanted)
    readings: List[Reading] = []
    for payload in loaded:
        readings += readings_from_trace(
            payload.get("messages") or (), payload.get("raw_response") or ""
        )
    traces = [
        value
        for key, value in metadata.items()
        if key.endswith("_agent_trace") and isinstance(value, list)
    ]
    for messages in traces:
        readings += readings_from_trace(messages)
    return readings if loaded or traces else None


async def quoted_from_evidence(state: Mapping[str, Any], text: str) -> Optional[bool]:
    """Whether ``text`` appears in what a live tool returned during this run.

    A runbook does not count, nor does the query that asked for it: both can
    hold text the system never produced. None when the record cannot be read.
    """
    metadata = state.get("metadata") or {}
    try:
        readings = await _load_readings(
            metadata, state.get("incident_id") or metadata.get("incident_id")
        )
    except Exception as exc:
        logger.warning("Evidence could not be read: %s", type(exc).__name__)
        return None
    if readings is None:
        return None
    return any(contains_text(item.answer, text) for item in readings if not item.runbook)


async def ground_analysis(state: Mapping[str, Any], analysis: Any) -> Dict[str, Any]:
    """The check for one reflection, in the shape graph state and the timeline keep.

    ``status`` is ``unchecked`` whenever the transcripts could not all be read:
    that is a gap in the record, and must not be reported as a fault in the
    diagnosis.
    """
    try:
        metadata = state.get("metadata") or {}
        incident_id = state.get("incident_id") or metadata.get("incident_id")
        readings = await _load_readings(metadata, incident_id)
        if readings is None:
            return {"status": "unchecked", "reason": "no complete transcript to check against"}
        for report in (state.get("agent_results") or {}).values():
            # The in-state transcript has no runtime notes; the report does.
            readings += readings_from_trace((), report if isinstance(report, str) else "")
        alert = state.get("alert_context")
        alert_text = json.dumps(
            alert.model_dump() if hasattr(alert, "model_dump") else alert or "",
            default=str,
        )
        verdicts = check_citations(
            [item.reference for item in analysis.evidence], readings, alert_text
        )
        return {
            "status": "checked",
            "citations": verdicts,
            "matched": verdicts.count(MATCHED),
            "total": len(verdicts),
        }
    except Exception as exc:  # the check must never cost the diagnosis
        logger.warning("Citations not checked: %s", type(exc).__name__)
        return {"status": "unchecked", "reason": type(exc).__name__}


def ungrounded_reason(metadata: Any) -> Optional[str]:
    """Why no change may run without a person, or None if nothing stands in the way."""
    grounding = metadata.get("evidence_grounding") if isinstance(metadata, Mapping) else None
    if not isinstance(grounding, Mapping) or grounding.get("status") != "checked":
        return None
    if grounding.get("matched"):
        return None
    total = grounding.get("total") or 0
    if not total:
        return "the diagnosis cites no evidence"
    return (
        f"none of the {total} source(s) the diagnosis cites could be found in "
        "what the agent read"
    )

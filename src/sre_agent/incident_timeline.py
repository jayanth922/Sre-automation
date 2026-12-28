#!/usr/bin/env python3

import json
import logging
import re
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select

from backend import crud, database, models

# Safe at module scope: narrative imports nothing that leads back here.
from .narrative import _echoed_alert_claims, join_names
from .narration_grounding import grounding_footnote
from .recent_changes import incident_history_block

logger = logging.getLogger(__name__)

# `single_agent` appears only under the ablation harness's single-agent arm,
# which replaces all four specialists with one investigator. It is labelled so
# that arm still emits a visible finding — an arm whose evidence never reached
# the timeline would be measured on transcript shape rather than on diagnosis.
# It is deliberately absent from VISIBLE_SPECIALIST_ORDER below: production's
# routing queue must not change because a measurement configuration exists.
VISIBLE_SPECIALIST_LABELS = {
    "metrics_agent": "Prometheus Specialist",
    "logs_agent": "Loki Specialist",
    "github_agent": "GitHub Specialist",
    "runbooks_agent": "Runbooks Specialist",
    "single_agent": "Single Investigator",
    "kubernetes_agent": "Kubernetes Specialist",
}

VISIBLE_SPECIALIST_ROLES = {
    "metrics_agent": "prometheus_specialist",
    "logs_agent": "loki_specialist",
    "github_agent": "github_specialist",
    "runbooks_agent": "runbooks_specialist",
    "single_agent": "single_investigator",
}

VISIBLE_SPECIALIST_ORDER = [
    "metrics_agent",
    "logs_agent",
    "github_agent",
    "runbooks_agent",
]


# Lanes whose reports go on the incident timeline: the visible queue plus the
# Kubernetes reader. That lane runs before the supervisor's plan and must stay
# out of VISIBLE_SPECIALIST_ROLES, which decides the plan queue and the step
# pointer. But its report is evidence -- in rehearsal 7 (2026-12-20) it held
# the rollout that explained the alert -- and a finding that never reaches the
# timeline is invisible to the human approver, to a follow-up chat that
# reloads lane results from findings, and to the judge's view of the case.
TIMELINE_SPECIALIST_ROLES = {
    **VISIBLE_SPECIALIST_ROLES,
    "kubernetes_agent": "kubernetes_specialist",
}


def timeline_specialist_role(agent_name: str) -> str:
    return TIMELINE_SPECIALIST_ROLES.get(agent_name, "system")


def internal_agent_name(agent_type: str) -> str:
    mapping = {
        "metrics": "metrics_agent",
        "logs": "logs_agent",
        "github": "github_agent",
        "runbooks": "runbooks_agent",
        "kubernetes": "kubernetes_agent",
        "single": "single_agent",
    }
    return mapping.get(agent_type, agent_type)


def visible_specialist_label(agent_name: str) -> str:
    return VISIBLE_SPECIALIST_LABELS.get(agent_name, agent_name.replace("_", " ").title())


def visible_specialist_role(agent_name: str) -> str:
    return VISIBLE_SPECIALIST_ROLES.get(agent_name, "system")


def filter_visible_specialists(agent_names: Sequence[str]) -> List[str]:
    filtered: List[str] = []
    seen = set()
    for agent_name in agent_names:
        if agent_name in VISIBLE_SPECIALIST_ROLES and agent_name not in seen:
            filtered.append(agent_name)
            seen.add(agent_name)
    return filtered


def infer_visible_specialist_queue(query: str, plan_agents: Sequence[str]) -> List[str]:
    queue = filter_visible_specialists(plan_agents)
    if queue:
        return queue

    normalized_query = re.sub(r"\s+", " ", query.lower())
    heuristics: List[Tuple[Iterable[str], str]] = [
        (("metric", "metrics", "latency", "traffic", "availability", "p95", "prometheus"), "metrics_agent"),
        (("log", "logs", "error", "trace", "exception", "loki"), "logs_agent"),
        (("git", "github", "commit", "pull request", "pr", "deploy", "release", "rollback"), "github_agent"),
        (("runbook", "playbook", "procedure", "escalation", "troubleshoot"), "runbooks_agent"),
    ]

    for keywords, agent_name in heuristics:
        if any(keyword in normalized_query for keyword in keywords):
            queue.append(agent_name)

    if not queue:
        queue = ["metrics_agent", "logs_agent"]

    return filter_visible_specialists(queue)


def _truncate(text: str, max_length: int = 220) -> str:
    cleaned = re.sub(r"\s+", " ", text.strip())
    if len(cleaned) <= max_length:
        return cleaned
    return cleaned[: max_length - 3].rstrip() + "..."


def _clean_public_query(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return "the incident"

    cleaned = re.sub(r"^as the [^,]+,?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^investigate alert:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^investigate:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^follow-up question:?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip(" .:")
    return cleaned or "the incident"


def _confidence_from_response(response: str) -> str:
    """Best-effort confidence label retained only for the structured payload."""
    lower_response = (response or "").lower()
    cleaned = re.sub(r"\s+", " ", lower_response).strip()
    if not cleaned or len(cleaned.split()) <= 2:
        return "low"
    if any(token in cleaned for token in ["high confidence", "very likely", "strong evidence", "clear evidence", "confirmed"]):
        return "high"
    if any(token in cleaned for token in ["uncertain", "maybe", "might", "appears", "suggests", "likely", "no data", "unable"]):
        return "medium"
    return "medium"


def _is_low_information_response(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", (text or "").strip().lower().strip(" .!?:"))
    low_information_markers = {
        "",
        "okay",
        "ok",
        "done",
        "noted",
        "n/a",
        "none",
        "unknown",
        "unclear",
        "still investigating",
        "working on it",
        "no data",
        "no data available",
        "unable to tell",
    }
    return normalized in low_information_markers or len(normalized.split()) <= 2


def _infer_next_step(agent_name: str) -> str:
    # The same for every specialist: what to do with a finding, and whom to
    # ask next, is the supervisor's to decide.
    return "The supervisor weighs this against the other evidence."


def _normalize_specialist_finding(
    agent_name: str, current_query: str, response: str
) -> Dict[str, str]:
    visible_label = visible_specialist_label(agent_name)
    objective = _truncate(
        _clean_public_query(current_query or f"Investigate {visible_label}"), 180
    )
    raw_response = (response or "").strip()
    if _is_low_information_response(raw_response):
        evidence = "No concrete evidence was provided."
        conclusion = "The specialist did not provide a concrete conclusion."
    else:
        evidence = _truncate(raw_response, 240)
        conclusion = _truncate(
            re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", raw_response))[0],
            180,
        )
    return {
        "visible_label": visible_label,
        "objective": objective,
        "evidence": evidence,
        "conclusion": conclusion,
        "confidence": _confidence_from_response(raw_response),
        "confidence_kind": "response_heuristic_qualitative_uncalibrated",
        "recommended_next_step": _infer_next_step(agent_name),
    }


_THRESHOLD_CONTEXT_RE = re.compile(
    r"\b(threshold|trigger(?:s|ed)?|alert(?:s|ed)? at|alert(?:s|ed)? when|"
    r"configured|baseline|target|sla|slo|should be|expected|runbook|"
    r"limit|budget|policy)\b",
    re.IGNORECASE,
)


# The words right in front of a bound: "above 1s", "crossed 1.0s", "> 1".
# Only directly in front, so "2.3s, well above 1s" still reads 2.3s.
_COMPARED_TO_RE = re.compile(
    r"(?:\b(?:above|over|past|beyond|below|under|exceed(?:s|ed|ing)?|"
    r"cross(?:es|ed|ing)?)|[<>≥≤]=?)\s*(?:the\s+|its\s+|a\s+)?[~≈`*]*$",
    re.IGNORECASE,
)
_COMPARED_TO_LOOKBEHIND = 24


# A service or job name next to a figure says what the figure is about.
# On 2026-09-22 the Prometheus lane reported "<other service> p95 flat at
# 0.0095s" as a deliberate control -- it checked a second service to rule out
# a shared dependency, and said so -- alongside the failing service's 1.723s.
# Pooling both under "latency" turned a ruled-out dependency into a
# contradiction. 100 characters is enough to reach back past a PromQL label
# selector to the service name in front of its result.
_ENTITY_RE = re.compile(
    r"(?:job|service|app|container|pod)\s*=\s*[^a-z0-9]{0,2}([a-z0-9][a-z0-9._-]*)"
    r"|\b([a-z0-9][a-z0-9-]*-(?:service|api|db|gateway|worker|cache|queue))\b",
    re.IGNORECASE,
)
_ENTITY_LOOKBEHIND = 100


def _mention_entity(text: str, start: int) -> str:
    """The service a figure belongs to, or "" when the text does not say.

    Unattributed figures share one bucket, so they are still compared with
    each other -- just never with a figure the text explicitly pinned to
    some other service.
    """
    window = text[max(0, start - _ENTITY_LOOKBEHIND): start]
    matches = list(_ENTITY_RE.finditer(window))
    if not matches:
        return ""
    last = matches[-1]
    return (last.group(1) or last.group(2) or "").lower()


def _mention_kind(
    text: str, start: int, end: int, value_start: Optional[int] = None
) -> str:
    """Classify a numeric mention as a configured 'threshold' or an
    'observed' measurement, based on nearby context words, so a runbook's
    documented threshold isn't treated as conflicting with an actually
    observed value for the same metric.

    A figure something is compared to ("climbed above 1s") is 'compared': it
    marks a line, and it also says where the readings were."""
    window = text[max(0, start - 40): end + 10]
    if _THRESHOLD_CONTEXT_RE.search(window):
        return "threshold"
    if value_start is not None and _COMPARED_TO_RE.search(
        text[max(0, value_start - _COMPARED_TO_LOOKBEHIND): value_start]
    ):
        return "compared"
    return "observed"


def _extract_numeric_fact_mentions(
    text: str,
) -> Dict[str, List[Tuple[str, str, str]]]:
    patterns = {
        "error rate": [
            r"(?:error rate|errors?)\D{0,24}(\d+(?:\.\d+)?%)",
            r"(\d+(?:\.\d+)?%)\D{0,24}(?:error rate|errors?)",
        ],
        # Minute-and-above durations are deliberately absent: next to the word
        # "latency" they are almost always the *window* being described ("p90
        # latency over the last 10 min"), not a reading. Treating one as a
        # measurement made a query window conflict with the query's own
        # duration and buried a correct root cause under "facts are
        # inconsistent".
        "latency": [
            r"(?:latency|response time|p50|p90|p95|p99)\D{0,24}(\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds))\b",
            r"(\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds))\b\D{0,24}(?:latency|response time|p50|p90|p95|p99)",
        ],
        "cpu": [
            r"(?:cpu(?: usage| utilization)?|cpu)\D{0,24}(\d+(?:\.\d+)?%)",
            r"(\d+(?:\.\d+)?%)\D{0,24}(?:cpu(?: usage| utilization)?|cpu)",
        ],
        "memory": [
            r"(?:memory(?: usage| utilization)?|memory|mem)\D{0,24}(\d+(?:\.\d+)?%)",
            r"(\d+(?:\.\d+)?%)\D{0,24}(?:memory(?: usage| utilization)?|memory|mem)",
        ],
    }
    facts: Dict[str, List[Tuple[str, str, str]]] = {}
    for label, label_patterns in patterns.items():
        seen: set = set()
        mentions: List[Tuple[str, str, str]] = []
        for pattern in label_patterns:
            for match in re.finditer(pattern, text or "", flags=re.IGNORECASE):
                value = re.sub(r"\s+", " ", match.group(1).strip().lower())
                kind = _mention_kind(
                    text or "", match.start(), match.end(), match.start(1)
                )
                entity = _mention_entity(text or "", match.start())
                if (value, kind, entity) not in seen:
                    seen.add((value, kind, entity))
                    mentions.append((value, kind, entity))
        if mentions:
            facts[label] = mentions
    return facts


_SECONDS_PER_UNIT = {
    "ms": 0.001,
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
}
_NUMBER_AND_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z%]*)$")


def _canonical_fact_value(label: str, value: str) -> str:
    """Comparison form of a numeric mention.

    "2000 ms" and "2s" are one measurement spelled two ways, not two
    conflicting readings; compare on the canonical form and report the
    spelling the source actually used."""
    match = _NUMBER_AND_UNIT_RE.match(value.strip().lower())
    if not match:
        return value
    number = float(match.group(1))
    unit = match.group(2)
    if label == "latency" and unit in _SECONDS_PER_UNIT:
        return f"{number * _SECONDS_PER_UNIT[unit]:g}s"
    if unit == "%":
        return f"{number:g}%"
    return value


# Two readings of one metric taken minutes apart are one fact, not two. An
# incident metric that moves is the normal case: on 2026-09-22 the same db
# p90 was quoted as 1.723s at the alert stamp and 1.895s at the next check,
# and calling that pair "unreconciled" told the agent to distrust a
# measurement it had made correctly, which cost the run its remediation. A
# figure differing by more than this factor is a different fact; one
# differing by less is the same fact, drifting. The cost here is asymmetric
# -- a missed 1.8x disagreement understates uncertainty in one sentence,
# while a false one stopped a whole remediation -- so this is deliberately
# permissive.
_FACT_AGREEMENT_RATIO = 2.0


def _fact_magnitude(canonical: str) -> Optional[float]:
    match = _NUMBER_AND_UNIT_RE.match(canonical.strip().lower())
    return float(match.group(1)) if match else None


def _observed_values(
    label: str, mentions: List[Tuple[str, str, str]]
) -> Dict[str, Dict[str, str]]:
    """One source's observed readings for one label, per entity measured."""
    observed: Dict[str, Dict[str, str]] = {}
    for value, kind, entity in mentions:
        if kind == "threshold":
            continue
        observed.setdefault(entity, {}).setdefault(
            _canonical_fact_value(label, value), value
        )
    return observed


def _known_bounds(texts: Sequence[str]) -> Dict[str, set]:
    """Every figure some text calls a threshold, per label, canonical form.

    A lane quotes the alert's own line in passing ("p90 sat at 1.0s and up")
    without a word that marks it as a line. On 2026-12-27 that 1.0s was pooled
    with the 2.3s two lanes had measured, and a correct report was published
    with "unreconciled figures" under it, twice.
    """
    bounds: Dict[str, set] = {}
    for text in texts:
        for label, mentions in _extract_numeric_fact_mentions(text).items():
            for value, kind, _entity in mentions:
                if kind != "observed":
                    bounds.setdefault(label, set()).add(
                        _canonical_fact_value(label, value)
                    )
    return bounds


def _reading_span(observed: Dict[str, str]) -> Optional[Tuple[float, float]]:
    """The interval one source's readings cover, canonical units."""
    magnitudes = [
        magnitude
        for magnitude in (_fact_magnitude(value) for value in observed)
        if magnitude is not None
    ]
    if not magnitudes:
        return None
    return (min(magnitudes), max(magnitudes))


def _spans_agree(
    left: Optional[Tuple[float, float]], right: Optional[Tuple[float, float]]
) -> bool:
    """Whether two sources can be describing one fact.

    A source that narrates a series ("0.022s pre-fault, 1.723s at the
    alert") asserts an interval, not a point. Two intervals that overlap,
    or sit within _FACT_AGREEMENT_RATIO of each other, are reconcilable.
    """
    if left is None or right is None:
        return True
    lower, upper = (left, right) if left[0] <= right[0] else (right, left)
    if upper[0] <= lower[1]:
        return True
    if lower[1] <= 0:
        return upper[0] <= 0
    return upper[0] / lower[1] <= _FACT_AGREEMENT_RATIO


def _detect_conflicting_numeric_facts(
    texts: Sequence[str],
    *,
    alert_text: str = "",
) -> Dict[str, List[str]]:
    """Flag a label only when two investigating sources genuinely disagree.

    A conflict requires two sources that measured the same label on the
    same service and whose readings cannot be reconciled as one moving
    fact. Five things are deliberately not conflicts:

    * A runbook-quoted threshold or configured limit. It describes a bound,
      not a reading (see ``_mention_kind``), and stays one where another
      source repeats the figure without saying so (see ``_known_bounds``).

    * Two figures measured on different services. A lane that checks a
      second service to rule out a shared dependency is doing its job, not
      contradicting the first (see ``_mention_entity``).

    * Readings within ``_FACT_AGREEMENT_RATIO`` of each other, or whose
      ranges overlap. A metric that moved during the incident is one fact
      observed twice (see ``_spans_agree``).

    * A spread *within* one source. A specialist reporting "db p90 rose
      from 0.022s pre-fault to 1.723s at the alert to 1.895s now" is
      narrating one series, not contradicting itself. An incident metric
      that moves is the normal case; pooling its samples and calling the
      range an inconsistency describes almost every real incident.

    * The alert's own prose. ``annotations.summary`` is a static,
      human-authored string in the rule file. On 2026-09-22 it said "query
      latency at 2.1s" while the lane measured 1.723s rising to 1.895s, and
      comparing the two manufactured a contradiction out of the alert's
      wording — which drove severity down and stopped the agent acting on
      a measurement it had made correctly. Alert figures are still listed
      when a conflict exists, so the operator sees the trigger value; they
      just cannot create one on their own.
    """
    bounds = _known_bounds([*texts, alert_text])
    per_bucket: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
    for text in texts:
        for label, mentions in _extract_numeric_fact_mentions(text).items():
            for entity, observed in _observed_values(label, mentions).items():
                per_bucket.setdefault((label, entity), []).append(observed)

    from_alert: Dict[str, Dict[str, str]] = {}
    for label, mentions in _extract_numeric_fact_mentions(alert_text).items():
        for observed in _observed_values(label, mentions).values():
            for canonical, value in observed.items():
                from_alert.setdefault(label, {}).setdefault(canonical, value)

    disputed: Dict[str, Dict[str, str]] = {}
    for (label, _entity), sources in per_bucket.items():
        readings = [
            {
                canonical: value
                for canonical, value in observed.items()
                if canonical not in bounds.get(label, ())
            }
            for observed in sources
        ]
        # Both ways, because a figure may be a bound and a reading at once:
        # taking it out must settle a disagreement, never start one.
        as_written = [_reading_span(observed) for observed in sources]
        without_bounds = [_reading_span(observed) for observed in readings]
        disagree = any(
            not _spans_agree(as_written[i], as_written[j])
            and not _spans_agree(without_bounds[i], without_bounds[j])
            for i in range(len(sources))
            for j in range(i + 1, len(sources))
        )
        if not disagree:
            continue
        reported = disputed.setdefault(label, {})
        for observed in readings:
            for canonical, value in observed.items():
                reported.setdefault(canonical, value)

    for label, reported in disputed.items():
        for canonical, value in from_alert.get(label, {}).items():
            reported.setdefault(canonical, value)
    return {label: list(reported.values()) for label, reported in disputed.items()}


def _alert_context_to_text(alert_context: Any) -> str:
    if not alert_context:
        return ""

    if isinstance(alert_context, dict):
        alert_name = alert_context.get("alert_name", "")
        severity = alert_context.get("severity", "")
        annotations = alert_context.get("annotations", {}) or {}
    else:
        alert_name = getattr(alert_context, "alert_name", "")
        severity = getattr(alert_context, "severity", "")
        annotations = getattr(alert_context, "annotations", {}) or {}

    annotation_summary = annotations.get("summary", "") if isinstance(annotations, dict) else ""
    annotation_description = annotations.get("description", "") if isinstance(annotations, dict) else ""

    parts = [part for part in [alert_name, severity, annotation_summary, annotation_description] if part]
    return " ".join(parts)


def build_supervisor_plan_content(
    query: str,
    plan: Dict[str, Any],
    visible_queue: Sequence[str],
    *,
    narrative: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Build the timeline event for the supervisor's initial investigation plan.

    When the caller has produced a conversational `narrative`, that text becomes
    the visible chat content. Otherwise we fall back to a short one-liner so the
    chat never displays a robotic key/value template.
    """
    visible_labels = [visible_specialist_label(agent_name) for agent_name in visible_queue]
    clean_objective = _clean_public_query(query)

    if narrative and narrative.strip():
        content = narrative.strip()
    elif visible_labels:
        first = visible_labels[0]
        content = (
            f"Got the page on {clean_objective}. I'm pulling in "
            f"{', '.join(visible_labels)} — starting with {first}."
        )
    else:
        content = f"Got the page on {clean_objective}. Triaging now."

    payload = {
        "query": query,
        "objective": clean_objective,
        "plan": plan,
        "visible_queue": list(visible_queue),
        "specialist_labels": visible_labels,
    }
    return content, payload


def build_supervisor_decision_content(
    next_agent: str,
    reasoning: str,
    remaining_agents: Sequence[str],
    *,
    narrative: Optional[str] = None,
    team: Sequence[str] = (),
) -> Tuple[str, Dict[str, Any]]:
    """Build the timeline event for a supervisor handoff.

    ``team`` names the specialists when several start together.
    """
    if team:
        visible_label = join_names([visible_specialist_label(name) for name in team])
    elif next_agent != "aggregate":
        visible_label = visible_specialist_label(next_agent)
    else:
        visible_label = "Supervisor (synthesis)"
    remaining_labels = [visible_specialist_label(agent_name) for agent_name in remaining_agents]

    if narrative and narrative.strip():
        content = narrative.strip()
    elif next_agent == "aggregate":
        content = "Alright, the team's reported back. Let me pull this together."
    else:
        content = f"{visible_label}, can you take this one? {reasoning}".strip()

    payload = {
        "next_agent": next_agent,
        "reasoning": reasoning,
        "remaining_agents": list(remaining_agents),
        "remaining_labels": remaining_labels,
        "next_label": visible_label,
    }
    if team:
        payload["next_agents"] = list(team)
    return content, payload


# A report shown without a narrator is shown as it was written, up to here.
READABLE_REPORT_MAX_CHARS = 2400
_HEADING_RE = re.compile(r"^#{1,6}\s+")
# What a specialist could not do is not what it found. Reports open with it
# because the runbook's steps start in another specialist's tools.
_CAPABILITY_GAP_RE = re.compile(
    r"^[\s#>*_`-]*(?:capability gaps?\b|"
    r"(?:runbook )?steps? i (?:cannot|can't|could not) (?:execute|run)\b|"
    r"i (?:do not|don't) have (?:the capability|a metrics|metrics|a prometheus)\b)",
    re.IGNORECASE,
)


def _readable_report(raw: str, limit: int = READABLE_REPORT_MAX_CHARS) -> str:
    """The findings of a report, in its own words and with its line breaks.

    The report used to be flattened to one line and cut at 600 characters,
    which for the cluster read was its title, a paragraph on the tools it
    lacks, and half a sentence of the first finding.
    """
    blocks = [block.strip() for block in re.split(r"\n\s*\n", raw) if block.strip()]
    kept: List[str] = []
    skipping_section = False
    for index, block in enumerate(blocks):
        first_line = block.splitlines()[0]
        is_heading = bool(_HEADING_RE.match(first_line))
        if _CAPABILITY_GAP_RE.match(first_line):
            # A headed gap runs to the next heading; an unheaded one is itself.
            skipping_section = is_heading
            continue
        if is_heading:
            skipping_section = False
            if index == 0:
                # The report's own title repeats the alert and the namespace.
                block = "\n".join(block.splitlines()[1:]).strip()
                if not block:
                    continue
        if skipping_section:
            continue
        kept.append(_HEADING_RE.sub("### ", block))
    text = "\n\n".join(kept).strip() or raw.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind("\n\n"), cut.rfind(". ") + 1, cut.rfind(".\n") + 1)
    if end < limit // 2:
        end = cut.rfind(" ")
    return cut[:end].rstrip() + "\n\n(The full report is kept with this finding.)"


def build_specialist_finding_content(
    agent_name: str,
    current_query: str,
    response: str,
    *,
    narrative: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Build the timeline event for a specialist finding.

    The visible chat content is the conversational `narrative` produced by the
    narrator (or, in fallback, a clean snippet of the raw response).

    `response` is stored as given, line breaks included: follow-up chat and the
    calibration judge read it back as what this specialist found. Bounding it is
    the caller's job, so that the record is the text the diagnosis was written
    from and not a shorter one. It used to keep the first 8000 characters, and a
    report ends with the runtime's own readings.
    """
    normalized = _normalize_specialist_finding(agent_name, current_query, response)
    visible_label = normalized["visible_label"]
    objective = normalized["objective"]
    raw_response = (response or "").strip()

    if narrative and narrative.strip():
        content = narrative.strip()
    elif _is_low_information_response(raw_response):
        content = "\n".join(
            [
                f"{visible_label} finding",
                f"- objective: {objective}",
                f"- evidence: {normalized['evidence']}",
                f"- conclusion: {normalized['conclusion']}",
                "- response-confidence heuristic "
                f"(qualitative, uncalibrated): {normalized['confidence']}",
                f"- recommended next step: {normalized['recommended_next_step']}",
            ]
        )
    elif raw_response:
        content = _readable_report(raw_response)
    else:
        content = f"{visible_label} here — I didn't get any usable output from my tools on that one."

    payload = {
        "agent_name": agent_name,
        "speaker_role": visible_specialist_role(agent_name),
        **normalized,
        "raw_response": raw_response,
    }
    return content, payload


def build_supervisor_summary_content(
    final_response: str,
    agent_results: Dict[str, Any],
    query: str = "",
    alert_context: Any = None,
    *,
    narrative: Optional[str] = None,
    incident_status: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Build the timeline event for the supervisor's final synthesis.

    Priority for the visible chat content:
        1. `narrative` — a conversational, multi-section synthesis produced by
           the narrator (TL;DR / What we saw / Root cause / Why / Next steps).
        2. `final_response` — whatever the supervisor's aggregator produced.
        3. A minimal fallback string.

    The structured payload always lists the specialists that were invoked and
    the cleaned alert text so downstream consumers can render their own views.
    Internal investigators (the Kubernetes prescan) informed the synthesis but
    are not chat participants, so they are named in `internal_evidence_sources`
    rather than rendered as specialist cards — present in the record, absent
    from the cast.
    """
    objective = _truncate(_clean_public_query(query), 180) if query else "the incident"
    alert_text = _alert_context_to_text(alert_context)
    visible_results = {
        name: response
        for name, response in agent_results.items()
        if name in VISIBLE_SPECIALIST_ROLES
    }
    internal_sources = [
        name for name in agent_results if name not in VISIBLE_SPECIALIST_ROLES
    ]
    normalized_findings = [
        _normalize_specialist_finding(agent_name, query, str(response))
        for agent_name, response in visible_results.items()
        if response
    ]
    conflicts = _detect_conflicting_numeric_facts(
        [str(response) for response in agent_results.values() if response],
        alert_text=alert_text,
    )

    if narrative and narrative.strip():
        content = narrative.strip()
    elif final_response and final_response.strip():
        content = final_response.strip()
    else:
        content = (
            f"Wrapping up on {objective}. The specialists didn't return enough "
            "evidence for a confident root cause yet — happy to dig further if "
            "you point me at a specific signal."
        )

    if conflicts:
        # A disagreement between two quoted numbers is a caveat on the
        # synthesis, not a reason to delete it. Replacing the whole wrap-up
        # with a "reconcile the data" stub threw away a correct, evidence-
        # backed root cause the specialists had already agreed on, and told
        # the on-call the opposite of what the thread above them said.
        conflict_text = ", ".join(
            f"{label}: {', '.join(values)}" for label, values in conflicts.items()
        )
        content = "\n".join(
            [
                content,
                "",
                "---",
                f"⚠️ **Unreconciled figures — {conflict_text}.** The available "
                "facts are inconsistent on those values, so treat none of them "
                "as a settled number until the sources are reconciled.",
            ]
        )

    # Figures and consequences the alert's prose asserts and a specialist
    # merely repeats. The narrator is told about these and told not to
    # present them as findings, and it does anyway: on d3ca5138's real
    # evidence, eight of eight replays wrote "past the 256 Mi pod limit"
    # and "appears to have hit an OOMKill" — the live limit is 768Mi and
    # the container has never been OOMKilled. A prompt rule is an argument
    # with a model; the correction underneath it is not, so the on-call
    # gets the caveat whether or not the narration cooperated.
    echoed = _echoed_alert_claims(alert_context, agent_results)
    if echoed:
        content = "\n".join(
            [
                content,
                "",
                "---",
                f"⚠️ **Carried over from the alert text, not measured — "
                f"{', '.join(echoed)}.** Those appear in this alert's own "
                "`summary`/`description` *and* in a specialist's report, so "
                "the specialist is quoting the rule file back, not "
                "confirming it. Alert prose goes stale: verify against the "
                "live system (`kubectl describe pod` for a kill or restart, "
                "the deployment's `resources.limits` for a limit) before "
                "acting on any of them.",
            ]
        )

    # The aggregate is another model-authored narration surface. Keep its
    # wording intact, but append the same status-derived correction used by
    # follow-up answers when a caller has the durable incident status.
    footnote = grounding_footnote(content, incident_status)
    if footnote:
        content = "\n".join([content, "", "---", footnote])

    payload = {
        "source": "supervisor.aggregate_responses",
        "specialists_invoked": list(visible_results.keys()),
        "internal_evidence_sources": internal_sources,
        "objective": objective,
        "alert_context": alert_text or None,
        "normalized_findings": normalized_findings,
        "conflicting_numeric_facts": conflicts,
        "raw_final_response": (final_response or "").strip(),
        "incident_status": incident_status or None,
        "grounding_footnote": footnote,
    }
    return content, payload


def build_supervisor_direct_answer_content(
    question: str,
    answer: str,
    basis: str,
    *,
    narrative: Optional[str] = None,
    incident_status: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Build the timeline event for a supervisor direct answer (follow-up Q&A).

    `narrative`, when supplied, is the conversational reply that should be
    shown in the chat. Otherwise we fall back to whatever `answer` text the
    caller already produced.

    `incident_status` is the incident's recorded status, and it grounds the
    reply: see `narration_grounding`. This is the same technique the
    echoed-alert-claims caveat above uses, for the same reason — the model is
    told the status and narrates a different one anyway, and in a follow-up
    answer that is the difference between the on-call replying `approve fix`
    and the on-call waiting for an automation that is not coming.
    """
    if narrative and narrative.strip():
        content = narrative.strip()
    else:
        content = answer.strip() or "I can answer that directly."

    footnote = grounding_footnote(content, incident_status)
    if footnote:
        content = "\n".join([content, "", "---", footnote])

    payload = {
        "mode": "direct_answer",
        "question": question,
        "answer": content,
        "basis": basis,
        "incident_status": incident_status or None,
        "grounding_footnote": footnote,
    }
    return content, payload


def build_supervisor_revised_plan_content(
    question: str,
    revised_queue: Sequence[str],
    reason: str,
    *,
    narrative: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    labels = [visible_specialist_label(agent_name) for agent_name in revised_queue]
    if narrative and narrative.strip():
        content = narrative.strip()
    elif labels:
        content = (
            f"Got it — re-prioritising. I'll run {', '.join(labels)} next based on "
            f"your input ({reason})."
        )
    else:
        content = (
            f"Got it — I'll keep this in mind for the next checkpoint ({reason})."
        )
    payload = {
        "mode": "revised_plan",
        "question": question,
        "revised_queue": list(revised_queue),
        "reason": reason,
        "specialist_labels": labels,
    }
    return content, payload


async def emit_timeline_event(
    incident_id: Optional[str],
    event_type: str,
    speaker_role: str,
    title: str,
    content: str,
    payload: Optional[Dict[str, Any]] = None,
    in_slack: bool = False,
):
    """Record one step and show it live. ``in_slack`` says the caller already
    posted it to the incident's thread, so nothing posts it a second time."""
    if not incident_id:
        return None

    try:
        incident_uuid = uuid.UUID(str(incident_id))
        async with database.AsyncSessionLocal() as db:
            event = await crud.create_incident_timeline_event(
                db,
                incident_uuid,
                event_type=event_type,
                speaker_role=speaker_role,
                title=title,
                content=content,
                payload=payload,
            )
        # Push the event to the live bus so WebSocket subscribers (dashboard)
        # see the conversation update in real time. Best-effort, non-fatal.
        try:
            from .live_events import publish_incident_event

            await publish_incident_event(
                str(incident_id), "timeline",
                {
                    "event_type": event_type,
                    "speaker_role": speaker_role,
                    "title": title,
                    "content": content,
                    "in_slack": in_slack,
                },
            )
        except Exception as pub_err:
            logger.debug(f"live publish skipped: {pub_err}")
        return event
    except Exception as e:
        logger.warning(f"Failed to emit timeline event {event_type} for {incident_id}: {e}")
        return None


def truncate_for_timeline(text: str, limit: int = 4000) -> str:
    """Cap diff/log text before it goes into a timeline event payload — these
    are stored in Postgres and pushed over WebSocket, so an unbounded sandbox
    log or actor transcript must not balloon either.
    """
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated, {len(text) - limit} more characters]"


async def emit_trace_step_event(
    incident_id: Optional[str],
    workflow_id: str,
    source: str,
    step: str,
    status: str,
    detail: str = "",
    **extra: Any,
) -> None:
    """Step-level execution-trace event — CI-log style progress (cloning,
    running the actor, provisioning a sandbox stage) that happens *between*
    the gate PENDING/APPROVED bubbles emit_gate_event_activity posts, where
    the on-call currently sees nothing while a remediation is actually
    running. Rendered as a trace block, not a chat bubble, by the dashboard.
    """
    payload: Dict[str, Any] = {"source": source, "step": step, "status": status, "workflow_id": workflow_id}
    payload.update(extra)
    await emit_timeline_event(
        incident_id,
        event_type="trace_step",
        speaker_role="executor",
        title=step.replace("_", " ").title(),
        content=detail,
        payload=payload,
    )


async def load_pending_human_events(incident_id: Optional[str], limit: int = 1):
    if not incident_id:
        return []

    try:
        incident_uuid = uuid.UUID(str(incident_id))
        async with database.AsyncSessionLocal() as db:
            return await crud.get_pending_human_timeline_events(db, incident_uuid, limit=limit)
    except Exception as e:
        logger.warning(f"Failed to load pending human events for {incident_id}: {e}")
        return []


async def mark_human_event_handled(incident_id: Optional[str], event_id: Optional[str]) -> None:
    if not incident_id or not event_id:
        return

    try:
        event_uuid = uuid.UUID(str(event_id))
        async with database.AsyncSessionLocal() as db:
            await crud.mark_incident_timeline_event_handled(db, event_uuid)
    except Exception as e:
        logger.warning(f"Failed to mark human event handled for {incident_id}/{event_id}: {e}")


# ---------------------------------------------------------------------------
# Cross-turn context loader (used by follow-ups)
# ---------------------------------------------------------------------------


# What moved an incident, as opposed to what was found or said about it.
_PROGRESS_EVENT_TYPES = frozenset(
    {
        "act",
        "alert_refired",
        "alert_resolved",
        "approval",
        "approval_declined",
        "approval_expired",
        "approval_granted",
        "correlated_alert_folded",
        "incident_resolved",
        "investigation_cancelled",
        "remediation_interrupted",
        "system_event",
    }
)
_PROGRESS_LINE_MAX_CHARS = 900
# The closing report names every command that ran and what is left to do.
_PROGRESS_REPORT_MAX_CHARS = 2500
_MAX_PROGRESS_LINES = 30


def _event_clock(event: Any) -> str:
    created_at = getattr(event, "created_at", None)
    return created_at.strftime("%Y-%m-%d %H:%M:%S UTC") if created_at else ""


def _progress_line(event: Any) -> Optional[str]:
    """One dated line for an event that moved the incident, else None."""
    is_report = (
        event.event_type == "assistant_message"
        and (getattr(event, "title", "") or "") == "Resolution"
    )
    if not is_report and event.event_type not in _PROGRESS_EVENT_TYPES:
        return None
    limit = _PROGRESS_REPORT_MAX_CHARS if is_report else _PROGRESS_LINE_MAX_CHARS
    text = _truncate(re.sub(r"\s+", " ", event.content or "").strip(), limit)
    title = (getattr(event, "title", "") or event.event_type).strip()
    return f"- {_event_clock(event) or 'time not recorded'}: {title}. {text}".rstrip()


def _join_reports(reports: Sequence[Tuple[str, str]]) -> str:
    """Every report one specialist filed, oldest first.

    A second round is asked not to repeat the first, so its report alone reads
    as if the first had never measured anything.
    """
    if len(reports) == 1:
        return reports[0][1]
    return "\n\n".join(
        f"[Report {number} of {len(reports)}"
        + (f", {clock}" if clock else "")
        + f"]\n{text}"
        for number, (clock, text) in enumerate(reports, 1)
    )


def merge_follow_up_findings(
    recorded: Dict[str, str], fresh: Dict[str, Any]
) -> Dict[str, Any]:
    """The incident's findings plus this turn's, without losing either.

    A follow-up's specialist run used to replace what the same specialist had
    reported during the investigation.
    """
    merged: Dict[str, Any] = dict(recorded or {})
    for agent_name, report in (fresh or {}).items():
        earlier = merged.get(agent_name)
        text = report if isinstance(report, str) else str(report or "")
        if not earlier:
            merged[agent_name] = report
        elif text.strip() and text.strip() not in earlier:
            merged[agent_name] = f"{earlier}\n\n[Newest report, from this question]\n{text}"
    return merged


async def load_incident_chat_context(incident_id: Optional[str]) -> Dict[str, Any]:
    """Reload the conversational context for an incident from the database.

    Returned dict (all keys always present, may be empty):
        objective:       The incident title (also useful as a query stand-in).
        incident_status: e.g. "OPEN", "INVESTIGATING", "RESOLVED".
        alert_context:   A best-effort dict shaped like the original alert
                         payload (alert_name, severity, summary, ...).
        agent_results:   {agent_name: raw_response} reconstructed from prior
                         "finding" timeline events. Uses the structured
                         payload's `raw_response` when available, falling back
                         to the visible content otherwise. A specialist that
                         reported more than once has every report here, each
                         headed with its time.
        tool_failures:   {agent_name: [{"tool", "error"}, ...]} reconstructed
                         from the same "finding" events' `tool_failures`
                         payload — real ToolMessage.status=="error" failures,
                         not text-sniffed. Lets follow-up chat keep telling
                         genuine tooling bugs apart from the investigated
                         service's own errors after the live graph state is gone.
        prior_summary:   The most recent supervisor "summary" event content.
        progress:        One dated line for each thing that moved the
                         incident: the approval, what ran, the recovery. Oldest
                         first. The findings never mention any of these.
        recent_changes:  What Sentinel changed on this cluster lately and the
                         earlier incidents of this alert, ready for a prompt.
                         "" when there is neither.
        recent_turns:    The last N {"role": "user"|"assistant", "content"}
                         chat turns, oldest first, so the narrator can resolve
                         follow-up references ("it", "that") across the
                         actual conversation, not just investigation state.

    This is what the supervisor needs to answer follow-up questions in the
    same incident thread without re-running the whole investigation graph.
    """
    empty = {
        "objective": "",
        "incident_status": "",
        "alert_context": {},
        "agent_results": {},
        "tool_failures": {},
        "prior_summary": "",
        "progress": [],
        "recent_changes": "",
        "recent_turns": [],
    }
    if not incident_id:
        return empty

    try:
        incident_uuid = uuid.UUID(str(incident_id))
    except (ValueError, TypeError):
        return empty

    try:
        async with database.AsyncSessionLocal() as db:
            incident = await db.get(models.Incident, incident_uuid)
            if incident is None:
                return empty

            events = await crud.get_incident_timeline_events(db, incident_uuid)
            recent_turns = await crud.get_recent_timeline_turns(db, incident_uuid)
    except Exception as e:
        logger.warning(f"Failed to load incident chat context for {incident_id}: {e}")
        return empty

    objective = incident.title or "the incident"
    incident_status = ""
    if incident.status is not None:
        incident_status = (
            incident.status.value if hasattr(incident.status, "value") else str(incident.status)
        )

    reports: Dict[str, List[Tuple[str, str]]] = {}
    tool_failures: Dict[str, List[Dict[str, str]]] = {}
    progress: List[str] = []
    prior_summary: str = incident.summary or ""
    alert_context: Dict[str, Any] = {
        "alert_name": incident.title,
        "severity": (
            incident.severity.value if hasattr(incident.severity, "value") else str(incident.severity)
        )
        if incident.severity is not None
        else "",
    }
    if incident.description:
        alert_context["description"] = incident.description

    for event in events:
        payload: Dict[str, Any] = {}
        if event.payload_json:
            try:
                parsed = json.loads(event.payload_json)
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = {}

        if event.event_type == "finding":
            agent_name = payload.get("agent_name")
            raw_response = payload.get("raw_response") or event.content or ""
            if agent_name:
                filed = reports.setdefault(agent_name, [])
                if raw_response not in [text for _clock, text in filed]:
                    filed.append((_event_clock(event), raw_response))
                event_failures = payload.get("tool_failures")
                if isinstance(event_failures, list) and event_failures:
                    tool_failures.setdefault(agent_name, []).extend(event_failures)
        elif event.event_type == "summary":
            prior_summary = event.content or prior_summary
            payload_alert = payload.get("alert_context")
            if isinstance(payload_alert, dict):
                merged = {**alert_context, **payload_alert}
                alert_context = {k: v for k, v in merged.items() if v}
        elif event.event_type == "plan":
            plan_payload = payload.get("plan")
            if isinstance(plan_payload, dict):
                alert_context.setdefault("plan_reasoning", plan_payload.get("reasoning", ""))

        line = _progress_line(event)
        if line:
            progress.append(line)

    return {
        "objective": objective,
        "incident_status": incident_status,
        "alert_context": alert_context,
        "agent_results": {
            agent_name: _join_reports(filed) for agent_name, filed in reports.items()
        },
        "tool_failures": tool_failures,
        "prior_summary": prior_summary,
        "progress": progress[-_MAX_PROGRESS_LINES:],
        "recent_changes": await incident_history_block(incident_uuid),
        "recent_turns": recent_turns,
    }

#!/usr/bin/env python3
"""
ACT phase orchestration — the pure glue between DECIDE and execution.

``build_act_report(state)`` is the testable core that the LangGraph ``act_gate``
node wraps. Given the graph state (which, when the planner path is active,
contains a ``remediation_plan``), it:

    1. extracts incident signals from the alert + investigation results,
    2. classifies severity (severity_engine),
    3. gates the whole plan (policy_gate),
    4. dry-run-executes the autonomous actions (executor),

and returns a structured, serializable ``ActReport``. It performs no DB or LLM
calls, so it is fully unit-testable; the graph node adds only timeline emission.

Everything here is duck-typed (dict *or* pydantic object) so it works both with
the real ``AgentState`` / ``RemediationPlan`` and with lightweight test doubles.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass, field, is_dataclass, replace as dataclass_replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

from .ablation import current_ablation
from .confidence_calibration import (
    ConfidenceCalibrationError,
    calibrate_confidence,
    load_calibration_artifact,
)
from .evidence_contract import (
    ALIASES_OF,
    METRIC_NAMES,
    SEVERITY_METRICS,
    EvidenceContractError,
    EvidenceRecord,
    canonical_metric,
    coerce_metric,
)
from .evidence_grounding import ungrounded_reason
from .execution_context import ExecutionContext
from .executor import (
    EXECUTOR_TOOL_MAP,
    NON_MUTATING_ACTIONS,
    NOTIFY_ONLY_ACTIONS,
    Executor,
    build_command,
    live_tool_for_action,
    missing_capability_reason,
    withheld_mutations,
    write_target,
)
from .mutation_gateway import (
    ESCALATING_REJECTIONS,
    MutationGateContext,
    MutationRejected,
    authorize_and_execute,
)
from .policy_gate import (
    AutonomyDecision,
    decide_plan,
    diagnosed_dependency_outage,
    diagnosed_memory_leak,
    unfit_remedy_reason,
)
from .write_preconditions import addresses_pod
from .write_target import changed_write_target
from .severity_engine import (
    EvidenceLink,
    IncidentSignals,
    SeverityAssessment,
    classify_severity,
    evidence,
    severity_words,
)

logger = logging.getLogger(__name__)

_PLAN_DECISION_WORDS = {
    AutonomyDecision.AUTONOMOUS: "The plan may run without asking.",
    AutonomyDecision.REQUIRES_APPROVAL: "The plan needs a person's approval.",
    AutonomyDecision.BLOCKED: "Policy blocks the plan.",
}

_RISK_BY_LEVEL = {"low": 2.0, "medium": 5.0, "high": 8.0}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` from a dict or an attribute from an object."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _with_target(action: Any, target: str) -> Any:
    """Return a copy of ``action`` with ``.target`` overridden.

    Tolerates pydantic models (real ``RemediationAction``), dataclasses and
    plain dicts (test doubles), and generic objects.
    """
    if isinstance(action, dict):
        return {**action, "target": target}
    if is_dataclass(action) and not isinstance(action, type):
        return dataclass_replace(action, target=target)
    if hasattr(action, "model_copy"):
        return action.model_copy(update={"target": target})
    if hasattr(action, "copy"):
        try:
            return action.copy(update={"target": target})
        except TypeError:
            pass
    clone = copy.copy(action)
    try:
        clone.target = target
    except Exception:
        return action
    return clone


def _as_float(value: Any) -> Optional[float]:
    """Numeric parse for values that are not severity metrics.

    Metric coercion belongs to `evidence_contract.coerce_metric`, which knows
    each metric's declared type. This one survives for the reflector's raw
    confidence, which is not evidence and has no entry in that registry.
    """
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _prometheus_scalar(node: Any) -> Any:
    """The single number inside a Prometheus instant-query envelope, or None.

    A metric-named key does not always point at a number. The Prometheus MCP
    wraps each golden signal as ``{"query": …, "value": <capped vector>}``,
    and the capped vector is itself ``{"result": [ …series… ], …}`` with the
    sample as ``[timestamp, "0.42"]``. The number is real; it is just three
    layers down, so a walker looking only for scalars found nothing.

    Unwrapped only when the answer is unambiguous. Zero series is not a
    measurement, and several series are several different measurements —
    picking one would be a guess presented as evidence, so both stay None.
    A query the MCP reports as failed (`error`) is likewise not evidence.
    """
    if not isinstance(node, dict) or "error" in node:
        return None
    inner = node.get("value", node)
    if isinstance(inner, (int, float, str)):
        return inner
    envelope = inner if isinstance(inner, dict) else {"result": inner}
    series = envelope.get("result")
    if not isinstance(series, list) or len(series) != 1:
        return None
    sample = series[0].get("value") if isinstance(series[0], dict) else None
    if isinstance(sample, (list, tuple)) and len(sample) == 2:
        return sample[1]
    return None


def _walk_metrics(obj: Any) -> Dict[str, Any]:
    """Collect known metric keys from nested investigation payloads.

    What counts as a metric is `evidence_contract.METRIC_NAMES`, not a set
    maintained here — a name this walker collects but the contract cannot type
    would be dropped later without a word.
    """
    found: Dict[str, Any] = {}
    keys = METRIC_NAMES

    def visit(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                key_str = str(key)
                child_path = f"{path}.{key_str}" if path else key_str
                # A key with the right name but a value that will not coerce
                # is not a measurement, so it must not claim the slot. It used
                # to: the Prometheus MCP reports each signal as
                # {"query": …, "value": …}, so the first node named
                # "saturation" was that wrapper dict, the coercion turned it
                # into None, and this guard then hid every real saturation
                # further down the payload. Before blaming the shape, try to
                # read it — the number is usually in there.
                if key_str in keys and key_str not in found:
                    scalar = value
                    if coerce_metric(key_str, scalar) is None:
                        scalar = _prometheus_scalar(value)
                    if coerce_metric(key_str, scalar) is not None:
                        found[key_str] = (scalar, child_path)
                visit(value, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                visit(item, f"{path}[{idx}]")

    visit(obj, "")
    return found


_TRACE_SUFFIX = "_trace"


def _tool_payload(message: Any) -> Any:
    """One tool result, parsed into something `_walk_metrics` can traverse."""
    content = _get(message, "content", None)
    if isinstance(content, (dict, list)):
        return content
    if not isinstance(content, str):
        return None
    text = content.strip()
    if not text or text[0] not in "{[":
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _walk_trace_messages(agent: str, messages: Any) -> Dict[str, EvidenceRecord]:
    """Extract typed measured evidence from one specialist transcript."""
    if not isinstance(messages, (list, tuple)):
        return {}
    found: Dict[str, EvidenceRecord] = {}
    for message in messages:
        # Tool results only — an AIMessage's prose is exactly what this is
        # avoiding.
        if _get(message, "tool_call_id", None) is None:
            continue
        if _get(message, "status", "success") == "error":
            continue
        payload = _tool_payload(message)
        if payload is None:
            continue
        tool = _get(message, "name", None) or "tool"
        for metric, (value, path) in _walk_metrics(payload).items():
            if metric in found:
                continue
            try:
                record = EvidenceRecord(
                    metric=metric, value=value, agent=agent, tool=tool, pointer=path
                )
            except EvidenceContractError:
                # A tool reported the key but not a usable value — a null, a
                # placeholder string, a nested object. Not evidence.
                continue
            found[record.metric] = record
    return found


def measured_evidence_for_trace(agent: str, messages: Any) -> Dict[str, Any]:
    """Checkpoint-safe measured evidence derived before a trace is offloaded."""
    return {
        metric: record.to_dict()
        for metric, record in _walk_trace_messages(agent, messages).items()
    }


def _walk_artifact_measurements(state: Any) -> Dict[str, Any]:
    """Read compact measurements whose full transcript lives in an artifact.

    This is the boundary the evidence contract exists for: the transcript that
    produced these numbers is gone, offloaded to a content-addressed artifact,
    so nothing here can be re-derived. Each stored record must parse as an
    `EvidenceRecord` or it is discarded — and discarded loudly, because a
    measurement silently missing from the ledger is how severity ends up
    computed from alert labels while the report claims otherwise.
    """
    metadata = _get(state, "metadata", {}) or {}
    if not isinstance(metadata, dict):
        return {}
    by_agent = metadata.get("measured_evidence") or {}
    if not isinstance(by_agent, dict):
        return {}

    found: Dict[str, Any] = {}
    for metrics in by_agent.values():
        if not isinstance(metrics, dict):
            continue
        for metric, item in metrics.items():
            if str(metric) in found:
                continue
            try:
                record = EvidenceRecord.from_dict(metric, item)
            except EvidenceContractError as exc:
                logger.warning("Discarding unusable measured evidence: %s", exc)
                continue
            found[record.metric] = (record.value, record.source)
    return found


def _walk_tool_outputs(state: Any) -> Dict[str, Any]:
    """Measured metrics from the tool results, not from the model's summary.

    `_walk_metrics(agent_results)` finds nothing in production. `agent_nodes.py`
    stores `agent_results[agent_key] = agent_response` — the *text* of the
    specialist's final message — so the walker recurses into a dict of strings
    and returns `{}` every time. Probed 2026-09-15 with a real metrics
    narration ("error_rate is 0.24 and the SLO burn rate is 14.2x with 3
    affected pods"):

        walk(real prose) : {}
        walk(dict shape) : {'error_rate': 0.24, 'slo_burn_rate': 14.2, ...}

    Only the second shape ever occurs, and only in fixtures. So the comment
    "Prefer structured metrics from investigation results over labels" was
    describing a branch that never ran, and every severity decision this
    platform has made came from alert labels alone.

    The measured numbers were never missing, only in a different place: the
    specialist's MCP tool results. Production runs project those values into
    ``metadata.measured_evidence`` before moving the full transcript to a
    durable artifact. This walker retains compatibility with older checkpoints
    and the fail-safe path where the transcript remains under
    `metadata[f"{agent}_trace"]`.

    Tool messages marked `status == "error"` are skipped: a failed call's
    content is an error string, and severity must not be computed from one.
    That status only became trustworthy with the tool-failure contract fix —
    before it, a dead MCP server was indistinguishable from a working one.
    """
    metadata = _get(state, "metadata", {}) or {}
    if not isinstance(metadata, dict):
        return {}

    found: Dict[str, Any] = {}
    for trace_key, messages in metadata.items():
        name = str(trace_key)
        if not name.endswith(_TRACE_SUFFIX) or not isinstance(messages, (list, tuple)):
            continue
        agent = name[: -len(_TRACE_SUFFIX)] or "agent"
        for metric, record in _walk_trace_messages(agent, messages).items():
            found.setdefault(metric, (record.value, record.source))
    return found


def _absorb(
    discovered: Dict[str, Any],
    measured: Dict[str, Any],
    links: List[Any],
    *,
    source_prefix: str,
) -> None:
    """Fold discovered metrics into `measured`, recording where each came from.

    A later source supersedes an earlier one — and takes its evidence link with
    it. Leaving the old link behind would put a value in the ledger that the
    gate did not use, which is the same dishonesty this whole fix is about.
    The disagreement is worth knowing about, so it is logged rather than
    silently dropped.
    """
    for raw_key, (value, path) in discovered.items():
        key = canonical_metric(raw_key)
        if key is None:
            continue
        parsed = coerce_metric(key, value)
        if parsed is None:
            continue
        superseded = [link for link in links if link.field == key and not link.unknown]
        for link in superseded:
            if link.value != parsed:
                logger.info(
                    "Severity signal %s: %s from %s supersedes %s from %s",
                    key,
                    parsed,
                    f"{source_prefix}:{path}",
                    link.value,
                    link.source,
                )
            links.remove(link)
        measured[key] = parsed
        links.append(evidence(key, parsed, source=f"{source_prefix}:{path}"))


def _raw_probability(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if 0 <= parsed <= 1 else None


def _configured_confidence(
    raw: Optional[float],
    *,
    task: str,
    environment_variable: str,
    calibration_path: Optional[Path] = None,
):
    configured = calibration_path
    if configured is None:
        value = os.getenv(environment_variable, "").strip()
        configured = Path(value) if value else None
    if raw is None or configured is None:
        return None
    config_fingerprint = os.getenv("SENTINEL_CONFIG_FINGERPRINT", "").strip()
    if not config_fingerprint:
        return None
    try:
        artifact = load_calibration_artifact(configured)
        return calibrate_confidence(
            raw,
            artifact,
            task=task,
            config_fingerprint=config_fingerprint,
        )
    except (ConfidenceCalibrationError, OSError) as exc:
        logger.error("%s confidence calibration unavailable: %s", task, exc)
        return None


@dataclass
class ActReport:
    # What the evidence measured. `policy_severity` is what the gates acted on;
    # it is one level worse when an unsure diagnosis rounded it up (see
    # severity_engine.SeverityAssessment). Only the policy value may reach a
    # gate — the mutation gateway re-checks it at execution time.
    severity: str
    severity_rationale: str
    plan_present: bool
    aggregate_decision: Optional[str]
    action_reports: List[Dict[str, Any]] = field(default_factory=list)
    executed: List[Dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    unknown_telemetry: bool = False
    severity_evidence: List[Dict[str, Any]] = field(default_factory=list)
    confidence_status: str = "uncalibrated"
    raw_action_confidence: Optional[float] = None
    calibrated_action_probability: Optional[float] = None
    minimum_autonomy_probability: Optional[float] = None
    calibration_artifact_version: Optional[str] = None
    calibration_artifact_sha256: Optional[str] = None
    # Why a loaded artifact still grants no autonomy — not enough supported
    # evidence, or evidence that was not observed live. Without this an
    # operator sees "uncalibrated" and cannot tell which.
    autonomy_blocked_reason: Optional[str] = None
    # The planner's own error, when the "plan" being gated is the fallback
    # placeholder rather than anything the planner produced. Carried through
    # so the approval message can say so — see RemediationPlan.planning_failed.
    planning_failed: Optional[str] = None
    # Why no runbook prescribes a fix — see RemediationPlan.runbook_gap.
    runbook_gap: Optional[str] = None
    policy_severity: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def extract_incident_signals(state: Any) -> IncidentSignals:
    """Map graph state to severity signals using measured evidence only.

    Business scope comes from the services this cluster marked critical in its
    settings. Labels must never invent error_rate / burn_rate / breadth.
    Missing telemetry remains ``None`` so the severity engine escalates to
    UNKNOWN instead of fabricating calm or critical numbers.
    """
    links: List[EvidenceLink] = []
    alert = _get(state, "alert_context")
    labels = _get(alert, "labels", {}) or {}
    annotations = _get(alert, "annotations", {}) or {}
    severity_label = str(
        _get(alert, "severity", labels.get("severity", "")) or ""
    ).lower()

    service = str(labels.get("service") or labels.get("app") or "").lower()
    revenue: Optional[bool] = None
    if service:
        # A cluster that never said which services are critical has each one
        # treated as critical: understating an outage is the dangerous error.
        marked = _get(_get(state, "metadata", {}), "critical_services")
        revenue = service in marked if marked is not None else True
        scope_source = (
            f"cluster_settings:{service}"
            if marked is not None
            else f"cluster_settings:no critical services marked, so {service} is treated as one"
        )
        links.append(
            evidence(
                "revenue_impacting",
                revenue,
                source=scope_source,
            )
        )
        links.append(
            evidence(
                "user_facing",
                revenue,
                source=scope_source,
            )
        )

    # Explicit measured values from alert annotations / labels only when
    # present. Which metrics exist and what each coerces to is the evidence
    # contract's to declare; this loop only knows where to look for them.
    def _labelled(metric: str) -> Any:
        for name in (metric, *ALIASES_OF.get(metric, ())):
            for container in (labels, annotations):
                if container.get(name) not in (None, ""):
                    return coerce_metric(metric, container.get(name))
        return None

    measured = {metric: _labelled(metric) for metric in SEVERITY_METRICS}

    # Raw reflector confidence is retained as evidence but cannot affect
    # severity until a diagnosis-specific calibration artifact maps it.
    #
    # "Maps it" has to mean an artifact that certified an operating point.
    # build_calibration_artifact deliberately emits a valid artifact with
    # autonomy_threshold=None -- plus a blocked reason -- when its corpus is
    # below minimum_threshold_support or was not observed live, and
    # calibrate_confidence still returns a mapping from one. So accepting any
    # non-None result admitted exactly the artifacts that had refused to
    # certify themselves, and the model's own self-report then switched off
    # "when unsure, round up". build_act_report already requires the
    # threshold for the remediation path; severity requires it too.
    reflector = _get(state, "reflector_analysis")
    raw_confidence = _raw_probability(_get(reflector, "confidence"))
    calibrated = _configured_confidence(
        raw_confidence,
        task="diagnosis",
        environment_variable="DIAGNOSIS_CONFIDENCE_CALIBRATION_PATH",
    )
    certified = (
        calibrated
        if calibrated is not None and calibrated.autonomy_threshold is not None
        else None
    )

    # Prefer structured metrics from investigation results over labels.
    agent_results = _get(state, "agent_results", {}) or {}
    _absorb(
        _walk_metrics(agent_results), measured, links, source_prefix="agent_results"
    )
    # Then the tool results themselves, which outrank both the alert's labels
    # and any structured summary: they are the measurement rather than a
    # report of it. Production checkpoints retain only this compact projection
    # and an artifact reference; the legacy in-state trace remains a fallback
    # for ad-hoc runs and artifact-storage failures.
    _absorb(
        _walk_artifact_measurements(state),
        measured,
        links,
        source_prefix="tool",
    )
    _absorb(_walk_tool_outputs(state), measured, links, source_prefix="tool")
    # Highest precedence: the platform's own severity measurement. Every other
    # source depends on the model having chosen to run some query; this one is
    # scoped to the incident's service by the platform itself, so when both
    # exist it is the one the gate should decide on. `sources` is a sibling
    # key, not inline, so a PromQL string can never be read as a value.
    platform = _get(state, "metadata", {}) or {}
    if isinstance(platform, dict):
        _absorb(
            _walk_metrics((platform.get("severity_telemetry") or {}).get("metrics")),
            measured,
            links,
            source_prefix="platform_telemetry",
        )

    # Named service from labels is one affected service — not agent_result keys.
    # Settled before the missing-value pass below, which otherwise recorded
    # `affected_services` twice in one decision: first "missing", then 1 from
    # this label (rehearsal 4, 2026-12-19).
    if measured["affected_services"] is None and service:
        measured["affected_services"] = 1
        links.append(
            evidence(
                "affected_services",
                1,
                source=f"alert_label:service={service}",
            )
        )

    for key, value in measured.items():
        if value is None:
            links.append(evidence(key, None, source="missing", unknown=True))
        elif not any(link.field == key and not link.unknown for link in links):
            links.append(evidence(key, value, source="alert_labels_or_annotations"))

    reflector = _get(state, "reflector_analysis")
    confidence = _as_float(_get(reflector, "confidence"))
    if confidence is not None:
        links.append(
            evidence("hypothesis_confidence", confidence, source="reflector_analysis")
        )
    else:
        links.append(
            evidence(
                "hypothesis_confidence",
                None,
                source="missing",
                unknown=True,
            )
        )
    if certified is not None:
        # The number severity policy actually reads. The raw link above stays
        # so an operator can see how far the model's self-report sat from the
        # empirical mapping that overruled it.
        links.append(
            evidence(
                "hypothesis_confidence_calibrated",
                certified.calibrated_probability,
                source=f"calibration_artifact:{certified.artifact_version}",
            )
        )

    return IncidentSignals(
        affected_services=measured["affected_services"],
        affected_pods=measured["affected_pods"],
        user_facing=revenue,
        revenue_impacting=revenue,
        error_rate=measured["error_rate"],
        slo_breached=measured["slo_breached"],
        customer_scope=measured["customer_scope"],
        dependency_count=measured["dependency_count"],
        duration_seconds=measured["duration_seconds"],
        slo_burn_rate=measured["slo_burn_rate"],
        error_rate_slope=measured["error_rate_slope"],
        saturation=measured["saturation"],
        still_escalating=measured["still_escalating"],
        memory_saturation=measured["memory_saturation"],
        memory_saturation_slope=measured["memory_saturation_slope"],
        hypothesis_confidence=(
            certified.calibrated_probability if certified is not None else confidence
        ),
        evidence=links,
        hypothesis_confidence_calibrated=certified is not None,
    )


def _incident_environment(state: Any) -> str:
    # Alert labels are attacker/workload controlled and must never weaken policy.
    # Runtime construction writes this metadata from the operator-owned context;
    # missing or unknown values deliberately fail to production.
    metadata = _get(state, "metadata", {}) or {}
    raw = str(
        _get(metadata, "cluster_environment", "production") or "production"
    ).lower()
    aliases = {
        "prod": "production",
        "production": "production",
        "stage": "staging",
        "staging": "staging",
        "dev": "development",
        "development": "development",
        "test": "testing",
        "testing": "testing",
    }
    return aliases.get(raw, "production")


def _plan_actions(plan: Any) -> List[Any]:
    actions = _get(plan, "actions", []) or []
    return list(actions)


def _plan_risk_score(plan: Any) -> float:
    level = str(_get(plan, "risk_level", "medium") or "medium").lower()
    return _RISK_BY_LEVEL.get(level, 5.0)


def _configured_remediation_confidence(
    plan: Any,
    calibration_path: Optional[Path],
):
    raw = _raw_probability(_get(plan, "confidence"))
    calibrated = _configured_confidence(
        raw,
        task="remediation",
        environment_variable="REMEDIATION_CONFIDENCE_CALIBRATION_PATH",
        calibration_path=calibration_path,
    )
    return raw, calibrated


def build_act_report(
    state: Any,
    environment: Optional[str] = None,
    evaluate_fn: Optional[Callable[[Any, str, float], Tuple[bool, str]]] = None,
    dry_run: bool = True,
    actor: str = "sre-agent",
    calibration_path: Optional[Path] = None,
    calibrated_action_probability: Optional[float] = None,
    minimum_autonomy_probability: Optional[float] = None,
) -> ActReport:
    """Compute severity, gate the plan, and dry-run the autonomous actions."""
    assessment: SeverityAssessment = classify_severity(extract_incident_signals(state))
    incident_id = _get(state, "incident_id") or _get(
        _get(state, "metadata", {}) or {}, "incident_id"
    )

    plan = _get(state, "remediation_plan")
    actions = _plan_actions(plan)

    if not plan or not actions:
        return ActReport(
            severity=assessment.measured_severity.name,
            policy_severity=assessment.severity.name,
            severity_rationale=assessment.rationale,
            plan_present=False,
            aggregate_decision=None,
            summary=(
                f"{severity_words(assessment.measured_severity.name).capitalize()}. "
                "There is no remediation plan, so nothing was done."
            ),
            unknown_telemetry=assessment.unknown_telemetry,
            severity_evidence=[item.to_dict() for item in assessment.evidence],
        )

    env = environment or _incident_environment(state)
    risk_score = _plan_risk_score(plan)
    raw_confidence, calibrated = _configured_remediation_confidence(
        plan, calibration_path
    )
    artifact_version = None
    artifact_sha256 = None
    autonomy_blocked_reason = None
    if calibrated is not None:
        calibrated_action_probability = calibrated.calibrated_probability
        minimum_autonomy_probability = calibrated.autonomy_threshold
        artifact_version = calibrated.artifact_version
        artifact_sha256 = calibrated.artifact_sha256
        autonomy_blocked_reason = calibrated.autonomy_blocked_reason
    confidence_ready = (
        calibrated is not None and calibrated.autonomy_threshold is not None
    )

    aggregate, per_action = decide_plan(
        actions,
        assessment,
        env,
        risk_score,
        evaluate_fn,
        calibrated_action_probability,
        minimum_autonomy_probability,
    )

    # A change resting on sources nobody can find in what the agent read waits
    # for a person, however safe the action itself is. Paging someone does not.
    ungrounded = ungrounded_reason(_get(state, "metadata", {}))
    if ungrounded:
        held = [
            dataclass_replace(
                gd,
                decision=AutonomyDecision.REQUIRES_APPROVAL,
                reason=f"needs a person: {ungrounded}",
            )
            if gd.decision is AutonomyDecision.AUTONOMOUS
            and str(_get(action, "action_type", "")).lower() in EXECUTOR_TOOL_MAP
            else gd
            for action, gd in zip(actions, per_action)
        ]
        if held != list(per_action) and aggregate is AutonomyDecision.AUTONOMOUS:
            aggregate = AutonomyDecision.REQUIRES_APPROVAL
        per_action = held

    # Per-cluster blast radius: when this cluster is namespace-scoped, remediation
    # may only touch its own namespace. Missing namespaces default to it; anything
    # targeting a different namespace is hard-blocked before any (even dry-run)
    # execution — the enforcement point that actually knows the cluster's scope.
    cluster_ns = str(
        _get(_get(state, "metadata", {}) or {}, "cluster_namespace") or ""
    ).strip()

    executor = Executor(actor=actor, incident_id=incident_id)
    action_reports: List[Dict[str, Any]] = []
    executed: List[Dict[str, Any]] = []
    blocked_out_of_scope = 0
    blocked_no_capability = 0
    blocked_unfit = 0
    diagnoses = (
        _get(_get(state, "reflector_analysis"), "hypothesis"),
        _get(plan, "hypothesis"),
    )
    fault_mode = _get(_get(state, "reflector_analysis"), "fault_mode")
    memory_leak = diagnosed_memory_leak(*diagnoses, fault_mode=fault_mode)
    dependency_outage = diagnosed_dependency_outage(
        *diagnoses, fault_mode=fault_mode
    )

    for action, gd in zip(actions, per_action):
        params = getattr(action, "parameters", None)
        action_ns = str((params or {}).get("namespace", "") or "").strip()

        if cluster_ns:
            if not action_ns:
                # Default an unscoped action to the cluster's namespace.
                if isinstance(params, dict):
                    params["namespace"] = cluster_ns
                action_ns = cluster_ns
            elif action_ns != cluster_ns:
                blocked_out_of_scope += 1
                action_reports.append(
                    {
                        "action_type": str(_get(action, "action_type", "")),
                        "target": str(_get(action, "target", "")),
                        "namespace": action_ns,
                        "parameters": dict(params or {}),
                        "decision": AutonomyDecision.BLOCKED.value,
                        "reversibility": gd.reversibility.value,
                        "reason": f"blocked: targets namespace '{action_ns}', outside this cluster's scope '{cluster_ns}'",
                    }
                )
                continue

        rep: Dict[str, Any] = {
            "action_type": str(_get(action, "action_type", "")),
            "target": str(_get(action, "target", "")),
            "namespace": action_ns or (cluster_ns or "default"),
            "parameters": dict(params or {}),
            "decision": gd.decision.value,
            "reversibility": gd.reversibility.value,
            "reason": gd.reason,
            "confidence_calibrated": gd.confidence_calibrated,
            "calibrated_action_probability": gd.calibrated_action_probability,
            "minimum_autonomy_probability": gd.minimum_autonomy_probability,
        }
        # A live-mutating action Sentinel has no tool for belongs in the plan a
        # human reads, not in the execution log after they approved it. The
        # `config_change`/`patch` pair is what bites: the only tool behind them
        # changes container cpu/memory limits, so a change to an env var,
        # ConfigMap or feature flag — what "config change" usually means, and
        # what the planner emits — has nothing behind it. Dry-running it would
        # print a `kubectl apply -f <rendered-config>` placeholder as if it were
        # a command, which is the same lie one step earlier.
        if rep["action_type"].lower() in EXECUTOR_TOOL_MAP and live_tool_for_action(action) is None:
            blocked_no_capability += 1
            rep["decision"] = AutonomyDecision.BLOCKED.value
            rep["reason"] = missing_capability_reason(rep["action_type"].lower(), params)
            action_reports.append(rep)
            continue

        # Safe is not the same as useful. An action that cannot fix the
        # diagnosed fault is blocked where the human reads the plan, so an
        # approval of "the fix" can never apply a remedy that does nothing for
        # it. Per-action, like the capability gap above, so the rest of the
        # plan — the restart that does fix it — stays approvable.
        unfit = unfit_remedy_reason(action, memory_leak, dependency_outage)
        if unfit:
            blocked_unfit += 1
            rep["decision"] = AutonomyDecision.BLOCKED.value
            rep["reason"] = f"blocked: {rep['action_type']} {unfit}"
            action_reports.append(rep)
            continue

        if gd.decision is AutonomyDecision.AUTONOMOUS:
            result = executor.execute(action, gd.decision.value, dry_run=dry_run)
            rep["command"] = result.command
            rep["audit_hash"] = result.audit.get("content_hash")
            rep["rollback_command"] = result.rollback_command
            executed.append(rep)
        elif rep["action_type"].lower() == "rollback":
            # A held rollback shows the approver the exact command that will
            # run, bound hashes and all; the approval hash covers it.
            rep["command"] = build_command(action)
        action_reports.append(rep)

    scope_note = (
        f", {blocked_out_of_scope} blocked out-of-namespace"
        if blocked_out_of_scope
        else ""
    )
    # Named separately from the out-of-namespace block: one is this cluster
    # refusing a target, the other is Sentinel having no tool at all. Collapsing
    # them into "blocked" hides a capability gap as if it were a policy call.
    capability_note = (
        f", {blocked_no_capability} blocked (no automation capability)"
        if blocked_no_capability
        else ""
    )
    unfit_note = (
        f", {blocked_unfit} blocked (cannot fix the diagnosed fault)"
        if blocked_unfit
        else ""
    )
    # An approval only ever releases *held* actions — a blocked one stays
    # blocked after approval too. When the blocks above leave nothing held, an
    # approval ask would have the human authorize nothing while the plan's
    # autonomous steps (the escalation, above all) sat behind it.
    decisions_left = {r.get("decision") for r in action_reports}
    if (
        aggregate is AutonomyDecision.REQUIRES_APPROVAL
        and AutonomyDecision.REQUIRES_APPROVAL.value not in decisions_left
    ):
        aggregate = (
            AutonomyDecision.AUTONOMOUS
            if AutonomyDecision.AUTONOMOUS.value in decisions_left
            else AutonomyDecision.BLOCKED
        )

    summary = (
        f"{severity_words(assessment.measured_severity.name).capitalize()}. "
        f"{_PLAN_DECISION_WORDS[aggregate]} "
        f"Actions rehearsed: {len(executed)} of {len(actions)}; "
        f"held for approval or blocked: {len(actions) - len(executed)}"
        f"{scope_note}{capability_note}{unfit_note}."
    )
    logger.info(f"⚙️  ACT: {summary}")

    return ActReport(
        severity=assessment.measured_severity.name,
        policy_severity=assessment.severity.name,
        severity_rationale=assessment.rationale,
        plan_present=True,
        aggregate_decision=aggregate.value,
        action_reports=action_reports,
        executed=executed,
        summary=summary,
        unknown_telemetry=assessment.unknown_telemetry,
        severity_evidence=[item.to_dict() for item in assessment.evidence],
        confidence_status="calibrated" if confidence_ready else "uncalibrated",
        raw_action_confidence=raw_confidence,
        calibrated_action_probability=calibrated_action_probability,
        minimum_autonomy_probability=minimum_autonomy_probability,
        calibration_artifact_version=artifact_version,
        calibration_artifact_sha256=artifact_sha256,
        autonomy_blocked_reason=autonomy_blocked_reason,
        planning_failed=(_get(plan, "planning_failed") or None),
        runbook_gap=(_get(plan, "runbook_gap") or None),
    )


async def _execute_notify_only(
    action: Any,
    action_payload: Dict[str, Any],
    incident_id: Optional[str],
) -> Dict[str, Any]:
    """Deliver a notify-only action by paging the humans in the incident thread.

    Slack is this platform's only communication channel, so an escalation goes
    out the way every other agent message does: as a surfaced ``act`` timeline
    event, which ``war_room.forward_events`` streams into the incident's Slack
    thread (and ``live_events`` mirrors to the dashboard).

    Honest about its failure case — with no incident thread there is no on-call
    to reach, and the result says so instead of reporting a page that never
    went out.
    """
    from .executor import build_command

    action_type = str(action_payload.get("action_type") or "").lower()
    target = str(action_payload.get("target") or "")
    command = build_command(action)

    def _result(status: str, detail: str) -> Dict[str, Any]:
        return {
            "action_type": action_type,
            "target": target,
            "status": status,
            "command": command,
            "detail": detail,
        }

    if not incident_id:
        return _result("SKIPPED", "No incident thread to escalate into.")

    params = action_payload.get("parameters") or {}
    why = str(
        params.get("reason")
        or params.get("details")
        or _get(action, "safety_check", "")
        or ""
    ).strip()
    body = "\n".join(
        line
        for line in (
            f"This remediation plan needs a human on *{target}*.",
            why,
            "Reply in this thread to take it over.",
        )
        if line
    )
    try:
        from .incident_timeline import emit_timeline_event

        event = await emit_timeline_event(
            incident_id,
            event_type="act",
            speaker_role="executor",
            title="🚨 Escalation to on-call",
            content=body,
            payload={
                "source": "act_phase",
                "action_type": action_type,
                "target": target,
            },
        )
    except Exception as exc:  # pragma: no cover - emission is itself guarded
        logger.warning("Escalation notice for %s failed: %s", incident_id, exc)
        return _result("ERROR", f"Escalation notice failed: {exc}")
    if event is None:
        return _result(
            "ERROR", "Escalation notice could not be posted to the incident thread."
        )
    logger.info("📣 ACT: escalated '%s' to on-call in the incident thread", target)
    return _result("EXECUTED", f"Paged on-call in the incident thread about '{target}'.")


async def execute_autonomous_live(
    state: Any,
    report: ActReport,
    tool_caller: Callable[[str, Dict[str, Any]], Any],
    actor: str = "sre-agent",
    github_caller: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    approved: bool = False,
    context: Optional[ExecutionContext] = None,
) -> List[Dict[str, Any]]:
    """Really apply the plan's autonomous actions via the MCP servers.

    Called when the cluster carries out fixes (``live_fixes_enabled``) and the whole plan was autonomous,
    or after the graph's exact action hash was approved by an administrator.
    Hard-blocked actions are never applied, including after human approval.
    """
    results: List[Dict[str, Any]] = []
    for request in build_live_action_requests(
        state,
        report,
        actor=actor,
        approved=approved,
        context=context,
    ):
        result = await execute_live_action_request(
            request,
            tool_caller,
            github_caller=github_caller,
            context=context,
        )
        results.append(result)
        if result.get("manual_review_required"):
            # As the durable workflow does: an unknown outcome or a drifted
            # deployment invalidates the premise the rest of the plan was
            # approved on, so nothing after it runs without a human.
            break
    return results


def build_live_action_requests(
    state: Any,
    report: ActReport,
    *,
    actor: str = "sre-agent",
    approved: bool = False,
    context: Optional[ExecutionContext] = None,
) -> List[Dict[str, Any]]:
    """Serialize the exact per-action boundary used for durable execution.

    LangGraph checkpoints only between graph nodes, while ACT used to execute
    every action inside one node. Temporal therefore needs one payload per
    action so a completed action is recorded before the next one starts. The
    direct executor consumes these same payloads, keeping authorization,
    target canonicalization, and idempotency identical on both paths.
    """
    plan = _get(state, "remediation_plan")
    actions = _plan_actions(plan)
    incident_id = _get(state, "incident_id") or _get(
        _get(state, "metadata", {}) or {}, "incident_id"
    )
    metadata = _get(state, "metadata", {}) or {}
    approval = _get(metadata, "approval", {}) or {}
    approval_hash = str(_get(approval, "action_hash", "") or "")
    environment = str(getattr(context, "environment", "production") or "production")
    risk_score = _plan_risk_score(plan)

    # The Planner's target may be display text; `write_target` resolves it, and
    # falls back to the alert's service/app label only for prose about it.
    alert_labels = _get(_get(state, "alert_context"), "labels", {}) or {}
    canonical_service = str(
        alert_labels.get("service") or alert_labels.get("app") or ""
    ).strip()

    # Notifications `deliver_notifications_ahead_of_approval` already sent
    # while the plan waited on a human: resuming must not page on-call twice.
    already_notified = {
        int(i) for i in (_get(metadata, "pre_approval_notifications", []) or [])
    }

    requests: List[Dict[str, Any]] = []
    seen_mutations: Dict[str, int] = {}
    for index, (action, arep) in enumerate(zip(actions, report.action_reports)):
        allowed_decisions = {AutonomyDecision.AUTONOMOUS.value}
        if approved:
            allowed_decisions.add(AutonomyDecision.REQUIRES_APPROVAL.value)
        if arep.get("decision") not in allowed_decisions:
            continue
        if (
            index in already_notified
            and str(_get(action, "action_type", "")).lower() in NOTIFY_ONLY_ACTIONS
        ):
            continue

        action_payload = {
            "organization_id": getattr(context, "organization_id", None),
            "cluster_id": getattr(context, "cluster_id", None),
            "incident_id": incident_id,
            "plan_id": _get(plan, "plan_id"),
            "action_index": index,
            "action_type": _get(action, "action_type", ""),
            "target": _get(action, "target", ""),
            "parameters": _get(action, "parameters", {}) or {},
            "approval_hash": approval_hash,
        }
        idempotency_key = hashlib.sha256(
            json.dumps(
                action_payload,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        live_action = action
        # A pod recreation keeps the pod it names: no pod is called after its
        # service, and binding proved this one belongs to it.
        if (
            action_payload["action_type"] in EXECUTOR_TOOL_MAP
            and not addresses_pod(action)
        ):
            # Unresolved prose keeps its text: binding refused it already.
            resolved = write_target(action_payload["target"], canonical_service)
            if resolved:
                live_action = _with_target(action, resolved)

        # A plan that names the same mutation twice applies it twice. The
        # idempotency key above hashes `action_index`, so two identical actions
        # claim two different keys and the gateway's replay guard never sees a
        # repeat -- that guard exists to stop a *retry* re-applying an action,
        # not to stop one plan from listing it twice. Repeating a mutation is
        # not repeating its effect: a second scale-up compounds, and a second
        # restart cancels the rollout the first one started.
        #
        # Deduplicating after canonicalization is the point, because that is
        # what creates most of these: two actions the planner wrote against
        # different display text ("orders-api", "the orders-api
        # deployment") are both resolved to the one deployment they mean
        # just above, and only then are they visibly the same mutation. Doing
        # it here rather than at the gateway also keeps it deterministic --
        # the boundary's answer would depend on a live idempotency store and
        # on a TTL outliving the plan.
        mutation_identity = json.dumps(
            {
                "action_type": str(_get(live_action, "action_type", "")),
                "target": str(_get(live_action, "target", "")),
                "parameters": _get(live_action, "parameters", {}) or {},
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        first_index = seen_mutations.get(mutation_identity)
        if first_index is not None:
            logger.warning(
                "Dropping duplicate action %s from plan %s: same mutation as "
                "action %s (%s on %s)",
                index,
                _get(plan, "plan_id"),
                first_index,
                str(_get(live_action, "action_type", "")),
                str(_get(live_action, "target", "")),
            )
            continue
        seen_mutations[mutation_identity] = index

        requests.append(
            {
                "action_index": index,
                "action": {
                    "action_type": str(_get(live_action, "action_type", "")),
                    "target": str(_get(live_action, "target", "")),
                    "parameters": dict(_get(live_action, "parameters", {}) or {}),
                    "safety_check": str(_get(live_action, "safety_check", "") or ""),
                    "rollback_plan": _get(live_action, "rollback_plan"),
                },
                "action_payload": action_payload,
                "idempotency_key": idempotency_key,
                # The server or repository the plan was made for.
                "write_target": arep.get("write_target"),
                "gate_context": {
                    "decision": str(arep.get("decision", "")),
                    "severity": report.policy_severity or report.severity,
                    "environment": environment,
                    "risk_score": risk_score,
                    "approved": approved,
                    "actor": actor,
                    "incident_id": str(incident_id) if incident_id else None,
                    "raw_action_confidence": report.raw_action_confidence,
                },
            }
        )
    return requests


async def deliver_notifications_ahead_of_approval(
    state: Any,
    report: ActReport,
    *,
    context: Optional[ExecutionContext] = None,
) -> List[Dict[str, Any]]:
    """Send a gated plan's autonomous notify-only actions now.

    A plan with one held action waits on a human before anything runs, and an
    escalation in that plan waited too — so the page that should bring
    on-call in was held until on-call approved something. Notifications mutate
    nothing, so they go out while the mutations wait. Each result carries its
    ``action_index`` so the post-approval run can skip what was already sent.
    """
    results: List[Dict[str, Any]] = []
    for request in build_live_action_requests(
        state, report, approved=False, context=context
    ):
        payload = dict(request.get("action_payload") or {})
        if str(payload.get("action_type") or "").lower() not in NOTIFY_ONLY_ACTIONS:
            continue
        result = await _execute_notify_only(
            SimpleNamespace(**dict(request.get("action") or {})),
            payload,
            payload.get("incident_id"),
        )
        results.append({**result, "action_index": request.get("action_index")})
    return results


async def execute_live_action_request(
    request: Dict[str, Any],
    tool_caller: Optional[Callable[[str, Dict[str, Any]], Any]],
    *,
    github_caller: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    context: Optional[ExecutionContext] = None,
) -> Dict[str, Any]:
    """Execute one serialized ACT request through the sole mutation gateway."""
    action_data = dict(request.get("action") or {})
    action = SimpleNamespace(**action_data)
    action_payload = dict(request.get("action_payload") or {})
    incident_id = action_payload.get("incident_id")

    # Notify-only actions never reach the mutation gateway: they mutate
    # nothing, so there is no namespace to scope-check and no idempotency
    # claim to make, and the gateway would reject them outright.
    if str(action_payload.get("action_type") or "").lower() in NOTIFY_ONLY_ACTIONS:
        return await _execute_notify_only(action, action_payload, incident_id)

    gate_context = MutationGateContext(**dict(request.get("gate_context") or {}))
    index = int(request.get("action_index", 0))
    try:
        changed = changed_write_target(
            request.get("write_target"), action_data.get("action_type", ""), context
        )
        if changed:
            raise MutationRejected("target_changed", changed)
        res = await authorize_and_execute(
            action,
            gate_context,
            context,
            tool_caller,
            github_caller,
            str(request.get("idempotency_key") or ""),
        )
    except MutationRejected as exc:
        # A rejection at the authorization boundary (including an external
        # alert clear) is per-action. The durable workflow uses the explicit
        # code to stop scheduling later mutations after Task #40 withdrew
        # remediation authority.
        logger.warning(
            "Live action %d (%s on %s) rejected: %s: %s",
            index,
            action_payload.get("action_type"),
            action_payload.get("target"),
            exc.code,
            exc.detail,
        )
        refused = {
            "action_type": action_payload.get("action_type"),
            "target": action_payload.get("target"),
            "status": "REFUSED",
            "command": "",
            "detail": f"{exc.code}: {exc.detail}",
            "rejection_code": exc.code,
        }
        if exc.code in ESCALATING_REJECTIONS:
            # Nothing was written, but the deployment is not in the state the
            # write was approved against (or could not be shown to be), or
            # another incident's fix is still settling on it.
            # Later actions were planned on that state too; stop for a human.
            refused.update(failure_class=exc.code, manual_review_required=True)
        return refused
    result = {
        "action_type": res.action_type,
        "target": res.target,
        "status": res.status,
        "command": res.command,
        "detail": res.detail,
    }
    if res.status == "ERROR":
        # The external caller was entered after the idempotency claim. Whether
        # the tool returned an error or raised, replay is unsafe and later plan
        # actions must wait for a human to establish the real outcome.
        result.update(
            failure_class="outcome_unknown",
            manual_review_required=True,
        )
    return result


def apply_skill_learning(
    state: Any,
    report: ActReport,
    store: Any = None,
    *,
    verification_outcome: Any = None,
    live_results: Any = None,
    incident_status: Any = None,
    reviewer_id: Optional[str] = None,
    run_manifest_sha256: Optional[str] = None,
    config_fingerprint: Optional[str] = None,
    human_approved: Optional[bool] = None,
) -> Dict[str, Any]:
    """Self-improving loop: propose prior skills; record only verified successes.

    Dry-run, blocked, failed, and unknown outcomes become negative exemplars and
    never increment successful skill counts. A handoff to a person records
    neither. ``store`` is injectable for tests.
    """
    from .skill_store import (
        get_skill_store,
        propose_skills,
        record_successful_remediation,
    )
    from .verified_learning import (
        assess_learning_eligibility,
        build_negative_exemplar,
        learning_outcome,
        live_executed_actions,
        not_a_success_reason,
        writes_frozen_outcome,
    )

    store = store or get_skill_store()
    alert = _get(state, "alert_context")
    incident_id = _get(state, "incident_id") or _get(
        _get(state, "metadata", {}) or {}, "incident_id"
    )
    metadata = _get(state, "metadata", {}) or {}
    verification = verification_outcome
    if verification is None:
        verification = _get(report, "verification") or metadata.get("verification")
    if live_results is None:
        live_results = _get(report, "live_results") or metadata.get("live_results")
    if config_fingerprint is None:
        config_fingerprint = (
            os.getenv("SENTINEL_CONFIG_FINGERPRINT", "").strip() or None
        )
    if run_manifest_sha256 is None:
        run_manifest_sha256 = metadata.get("run_manifest_sha256")
    organization_id = metadata.get("organization_id")
    cluster_id = metadata.get("cluster_id")

    # The no-memory arm removes learned skills in both directions; during any
    # ablation experiment writes are frozen for every arm, control included,
    # because arms run sequentially against one cluster.
    ablation = current_ablation()
    proposed = (
        propose_skills(store, alert, organization_id=organization_id, cluster_id=cluster_id)
        if ablation.reads_learned_memory
        else []
    )
    if human_approved is None:
        # Only the graph verifies the approval's action_hash against the plan
        # it ran; without that boolean, fall back to the durable record.
        human_approved = _get(metadata.get("approval") or {}, "status") == "approved"
    eligibility = assess_learning_eligibility(
        act_report=report,
        verification_outcome=verification,
        incident_status=incident_status,
        live_results=live_results,
        executed=getattr(report, "executed", None) or [],
        human_approved=human_approved,
    )
    recorded = None
    negative = None
    live = live_executed_actions(
        live_results=live_results,
        executed=getattr(report, "executed", None) or [],
    )
    if not ablation.writes_learned_memory:
        logger.info(
            "🧪 Ablation: learned-memory writes frozen — skill outcome not recorded"
        )
        outcome = writes_frozen_outcome(ablation.arm.name)
    elif eligibility.eligible_for_success and live:
        recorded = record_successful_remediation(
            store,
            alert,
            live,
            incident_id,
            organization_id=organization_id,
            cluster_id=cluster_id,
            verification_status=eligibility.verification_status or "RESOLVED",
            reviewer_id=reviewer_id,
            run_manifest_sha256=run_manifest_sha256,
            config_fingerprint=config_fingerprint,
        )
        outcome = learning_outcome(
            "stored",
            "the fix ran live and its recovery was verified",
            getattr(recorded, "skill_id", None),
        )
    elif eligibility.outcome_class == "handed_off":
        outcome = learning_outcome("not_stored", not_a_success_reason(eligibility))
    elif not incident_id:
        outcome = learning_outcome("not_stored", "the run carries no incident id")
    else:
        try:
            negative = build_negative_exemplar(
                eligibility=eligibility,
                incident_id=str(incident_id),
                # The report's own summary is the plan-time one; say what ran.
                summary=live_outcome_summary(
                    {
                        key: _get(report, key)
                        for key in (
                            "summary", "severity", "aggregate_decision",
                            "action_reports", "remediation_halted", "live_error",
                        )
                    }
                    | {
                        "live_results": live_results,
                        "verification": verification and {
                            "status": _get(verification, "status", "UNKNOWN"),
                            "detail": _get(verification, "detail", "no detail"),
                        },
                    }
                )
                or eligibility.outcome_class,
                actions=live
                or list(getattr(report, "executed", None) or [])
                or list(getattr(report, "action_reports", None) or []),
                reviewer_id=reviewer_id,
                run_manifest_sha256=run_manifest_sha256,
                config_fingerprint=config_fingerprint,
            )
            store.add_negative(negative.to_dict())
            outcome = learning_outcome(
                "stored_negative",
                not_a_success_reason(eligibility),
                getattr(negative, "exemplar_id", None),
            )
        except Exception as exc:
            logger.warning("negative exemplar not recorded: %s", exc)
            negative = None
            outcome = learning_outcome(
                "failed", f"the negative example could not be stored ({type(exc).__name__})"
            )
    save_error = getattr(store, "last_save_error", None)
    if save_error and outcome["outcome"] in ("stored", "stored_negative"):
        outcome = learning_outcome(
            "failed",
            f"the skill file could not be written ({save_error}); the lesson is "
            "held in this process only and is lost when it restarts",
            outcome["reference"],
        )

    return {
        "skill_outcome": outcome,
        "proposed_skills": [s.brief() for s in proposed],
        "recorded_skill": recorded.brief() if recorded else None,
        "negative_exemplar": negative.to_dict() if negative else None,
        "learning_eligibility": eligibility.to_dict(),
    }


def live_outcome_summary(report_payload: Dict[str, Any]) -> str:
    """One line saying what actually ran, for the message a human reads after
    approving.

    ``ActReport.summary`` is written at plan time — "rehearsed: 1 of 4; held
    for approval or blocked: 3" — and stops being true the moment someone
    approves. Posting it unchanged into the Slack thread after a live run told
    the on-call that nothing had run while four actions were executing against
    their cluster. Mutations are counted apart from pages and reads, for the
    same reason verification excludes them: a page is not a fix.
    """
    live_results = [
        item for item in (report_payload.get("live_results") or []) if isinstance(item, dict)
    ]
    if not live_results:
        return str(report_payload.get("summary") or "")

    severity = str(report_payload.get("severity") or "UNKNOWN")
    mutating = [
        item
        for item in live_results
        if str(item.get("action_type", "")).lower() not in NON_MUTATING_ACTIONS
    ]
    others = [item for item in live_results if item not in mutating]
    executed = sum(1 for item in mutating if str(item.get("status")) == "EXECUTED")
    delivered = sum(1 for item in others if str(item.get("status")) == "EXECUTED")

    def _failures(items: List[Dict[str, Any]]) -> str:
        statuses = sorted(
            {
                str(item.get("status"))
                for item in items
                if str(item.get("status")) not in {"EXECUTED", "None"}
            }
        )
        return f" [{', '.join(statuses)}]" if statuses else ""

    # An autonomous plan ran because the gate allowed it, not because anyone
    # said yes; calling it "approved" told the thread a human had signed off
    # on a plan nobody saw (2026-09-29).
    how = (
        "autonomous plan"
        if str(report_payload.get("aggregate_decision") or "").lower() == "autonomous"
        else "approved plan"
    )
    parts = [f"{severity_words(severity).capitalize()}: {how} executed live — "]
    if mutating:
        parts.append(
            f"{executed}/{len(mutating)} mutating action(s) EXECUTED"
            f"{_failures(mutating)}"
        )
    else:
        parts.append("no mutating actions")
    withheld = withheld_mutations(report_payload.get("action_reports"))
    if withheld:
        parts.append(f" ({len(withheld)} withheld: {'; '.join(withheld)})")
    if others:
        # Counted per status: "3 delivered" when one of the three was refused
        # overstated what reached anyone.
        count = (
            f"{delivered}" if delivered == len(others) else f"{delivered}/{len(others)}"
        )
        parts.append(
            f", {count} notification/read-only action(s) delivered"
            f"{_failures(others)}"
        )
    verification = report_payload.get("verification") or {}
    if verification:
        parts.append(
            f". Verification: {verification.get('status', 'UNKNOWN')}"
            f" ({verification.get('detail', 'no detail')})"
        )
    elif report_payload.get("remediation_halted"):
        parts.append(". Verification: skipped after the source alert cleared")
    else:
        parts.append(". Verification: not run (nothing mutating executed)")
    if report_payload.get("live_error"):
        parts.append(f". Live error: {report_payload['live_error']}")
    if report_payload.get("remediation_halted"):
        parts.append(
            ". The source alert cleared; all remaining actions were suppressed"
        )
    return "".join(parts)


_NO_METRIC_NAMES = "this cluster's metric names are not all set in its settings"


def _error_rate_promql(state: Any, profile: Optional[Dict[str, str]]) -> str:
    """The fallback probe's query: the service's error rate over 5 minutes, or
    nothing for a cluster that has not said what its metrics are called."""
    from .metrics_profile import q_error_ratio
    from .skill_store import signature_from_alert

    if not profile:
        return ""
    service = signature_from_alert(_get(state, "alert_context")).service
    return q_error_ratio(profile, None if service == "unknown" else service, "5m")


def needs_reading_before_write(
    state: Any, action_requests: List[Dict[str, Any]]
) -> bool:
    """Whether the probe after these writes needs a reading taken first.

    The alert path has its own "before": the alert was firing (1.0). The
    error-rate fallback reads its metric only after the write, so without a
    reading taken here its "before" stays empty. Only a mutation is probed, so
    only a plan with one needs it.
    """
    alert_name = str(_get(_get(state, "alert_context"), "alert_name", "") or "").strip()
    if alert_name:
        return False
    return any(
        str((_get(request, "action", {}) or {}).get("action_type", "")).lower()
        not in NON_MUTATING_ACTIONS
        for request in action_requests
    )


async def reading_before_write(
    state: Any,
    tool_caller: Any,
    *,
    write_started: Optional[bool],
    profile: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """The error rate the fallback probe compares against, or why none was taken.

    ``write_started`` is whether Temporal already holds the remediation
    workflow for this plan. A job-worker restart re-enters ACT and joins that
    workflow, whose writes may have run already, so a reading taken then
    could follow the write and is not taken at all. ``None`` (Temporal could
    not say) is treated the same way: a "before" that may be an "after" is
    worse than none.
    """
    from datetime import datetime, timezone

    from .verification import parse_prom_value

    promql = _error_rate_promql(state, profile)
    reading: Dict[str, Any] = {"value": None, "taken_at": None, "promql": promql}
    if write_started is not False:
        reading["not_taken"] = (
            "the act step re-entered a remediation already under way, so a reading now could follow the write"
            if write_started
            else "Temporal could not say whether the write had already started"
        )
        return reading
    if not promql:
        reading["not_taken"] = _NO_METRIC_NAMES
        return reading
    try:
        response = await tool_caller("get_metric", {"query": promql})
    except Exception as exc:
        reading["not_taken"] = f"the metric query failed ({type(exc).__name__})"
        return reading
    reading["taken_at"] = datetime.now(timezone.utc).isoformat()
    reading["value"] = parse_prom_value(response)
    if reading["value"] is None:
        reading["not_taken"] = "the metric query returned no value"
    return reading


async def verify_live(
    state: Any,
    tool_caller: Any,
    wait_seconds: int = 0,
    reading_before: Optional[Dict[str, Any]] = None,
    profile: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Confirm a remediation worked by waiting for the incident's alert to clear.

    The alert that opened the incident is the objective a human would watch to
    call it over, and the only threshold here that isn't invented — so that is
    what gets re-checked, polled until it clears or the budget runs out.
    Incidents with no alert behind them (a manually opened one) fall back to the
    service's error rate, compared against ``reading_before`` (from
    :func:`reading_before_write`) when one was taken. Injected caller →
    testable without a live cluster.
    """
    from .skill_store import signature_from_alert
    from .verification import (
        VerificationOutcome,
        alert_state_promql,
        verify_alert_cleared,
        verify_remediation,
    )

    alert = _get(state, "alert_context")
    service = signature_from_alert(alert).service
    alert_name = str(_get(alert, "alert_name", "") or "").strip()

    if alert_name:
        outcome = await verify_alert_cleared(
            alert_name,
            service,
            tool_caller,
            settle_seconds=wait_seconds,
            # The budget has to outlast the alert's own averaging window, not
            # just the rollout. Typical rules here read
            # `rate(...[5m]) ... for: 3m`, so a *correct* fix cannot clear the
            # alert for ~5 minutes afterwards no matter how fast the new pod
            # comes up. At 300s a live slow-query remediation that worked was
            # graded FAILED and the incident moved to REMEDIATION_FAILED — the
            # alert cleared 40s later. Grading a working fix as broken is the
            # expensive direction of this error, so the default now covers the
            # window plus a rollout.
            timeout_seconds=int(os.getenv("VERIFY_ALERT_TIMEOUT_SECONDS", "600")),
            poll_seconds=int(os.getenv("VERIFY_ALERT_POLL_SECONDS", "30")),
            # …and the same reasoning bounds the other direction. Every
            # remediation here rolls a pod, `ALERTS` is labelled by pod, so
            # the firing series disappears the moment the old pod does —
            # before the replacement can prove anything. A clear reading is
            # only evidence once the alert has had its `for:` duration (3m on
            # these rules) plus a rollout to come back.
            min_clear_seconds=int(os.getenv("VERIFY_ALERT_MIN_CLEAR_SECONDS", "180")),
        )
        # Every outcome field, copied whole: a hand-picked list dropped
        # `original_value`, so the dashboard's probe "before" always read "Not
        # recorded". On this path it is 1.0: the alert was firing when it
        # opened the incident, and the gateway refuses a write to an incident
        # already RESOLVED, so no resolve had arrived when the write began.
        return {
            **asdict(outcome),
            "promql": alert_state_promql(alert_name, service),
            "signal": "alert_state",
            "alert_name": alert_name,
        }

    promql = _error_rate_promql(state, profile)
    threshold = float(os.getenv("VERIFY_ERROR_THRESHOLD", "0.05"))

    # The verdict reads only the current value against the threshold; the
    # reading before the write adds `improvement_pct` and the panel's
    # "before". Without one, `original_value` stays None and
    # `original_reading` says why, rather than either being left out.
    before = reading_before if isinstance(reading_before, dict) else {
        "value": None,
        "taken_at": None,
        "promql": promql,
        "not_taken": "no reading was taken before the write",
    }
    if not promql:
        return {
            **asdict(
                VerificationOutcome(
                    "UNKNOWN", None, None, threshold, 0.0, f"not measured: {_NO_METRIC_NAMES}"
                )
            ),
            "promql": promql,
            "signal": "error_rate",
            "original_reading": before,
        }
    value = before.get("value")
    outcome = await verify_remediation(
        promql,
        threshold,
        tool_caller,
        original_value=float(value) if isinstance(value, (int, float)) else None,
        wait_seconds=wait_seconds,
    )
    return {
        **asdict(outcome),
        "promql": promql,
        "signal": "error_rate",
        "original_reading": before,
    }

#!/usr/bin/env python3
"""
Integration test for the ACT pipeline.

Runs the real `_act_gate_node` end-to-end over the *real* pydantic models
(AgentState / RemediationPlan / AlertContext) and the real policy engine,
severity engine, policy gate, dry-run executor, and skill store — no mocks
except that live execution is off (dry-run), so no MCP/cluster is needed.

Skips cleanly when the full runtime stack (langchain/langgraph/sqlalchemy) is not
importable, so the dependency-light unit suite still runs everywhere.
"""

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# Backend import chain needs these present to build the engine at import time.
for k, v in {
    "POSTGRES_USER": "x", "POSTGRES_PASSWORD": "x", "POSTGRES_DB": "x",
    "POSTGRES_HOST": "localhost", "LLM_PROVIDER": "anthropic",
}.items():
    os.environ.setdefault(k, v)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from sre_agent.agent_state import AlertContext, RemediationAction, RemediationPlan
    from sre_agent.graph_builder import (
        _act_gate_node,
        _fix_description,
        _prepare_approval_node,
        code_fix_blocker,
    )
    from tests.write_bindings import bind_plan
except Exception as exc:  # pragma: no cover - env-dependent
    pytest.skip(f"full runtime stack unavailable: {exc}", allow_module_level=True)


SAVED = {
    "k8s_api_server": "https://k8s.test",
    "k8s_token": "k8s-token",
    "github_repo": "org/repo",
    "github_token": "gh-token",
}
METRIC_NAMES = {
    "service_label": "app", "request_metric": "web_hits_total", "status_label": "code",
    "error_regex": "5..", "latency_histogram": "web_seconds", "cpu_query": "x", "mem_query": "y",
}
CONTEXT = SimpleNamespace(
    organization_id="org-1", cluster_id="cluster-1", environment="production", credentials=SAVED
)


ERROR = "invalid literal for int() with base 10"
READY = dict(
    decision="requires_approval", released=True, runner_image="shop-tests:1", patch="",
    baseline_command=[], candidate_command=[], failure_signature=ERROR,
    alert_name="CheckoutHighErrorRate", seen_in_evidence=True,
)


def test_a_code_fix_with_nothing_missing_may_start():
    # No patch yet, so no commands either: the fix writer brings both.
    assert code_fix_blocker(**READY) == ""


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"decision": "blocked"}, "Policy does not allow"),
        ({"released": False}, "not approved"),
        ({"runner_image": ""}, "Test image"),
        ({"patch": "diff", "baseline_command": ["sh"]}, "no way to test it"),
        ({"failure_signature": " "}, "does not quote the error"),
        ({"failure_signature": "e r r o r"}, "too short"),
        ({"failure_signature": "checkoutHighErrorRate"}, "alert's name"),
        ({"seen_in_evidence": False}, "not in anything the tools"),
        ({"seen_in_evidence": None}, "could not be read back"),
    ],
)
def test_a_code_fix_that_could_not_be_trusted_says_why(change, reason):
    assert reason in code_fix_blocker(**{**READY, **change})


def test_the_fix_writer_is_told_which_commit_to_revert():
    assert _fix_description("revert_commit", "checkout", {"commit_sha": "7a6e223", "description": "It breaks ids."}) == (
        "Revert commit 7a6e223. It breaks ids."
    )
    assert _fix_description("code_fix", "checkout", {"description": "Accept letters."}) == "Accept letters."
    assert _fix_description("code_fix", "checkout", {}) == "checkout"


def test_code_fix_action_deferred_even_when_temporal_disabled(monkeypatch):
    # Phase E cutover (docs/ai/DECISIONS.md): a detected code-fix action must
    # always be deferred from the old single-gate execute_autonomous_live
    # path, never just when the deterministic pipeline happens to be ready to
    # start. Temporal is disabled in the test env (no TEMPORAL_ENABLED set)
    # AND temporalio isn't installed here (it's an optional extra graph_builder.py
    # falls back around — see its ImportError handler) — this is exactly the
    # "worst case" the cutover fix must still hold under: previously it left
    # the action's decision untouched and eligible for old-path live
    # execution. Asserted against the literal sentinel value, not the
    # temporalio-gated import, so this test runs without that optional extra.
    deferred_sentinel = "deferred_to_deterministic_pipeline"

    alert = AlertContext(
        alert_name="CheckoutNilPointer", severity="warning",
        labels={"service": "checkout-service", "namespace": "demo-app"}, annotations={},
    )
    plan = _plan("code_fix", "checkout-service")
    state = _state(plan, alert)
    state["incident_id"] = "inc-test-code-fix"
    report = asyncio.run(_act_gate_node(state))["metadata"]["act_report"]
    assert report["action_reports"][0]["decision"] == deferred_sentinel


def test_resolved_incident_never_creates_an_approval(monkeypatch):
    from sre_agent import approval_flow

    async def resolved(**_kwargs):
        return True

    monkeypatch.setattr(approval_flow, "incident_is_resolved", resolved)
    alert = AlertContext(
        alert_name="InventorySlowQueries",
        severity="warning",
        labels={"service": "inventory-service", "namespace": "demo-app"},
        annotations={},
    )
    state = _state(_plan("restart", "inventory-service"), alert)
    state["incident_id"] = "incident-resolved-before-approval"
    context = SimpleNamespace(
        credentials=SAVED,
        environment="production",
        cluster_id="22222222-2222-2222-2222-222222222222",
    )

    output = asyncio.run(_prepare_approval_node(state, context))

    assert "pending_approval" not in output["metadata"]
    report = output["metadata"]["act_report"]
    assert report["remediation_suppressed"]["reason"] == "incident_resolved"
    assert "no approval or live write" in report["summary"]


def test_resolved_incident_does_not_start_deterministic_code_fix(monkeypatch):
    from sre_agent import approval_flow

    async def resolved(**_kwargs):
        return True

    monkeypatch.setattr(approval_flow, "incident_is_resolved", resolved)
    alert = AlertContext(
        alert_name="CheckoutNilPointer",
        severity="warning",
        labels={"service": "checkout-service", "namespace": "demo-app"},
        annotations={},
    )
    state = _state(_plan("code_fix", "checkout-service"), alert)
    state["incident_id"] = "incident-resolved-before-act"
    context = SimpleNamespace(
        credentials=SAVED,
        environment="production",
        cluster_id="22222222-2222-2222-2222-222222222222",
    )

    report = asyncio.run(_act_gate_node(state, context))["metadata"]["act_report"]

    assert report["remediation_suppressed"]["reason"] == "incident_resolved"
    assert report["executed"] == []
    assert "code_fix" not in report


def test_human_reopen_clears_checkpointed_suppression(monkeypatch):
    from sre_agent import approval_flow

    async def unresolved(**_kwargs):
        return False

    monkeypatch.setattr(approval_flow, "incident_is_resolved", unresolved)
    alert = AlertContext(
        alert_name="InventorySlowQueries",
        severity="warning",
        labels={"service": "inventory-service", "namespace": "demo-app"},
        annotations={},
    )
    state = _state(None, alert)
    state["incident_id"] = "human-reopened-incident"
    state["metadata"] = {
        "remediation_suppressed": {"reason": "incident_resolved"}
    }
    context = SimpleNamespace(
        credentials=SAVED,
        environment="production",
        cluster_id="22222222-2222-2222-2222-222222222222",
    )

    prepared = asyncio.run(_prepare_approval_node(state, context))
    acted = asyncio.run(_act_gate_node(state, context))

    assert "remediation_suppressed" not in prepared["metadata"]
    assert "remediation_suppressed" not in acted["metadata"]


def test_remediation_action_accepts_code_fix_type():
    # Phase F: the planner can now propose action_type="code_fix" for
    # source-level bugs (docs/ai/PHASE5_DETERMINISTIC_PIPELINE_PLAN.md Phase F).
    action = RemediationAction(
        action_type="code_fix", target="checkout-service",
        parameters={"description": "nil pointer in handler.go"}, safety_check="sandbox-verified",
    )
    assert action.action_type == "code_fix"


@pytest.fixture(autouse=True)
def _isolate_generated_runbooks(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path))


def _plan(action_type, target, risk="low", rollback=None, parameters=None):
    return RemediationPlan(
        plan_id="p-int",
        hypothesis="integration test",
        actions=[RemediationAction(action_type=action_type, target=target,
                                   parameters=parameters or {"namespace": "demo-app"},
                                   safety_check="ok", rollback_plan=rollback)],
        estimated_duration="2m",
        risk_level=risk,
        requires_approval=(risk == "high"),
        verification_metrics=["error_rate"],
    )


def _state(plan, alert):
    labels = getattr(alert, "labels", None) or {}
    return {
        # As the graph's binding node leaves it: every write bound.
        "alert_context": alert,
        "remediation_plan": bind_plan(plan, service=labels.get("service", "")),
        "agent_results": {"metrics_agent": "ok"}, "reflector_analysis": None,
        "incident_id": None, "metadata": {},
    }


def test_low_severity_reversible_runs_autonomously_and_records_skill(monkeypatch):
    from sre_agent.confidence_calibration import CalibratedConfidence, Task
    import sre_agent.act_phase
    
    def fake_calibrated(raw, task, *args, **kwargs):
        if raw is None:
            raw = 0.9
        return CalibratedConfidence(
            task="diagnosis" if task == "hypothesis" else "remediation",
            raw_confidence=raw,
            calibrated_probability=0.99,
            artifact_version="mock",
            artifact_sha256="mock",
            autonomy_threshold=0.8
        )
        
    def fake_remediation(*args, **kwargs):
        return 0.9, fake_calibrated(0.9, "remediation")
    
    monkeypatch.setattr(sre_agent.act_phase, "_configured_confidence", fake_calibrated)
    monkeypatch.setattr(sre_agent.act_phase, "_configured_remediation_confidence", fake_remediation)
    monkeypatch.setattr(sre_agent.act_phase, "apply_skill_learning", lambda *args, **kwargs: {"recorded_skill": {"name": "mocked"}})

    # R10: severity is evidence-based — supply a complete calm telemetry set so
    # the gate can classify SEV4 without unknown-field escalation.
    alert = AlertContext(
        alert_name="InventorySlowQueries",
        severity="warning",
        labels={
            "service": "inventory-service",
            "namespace": "demo-app",
            "error_rate": "0.02",
            "slo_burn_rate": "0.5",
            "saturation": "0.1",
            "affected_services": "1",
            "affected_pods": "1",
            "dependency_count": "0",
            "duration_seconds": "60",
            "customer_scope": "single",
            "slo_breached": "false",
            "still_escalating": "false",
            "error_rate_slope": "0",
        },
        annotations={},
    )
    state = _state(_plan("restart", "inventory-service"), alert)
    state["reflector_analysis"] = {"confidence": 0.9, "confidence_calibrated": True}
    report = asyncio.run(_act_gate_node(state, CONTEXT))["metadata"]["act_report"]
    assert report["aggregate_decision"] == "autonomous"
    assert len(report["executed"]) == 1
    assert report["executed"][0]["command"].startswith("kubectl rollout restart")
    assert report["recorded_skill"] is not None  # self-improving loop fired


def test_live_act_hands_the_exact_action_batch_to_temporal(monkeypatch):
    """The graph owns policy; Temporal owns the per-action resume boundary."""
    from sre_agent import act_phase, approval_flow, temporal_client
    from sre_agent.confidence_calibration import CalibratedConfidence

    def fake_calibrated(raw, task, *args, **kwargs):
        return CalibratedConfidence(
            task="diagnosis" if task == "hypothesis" else "remediation",
            raw_confidence=0.9 if raw is None else raw,
            calibrated_probability=0.99,
            artifact_version="mock",
            artifact_sha256="mock",
            autonomy_threshold=0.8,
        )

    async def unresolved(**_kwargs):
        return False

    captured = {}

    async def execute_or_join(workflow, args, *, workflow_id, **_kwargs):
        captured["workflow"] = workflow
        captured["input"] = args[0]
        captured["workflow_id"] = workflow_id
        return {
            "status": "SUPPRESSED_ALERT_CLEARED",
            "live_results": [
                {
                    "action_type": "restart",
                    "target": "inventory-service",
                    "status": "EXECUTED",
                    "command": "restart inventory-service",
                    "detail": "done",
                },
                {
                    "action_type": "scale",
                    "target": "inventory-service",
                    "status": "REFUSED",
                    "command": "",
                    "detail": "incident_resolved: source alert cleared",
                    "rejection_code": "incident_resolved",
                },
            ],
        }

    monkeypatch.setattr(act_phase, "_configured_confidence", fake_calibrated)
    monkeypatch.setattr(
        act_phase,
        "_configured_remediation_confidence",
        lambda *_args, **_kwargs: (0.9, fake_calibrated(0.9, "remediation")),
    )
    monkeypatch.setattr(act_phase, "apply_skill_learning", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(approval_flow, "incident_is_resolved", unresolved)
    monkeypatch.setattr(temporal_client, "temporal_enabled", lambda: True)
    monkeypatch.setattr(temporal_client, "execute_or_join_workflow", execute_or_join)

    alert = AlertContext(
        alert_name="InventorySlowQueries",
        severity="warning",
        labels={
            "service": "inventory-service",
            "namespace": "demo-app",
            "error_rate": "0.02",
            "slo_burn_rate": "0.5",
            "saturation": "0.1",
            "affected_services": "1",
            "affected_pods": "1",
            "dependency_count": "0",
            "duration_seconds": "60",
            "customer_scope": "single",
            "slo_breached": "false",
            "still_escalating": "false",
            "error_rate_slope": "0",
        },
        annotations={},
    )
    plan = RemediationPlan(
        plan_id="p-live-temporal",
        hypothesis="integration test",
        actions=[
            RemediationAction(
                action_type="restart",
                target="inventory-service pods (all replicas)",
                parameters={"namespace": "demo-app"},
                safety_check="ok",
            ),
            # Two *different* mutations on purpose. The batch needs two
            # actions so the workflow below can execute one and refuse the
            # other once the alert clears, but a plan naming the same
            # mutation twice is now collapsed to one before it reaches
            # Temporal -- a second restart would cancel the rollout the
            # first one started.
            RemediationAction(
                action_type="scale",
                target="the inventory deployment",
                parameters={"namespace": "demo-app", "replicas": 4},
                safety_check="ok",
                # A scale-up without a stated way back is held for approval
                # at SEV4, and this test is about the autonomous path.
                rollback_plan="scale back to 2 replicas",
            ),
        ],
        estimated_duration="2m",
        risk_level="low",
        requires_approval=False,
        verification_metrics=["error_rate"],
    )
    state = _state(plan, alert)
    state["incident_id"] = "incident-live-temporal"
    state["reflector_analysis"] = {
        "confidence": 0.9,
        "confidence_calibrated": True,
    }
    context = SimpleNamespace(
        credentials=SAVED,
        organization_id="org-1",
        cluster_id="cluster-1",
        environment="production",
        live_fixes=True,
    )

    report = asyncio.run(_act_gate_node(state, context))["metadata"]["act_report"]

    assert captured["workflow_id"].startswith(
        "incident-live-remediation-incident-live-temporal-"
    )
    assert len(captured["input"].action_requests) == 2
    # Both targets were planner prose, and both arrive canonicalized -- which
    # is also what makes the duplicate check meaningful: two differently
    # worded targets become the same one here, and only then can two actions
    # be seen to be the same mutation.
    assert [r["action"]["target"] for r in captured["input"].action_requests] == [
        "inventory-service",
        "inventory-service",
    ]
    assert [r["action"]["action_type"] for r in captured["input"].action_requests] == [
        "restart",
        "scale",
    ]
    assert report["live_results"][0]["status"] == "EXECUTED"
    assert report["remediation_halted"]["reason"] == "incident_resolved"
    assert "verification" not in report


def test_live_summary_explains_post_clear_verification_skip():
    from sre_agent.act_phase import live_outcome_summary

    summary = live_outcome_summary(
        {
            "severity": "SEV2",
            "live_results": [
                {
                    "action_type": "scale",
                    "status": "EXECUTED",
                    "target": "inventory-service",
                },
                {
                    "action_type": "scale",
                    "status": "REFUSED",
                    "target": "inventory-service",
                    "rejection_code": "incident_resolved",
                },
            ],
            "remediation_halted": {"reason": "incident_resolved"},
        }
    )

    assert "1/2 mutating action(s) EXECUTED" in summary
    assert "Verification: skipped after the source alert cleared" in summary
    assert "nothing mutating executed" not in summary

def test_low_severity_reversible_waits_without_calibration():
    alert = AlertContext(
        alert_name="InventorySlowQueries",
        severity="warning",
        labels={
            "service": "inventory-service",
            "namespace": "demo-app",
            "error_rate": "0.02",
            "slo_burn_rate": "0.5",
            "saturation": "0.1",
            "affected_services": "1",
            "affected_pods": "1",
            "dependency_count": "0",
            "duration_seconds": "60",
            "customer_scope": "single",
            "slo_breached": "false",
            "still_escalating": "false",
            "error_rate_slope": "0",
        },
        annotations={},
    )
    report = asyncio.run(_act_gate_node(_state(_plan("restart", "inventory-service"), alert), CONTEXT))["metadata"]["act_report"]
    assert report["aggregate_decision"] == "requires_approval"
    assert report["executed"] == []
    assert report["confidence_status"] == "uncalibrated"
    assert report["recorded_skill"] is None



def test_critical_production_rollback_is_held_for_a_human_not_blocked():
    """Renamed from ..._without_approval_flag_is_blocked.

    The "approval flag" was `parameters["explicit_approval"]`, which no code
    path ever set and only the planner LLM could have set. The old assertion
    pinned a rollback that a human could not authorize and a prompt injection
    could. It must be held, not blocked — and still not executed.
    """
    alert = AlertContext(alert_name="CheckoutHighErrorRate", severity="critical",
                         labels={"service": "checkout-service", "namespace": "demo-app"}, annotations={})
    # Bound, as `rollback_binding` leaves it: an unbound rollback is blocked.
    bound = {"namespace": "demo-app", "rollback_binding": {
        "deployment": "checkout-service", "namespace": "demo-app",
        "to_template_hash": "aaa111", "expected_template_hash": "bbb222"}}
    plan = _plan("rollback", "checkout-service", risk="high", rollback="redeploy",
                 parameters=bound)
    report = asyncio.run(_act_gate_node(_state(plan, alert), CONTEXT))["metadata"]["act_report"]
    assert report["aggregate_decision"] == "requires_approval"
    assert len(report["executed"]) == 0


def test_no_plan_skips_act_cleanly():
    alert = AlertContext(alert_name="InventorySlowQueries", severity="warning",
                         labels={"service": "inventory-service"}, annotations={})
    state = {"alert_context": alert, "remediation_plan": None, "agent_results": {},
             "reflector_analysis": None, "incident_id": None, "metadata": {}}
    report = asyncio.run(_act_gate_node(state, CONTEXT))["metadata"]["act_report"]
    assert report["plan_present"] is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def _live_error_rate_run(monkeypatch, started):
    """An autonomous restart on an incident with no alert name, so the probe
    falls back to the error rate. Records the order of metric reads and the
    Temporal start."""
    from sre_agent import act_phase, approval_flow, executor, temporal_client
    from sre_agent.confidence_calibration import CalibratedConfidence

    def fake_calibrated(raw, task, *args, **kwargs):
        return CalibratedConfidence(
            task="diagnosis" if task == "hypothesis" else "remediation",
            raw_confidence=0.9 if raw is None else raw,
            calibrated_probability=0.99,
            artifact_version="mock",
            artifact_sha256="mock",
            autonomy_threshold=0.8,
        )

    async def unresolved(**_kwargs):
        return False

    events = []

    async def metrics(tool, args):
        written = any(kind == "write" for kind, _ in events)
        events.append(("read", args["query"]))
        return [{"value": [0, "0.01" if written else "0.4"]}]

    async def build_caller(_context):
        events.append(("build_caller", None))
        return metrics

    async def workflow_started(workflow_id):
        events.append(("asked_temporal", workflow_id))
        return started

    async def execute_or_join(workflow, args, *, workflow_id, **_kwargs):
        events.append(("write", workflow_id))
        return {
            "status": "COMPLETED",
            "live_results": [
                {"action_type": "restart", "target": "checkout-service", "status": "EXECUTED",
                 "command": "restart checkout-service", "detail": "done"},
            ],
        }

    monkeypatch.setattr(act_phase, "_configured_confidence", fake_calibrated)
    monkeypatch.setattr(
        act_phase,
        "_configured_remediation_confidence",
        lambda *_args, **_kwargs: (0.9, fake_calibrated(0.9, "remediation")),
    )
    monkeypatch.setattr(act_phase, "apply_skill_learning", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(approval_flow, "incident_is_resolved", unresolved)
    monkeypatch.setattr(temporal_client, "temporal_enabled", lambda: True)
    monkeypatch.setattr(temporal_client, "execute_or_join_workflow", execute_or_join)
    monkeypatch.setattr(temporal_client, "workflow_started", workflow_started)
    monkeypatch.setattr(executor, "build_metrics_tool_caller", build_caller)
    monkeypatch.setenv("VERIFICATION_WAIT_SECONDS", "0")

    alert = AlertContext(
        alert_name="",
        severity="warning",
        labels={
            "service": "checkout-service",
            "namespace": "demo-app",
            "error_rate": "0.02",
            "slo_burn_rate": "0.5",
            "saturation": "0.1",
            "affected_services": "1",
            "affected_pods": "1",
            "dependency_count": "0",
            "duration_seconds": "60",
            "customer_scope": "single",
            "slo_breached": "false",
            "still_escalating": "false",
            "error_rate_slope": "0",
        },
        annotations={},
    )
    plan = RemediationPlan(
        plan_id="p-live-error-rate",
        hypothesis="integration test",
        actions=[
            RemediationAction(
                action_type="restart",
                target="checkout-service",
                parameters={"namespace": "demo-app"},
                safety_check="ok",
            ),
        ],
        estimated_duration="2m",
        risk_level="low",
        requires_approval=False,
        verification_metrics=["error_rate"],
    )
    state = _state(plan, alert)
    state["incident_id"] = "incident-live-error-rate"
    state["reflector_analysis"] = {"confidence": 0.9, "confidence_calibrated": True}
    context = SimpleNamespace(
        credentials=SAVED, organization_id="org-1", cluster_id="cluster-1", environment="production",
        metrics_profile=lambda: METRIC_NAMES, live_fixes=True,
    )
    report = asyncio.run(_act_gate_node(state, context))["metadata"]["act_report"]
    return report, events


def test_error_rate_probe_reads_before_the_write_when_none_has_started(monkeypatch):
    """The fallback probe's "before" used to be empty: nothing read the metric
    until after the write. It is read once, ahead of the Temporal start, with
    the same caller the probe then reuses."""
    report, events = _live_error_rate_run(monkeypatch, started=False)

    kinds = [kind for kind, _ in events]
    assert kinds == ["asked_temporal", "build_caller", "read", "write", "read"]
    assert events[2][1] == events[4][1]  # the same error-rate query both times
    v = json.loads(json.dumps(report["verification"]))  # how it reaches the timeline
    assert v["signal"] == "error_rate"
    assert (v["original_value"], v["current_value"]) == (0.4, 0.01)
    assert v["improvement_pct"] == pytest.approx(97.5)
    assert v["status"] == "RESOLVED"
    assert v["original_reading"]["value"] == 0.4
    assert v["original_reading"]["taken_at"]
    assert "not_taken" not in v["original_reading"]


@pytest.mark.parametrize("started, why", [(True, "re-entered"), (None, "could not say")])
def test_error_rate_probe_takes_no_before_reading_once_the_write_may_have_run(monkeypatch, started, why):
    """A job-worker restart re-enters ACT and joins the workflow, whose writes
    may have run: a reading then could be an "after" labelled "before"."""
    report, events = _live_error_rate_run(monkeypatch, started=started)

    kinds = [kind for kind, _ in events]
    assert kinds == ["asked_temporal", "write", "build_caller", "read"]
    v = report["verification"]
    assert v["original_value"] is None
    assert v["original_reading"]["value"] is None
    assert why in v["original_reading"]["not_taken"]
    assert v["status"] == "RESOLVED"  # the verdict never depended on it

"""Alert → ACT gate → status oracle lifecycle."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

for k, v in {
    "POSTGRES_USER": "x",
    "POSTGRES_PASSWORD": "x",
    "POSTGRES_DB": "x",
    "POSTGRES_HOST": "localhost",
    "LLM_PROVIDER": "anthropic",
}.items():
    os.environ.setdefault(k, v)

try:
    from backend.models import IncidentStatus
    from sre_agent.agent_state import AlertContext, RemediationAction, RemediationPlan
    from sre_agent.execution_context import ExecutionContext
    from sre_agent.graph_builder import _act_gate_node
    from sre_agent.rollback_binding import bind_rollbacks
    from sre_agent.write_preconditions import bind_preconditions
    from sre_agent.incident_status import compute_incident_status
except Exception as exc:  # pragma: no cover
    pytest.skip(f"runtime stack unavailable: {exc}", allow_module_level=True)

# What the cluster saved. Without it there is nowhere to write, so the gate blocks.
CONTEXT = ExecutionContext(
    organization_id="00000000-0000-0000-0000-000000000001",
    cluster_id="00000000-0000-0000-0000-000000000002",
    namespace="demo-app",
    allowlist=("demo-app",),
    environment="production",
    credentials={"k8s_api_server": "https://k8s.example:6443", "k8s_token": "k8s-token"},
)


@pytest.fixture(autouse=True)
def _isolate_generated_runbooks(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNBOOKS_DIR", str(tmp_path))


def _plan(action_type: str, target: str, *, risk: str = "low", rollback=None):
    return RemediationPlan(
        plan_id="p-lifecycle",
        hypothesis="integration lifecycle",
        actions=[
            RemediationAction(
                action_type=action_type,
                target=target,
                parameters={"namespace": "demo-app"},
                safety_check="ok",
                rollback_plan=rollback,
            )
        ],
        estimated_duration="2m",
        risk_level=risk,
        requires_approval=(risk == "high"),
        verification_metrics=["error_rate"],
    )


def _state(plan, alert):
    return {
        "alert_context": alert,
        "remediation_plan": plan,
        "agent_results": {"metrics_agent": "ok"},
        "reflector_analysis": None,
        "incident_id": None,
        "metadata": {},
    }


@pytest.mark.integration
def test_alert_to_oracle_autonomous_path_can_resolve(monkeypatch):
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
    async def live_template(tool, args):
        # inventory-service's settled template, as the executor reports it.
        assert (tool, args) == ("get_rollout_state", {"name": "inventory-service", "namespace": "demo-app"})
        return {"status": "OK", "paused": False, "current_template_hash": "ccc333",
                "current_revision": 4, "current_images": {"inventory-service": "inventory:v4"}}

    state = _state(_plan("restart", "inventory-service"), alert)
    state["reflector_analysis"] = {"confidence": 0.9, "confidence_calibrated": True}
    # Every write is bound to the state it was judged on before the gate; an
    # unbound restart is blocked, so the autonomous path needs the graph's binding.
    state.update(asyncio.run(bind_preconditions(state, tool_caller=live_template)))
    assert state["remediation_plan"].actions[0].parameters["precondition"]["expected_template_hash"] == "ccc333"
    report = asyncio.run(
        _act_gate_node(state, CONTEXT)
    )["metadata"]["act_report"]

    assert report["aggregate_decision"] == "autonomous"
    assert report["executed"]

    payload = dict(report)
    payload.setdefault("plan_present", True)
    status = compute_incident_status(
        {},
        payload,
        SimpleNamespace(status="RESOLVED"),
    )
    assert status == IncidentStatus.PENDING_ACKNOWLEDGMENT


@pytest.mark.integration
def test_critical_alert_maps_to_awaiting_approval():
    alert = AlertContext(
        alert_name="CheckoutHighErrorRate",
        severity="critical",
        labels={"service": "checkout-service", "namespace": "demo-app"},
        annotations={},
    )
    plan = _plan("rollback", "checkout-service", risk="high", rollback="redeploy")

    async def rollout_history(tool, args):
        # checkout-service's history: v1 (good) then the v2 deploy now live.
        assert (tool, args) == ("get_rollout_state", {"name": "checkout-service", "namespace": "demo-app"})
        return {"status": "OK", "paused": False, "current_template_hash": "bbb222", "revisions": [
            {"template_hash": "bbb222", "revision": 2, "fingerprint": "f2", "created_at": "2026-10-19T10:00:02Z",
             "images": {"checkout": "checkout:v2"}},
            {"template_hash": "aaa111", "revision": 1, "fingerprint": "f1", "created_at": "2026-10-19T10:00:01Z",
             "images": {"checkout": "checkout:v1"}},
        ]}

    # The graph binds the rollback to that history before the approval gate.
    state = _state(plan, alert)
    state.update(asyncio.run(bind_rollbacks(state, tool_caller=rollout_history)))
    report = asyncio.run(_act_gate_node(state, CONTEXT))["metadata"]["act_report"]

    # Was "blocked", which contradicted this test's own name and its
    # AWAITING_APPROVAL assertion below: `compute_incident_status` mapped the
    # blocked plan to "awaiting approval" and told the human to go approve
    # something that no approval could ever unblock. A production rollback is
    # now held, so the plan and the status finally say the same thing.
    assert report["aggregate_decision"] == "requires_approval"
    assert report["executed"] == []

    payload = dict(report)
    payload.setdefault("plan_present", True)
    status = compute_incident_status({}, payload, None)
    assert status == IncidentStatus.AWAITING_APPROVAL

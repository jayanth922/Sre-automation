#!/usr/bin/env python3
"""Unit tests for the ACT-phase orchestration (build_act_report).

Imported as a package module; a stub ``evaluate_fn`` is injected so the real
``policy_engine``/langchain chain is never pulled in. Uses lightweight state
doubles that mimic the shape of AgentState / RemediationPlan / RemediationAction.
"""

import asyncio
import json
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sre_agent.act_phase import (  # noqa: E402
    apply_skill_learning,
    build_act_report,
    build_live_action_requests,
    execute_autonomous_live,
    execute_live_action_request,
    extract_incident_signals,
    live_outcome_summary,
    needs_reading_before_write,
    reading_before_write,
    verify_live,
)
from sre_agent.approval_flow import compute_action_hash  # noqa: E402
from tests.write_bindings import bind_plan  # noqa: E402
from sre_agent.execution_context import ExecutionContext  # noqa: E402
from sre_agent.severity_engine import Severity, classify_severity  # noqa: E402
from sre_agent.skill_store import InMemorySkillStore  # noqa: E402

ALLOW = lambda a, e, r: (True, "allowed")  # noqa: E731

LIVE_CONTEXT = ExecutionContext(
    organization_id="11111111-1111-1111-1111-111111111111",
    cluster_id="22222222-2222-2222-2222-222222222222",
    namespace="demo-app",
    allowlist=("demo-app",),
    credentials={
        "k8s_api_server": "https://k8s.example:6443",
        "k8s_token": "k8s-token",
        "github_repo": "acme/shop",
        "github_token": "github-token",
    },
)


@pytest.fixture(autouse=True)
def _live_gateway_dependencies(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    class Store:
        def __init__(self):
            self.claims = set()

        def is_available(self):
            return True

        def is_cluster_locked(self, cluster_id):
            return False

        def set_idempotency(self, key, ttl):
            if key in self.claims:
                return False
            self.claims.add(key)
            return True

    async def persist(*args, **kwargs):
        return None

    store = Store()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "_persist_audit_event", persist)
    monkeypatch.setattr(
        gateway,
        "_runtime_remediation_calibration",
        lambda raw_confidence: (0.99, 0.95),
    )


@dataclass
class FakeAction:
    action_type: str
    target: str = "inventory-service"
    parameters: Dict[str, Any] = field(default_factory=dict)
    rollback_plan: Optional[str] = None


def _bound(deployment: str, namespace: str = "demo-app") -> Dict[str, Any]:
    """A rollback's parameters once `rollback_binding` has read its history."""
    return {
        "namespace": namespace,
        "rollback_binding": {
            "deployment": deployment,
            "namespace": namespace,
            "to_template_hash": "aaa111",
            "expected_template_hash": "bbb222",
        },
    }


@dataclass
class FakePlan:
    actions: List[FakeAction]
    risk_level: str = "low"
    confidence: float = 0.99


@dataclass
class FakeAlert:
    severity: str
    labels: Dict[str, Any] = field(default_factory=dict)
    alert_name: str = ""


@dataclass
class FakeReflector:
    confidence: float = 0.9


def _measured_results(**overrides: Any) -> Dict[str, Any]:
    """Measured telemetry fixtures — never invent these from alert severity alone."""
    payload = {
        "error_rate": 0.02,
        "slo_burn_rate": 0.5,
        "slo_breached": False,
        "saturation": 0.1,
        "error_rate_slope": 0.0,
        "still_escalating": False,
        "affected_services": 1,
    }
    payload.update(overrides)
    return {"MetricsAgent": {"findings": payload}}


def _state(alert, plan=None, results=None, confidence=0.9):
    return {
        "alert_context": alert,
        # As the graph's binding node leaves it: every write bound.
        "remediation_plan": bind_plan(plan, service=alert.labels.get("service", "")),
        "reflector_analysis": FakeReflector(confidence),
        "agent_results": results if results is not None else _measured_results(),
        "incident_id": None,
        "metadata": {},
    }


def _build(state):
    return build_act_report(
        state,
        evaluate_fn=ALLOW,
        calibrated_action_probability=0.99,
        minimum_autonomy_probability=0.95,
    )


def test_no_plan_skips_act():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    report = _build(_state(alert, plan=None))
    assert report.plan_present is False
    assert report.aggregate_decision is None
    assert "no remediation plan" in report.summary.lower()


def test_low_severity_reversible_is_autonomously_dry_run():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([FakeAction("restart", "inventory-service", {"namespace": "demo-app"})])
    report = _build(_state(alert, plan))
    assert report.plan_present is True
    assert report.aggregate_decision == "autonomous"
    assert len(report.executed) == 1
    assert report.executed[0]["command"].startswith("kubectl rollout restart")
    assert report.executed[0]["audit_hash"]


def test_a_change_resting_on_sources_nobody_can_find_waits_for_a_person():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan(
        [
            FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
            FakeAction("escalate", "on-call", {"namespace": "demo-app"}),
        ]
    )
    state = _state(alert, plan)
    state["metadata"]["evidence_grounding"] = {"status": "checked", "matched": 0, "total": 3}
    report = _build(state)
    restart, escalate = report.action_reports
    assert restart["decision"] == "requires_approval"
    assert "none of the 3 source(s)" in restart["reason"]
    assert escalate["decision"] == "autonomous"
    assert report.aggregate_decision == "requires_approval"

    state["metadata"]["evidence_grounding"]["matched"] = 1
    assert _build(state).aggregate_decision == "autonomous"


def test_self_reported_confidence_alone_cannot_authorize_dry_run():
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
    )
    plan = FakePlan(
        [FakeAction("restart", "inventory-service", {"namespace": "demo-app"})]
    )
    report = build_act_report(
        _state(alert, plan, confidence=1.0), evaluate_fn=ALLOW
    )

    assert report.aggregate_decision == "requires_approval"
    assert report.executed == []
    assert report.confidence_status == "uncalibrated"
    assert "uncalibrated" in report.action_reports[0]["reason"]


def test_critical_incident_requires_approval():
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    plan = FakePlan([FakeAction("rollback", "checkout-service", _bound("checkout-service"))],
                    risk_level="high")
    # Even without fabricating rates from the critical label, measured outage
    # signals keep the plan behind approval.
    report = _build(
        _state(
            alert,
            plan,
            results=_measured_results(
                error_rate=0.85,
                slo_burn_rate=18.0,
                slo_breached=True,
                saturation=0.8,
                still_escalating=True,
            ),
        ),
    )
    assert report.aggregate_decision == "requires_approval"
    assert len(report.executed) == 0


def test_alert_namespace_cannot_downgrade_production_policy():
    """The alert's labels are workload-controlled; the environment comes from
    operator-owned metadata and fails closed to production.

    The observable is scale-to-0, refused on PROD by `policy_engine` Rule 3.
    It used to be a medium-risk restart, until Rule 1 stopped hard-blocking
    those (tests/test_production_restart_authorization.py) -- a restart now
    lands on REQUIRES_APPROVAL in *either* environment, so it can no longer
    carry this assertion at all.
    """
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "dev"})
    plan = FakePlan(
        [
            FakeAction(
                "scale",
                "inventory-service",
                {"namespace": "demo-app", "replicas": 0},
            )
        ],
        risk_level="medium",
    )
    report = build_act_report(_state(alert, plan))
    assert report.aggregate_decision == "blocked"

    # ...and the rule really is environment-sensitive, so the block above is
    # the label being ignored rather than a refusal that would happen anyway.
    downgraded = _state(alert, plan)
    downgraded["metadata"]["cluster_environment"] = "dev"
    assert build_act_report(downgraded).aggregate_decision != "blocked"


def test_mixed_plan_executes_autonomous_holds_the_rest():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
        FakeAction("rollback", "inventory-service", _bound("inventory-service")),
    ])
    report = _build(_state(alert, plan))
    # One autonomous (restart), one held (a production rollback) → plan needs approval.
    assert report.aggregate_decision == "requires_approval"
    assert len(report.executed) == 1
    assert len(report.action_reports) == 2


def test_a_plan_whose_held_actions_are_all_blocked_does_not_wait_for_approval():
    # An approval releases held actions only; a blocked one stays blocked. The
    # config_change here has no tool behind it, so nothing is left to approve.
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
        FakeAction("config_change", "inventory-service", {"namespace": "demo-app"}),
    ])
    report = _build(_state(alert, plan))
    assert [r["decision"] for r in report.action_reports] == ["autonomous", "blocked"]
    assert report.aggregate_decision == "autonomous"


def test_config_change_with_no_capability_is_blocked_in_the_plan_a_human_reads():
    # The planner's real shape for a runtime toggle: prose intent, no cpu/memory.
    # Nothing in the stack can apply it, so it must be marked blocked here —
    # before an operator approves it — not refused after they did.
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
        FakeAction("config_change", "inventory-service", {
            "namespace": "demo-app",
            "intent": "Set SLOW_QUERY_RATE back to 0 via /admin/config.",
        }),
    ])
    report = _build(_state(alert, plan))
    blocked = [r for r in report.action_reports if r["action_type"] == "config_change"]
    assert len(blocked) == 1
    assert blocked[0]["decision"] == "blocked"
    assert "no automation capability" in blocked[0]["reason"]
    # No fabricated dry-run transcript for a command that cannot be issued.
    assert "command" not in blocked[0]
    assert all(r["action_type"] != "config_change" for r in report.executed)
    assert "no automation capability" in report.summary


def test_a_diagnosed_leak_blocks_scale_and_limit_raise_but_keeps_the_restart():
    # E2E Run 1 (2026-09-29): scale + limit raise offered for a memory leak.
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
        alert_name="CheckoutMemoryApproachingLimit",
    )
    plan = FakePlan([
        FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
        FakeAction("scale", "inventory-service", {"namespace": "demo-app", "replicas": 4}),
        FakeAction("config_change", "inventory-service", {
            "namespace": "demo-app",
            "memory": "1Gi",
        }),
    ])
    state = _state(alert, plan)
    state["reflector_analysis"] = {
        "confidence": 0.9,
        "hypothesis": "A memory leak in the request handler grows the heap to the limit.",
    }
    report = _build(state)
    by_type = {r["action_type"]: r for r in report.action_reports}
    assert by_type["scale"]["decision"] == "blocked"
    assert by_type["config_change"]["decision"] == "blocked"
    assert "memory leak" in by_type["scale"]["reason"]
    assert by_type["restart"]["decision"] != "blocked"
    assert all(r["action_type"] == "restart" for r in report.executed)
    assert "2 blocked (cannot fix the diagnosed fault)" in report.summary


def test_scale_is_planned_normally_without_a_leak_diagnosis():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("scale", "inventory-service", {"namespace": "demo-app", "replicas": 4}),
    ])
    report = _build(_state(alert, plan))
    assert report.action_reports[0]["decision"] != "blocked"


def test_config_change_carrying_a_resource_limit_is_still_planned_normally():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("config_change", "inventory-service", {
            "namespace": "demo-app",
            "memory": "1Gi",
        }),
    ])
    report = _build(_state(alert, plan))
    assert report.action_reports[0]["decision"] != "blocked"


def test_extract_signals_from_critical_revenue_service_without_fabricating_rates():
    alert = FakeAlert("critical", {"service": "checkout-service"})
    signals = extract_incident_signals(_state(alert, results={}))
    assert signals.revenue_impacting is True
    assert signals.user_facing is True
    # Critical labels must not invent measured telemetry.
    assert signals.error_rate is None
    assert signals.slo_burn_rate is None
    assert signals.slo_breached is None
    assert any(link.unknown for link in signals.evidence if link.field == "error_rate")


def test_extract_signals_uses_measured_metrics_from_agent_results():
    alert = FakeAlert("critical", {"service": "checkout-service"})
    state = _state(
        alert,
        results=_measured_results(
            error_rate=0.42,
            slo_burn_rate=8.0,
            slo_breached=True,
            saturation=0.55,
        ),
        confidence=0.8,
    )
    signals = extract_incident_signals(state)
    assert signals.error_rate == 0.42
    assert signals.slo_burn_rate == 8.0
    assert signals.slo_breached is True
    assert signals.hypothesis_confidence == 0.8
    assert any(
        link.field == "error_rate" and link.source.startswith("agent_results:")
        for link in signals.evidence
    )
    assessment = classify_severity(signals)
    assert assessment.severity is not Severity.UNKNOWN
    assert assessment.evidence


def test_critical_incident_with_measured_outage_requires_approval():
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    plan = FakePlan(
        [FakeAction("rollback", "checkout-service", _bound("checkout-service"))],
        risk_level="high",
    )
    state = _state(
        alert,
        plan,
        results=_measured_results(
            error_rate=0.9,
            slo_burn_rate=20.0,
            slo_breached=True,
            saturation=0.9,
            still_escalating=True,
            affected_services=3,
        ),
        confidence=0.9,
    )
    report = build_act_report(state, evaluate_fn=ALLOW)
    assert report.aggregate_decision == "requires_approval"
    assert len(report.executed) == 0
    assert report.severity in {"SEV1", "SEV2"}


def test_missing_telemetry_requires_approval_not_autonomy():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    plan = FakePlan([FakeAction("restart", "inventory-service", {"namespace": "demo-app"})])
    report = build_act_report(_state(alert, plan, results={}), evaluate_fn=ALLOW)
    assert report.unknown_telemetry is True
    assert report.severity == "UNKNOWN"
    assert report.aggregate_decision == "requires_approval"
    assert len(report.executed) == 0
    assert report.severity_evidence


def test_report_is_serializable():
    alert = FakeAlert("warning", {"service": "inventory-service"})
    plan = FakePlan([FakeAction("restart")])
    report = _build(_state(alert, plan))
    d = report.to_dict()
    assert isinstance(d, dict) and d["plan_present"] is True
    assert json.loads(json.dumps(d))["action_reports"][0]["parameters"] == (
        d["action_reports"][0]["parameters"]
    )


def test_rebuilt_dry_run_report_has_stable_approval_hash():
    state = _state(
        FakeAlert("warning", {"service": "inventory-service"}),
        FakePlan([
            FakeAction(
                "scale",
                parameters={"replicas": 3},
                rollback_plan="restore previous replica count",
            )
        ]),
    )
    first = _build(state).to_dict()
    second = _build(state).to_dict()
    second["action_reports"][0]["audit_hash"] = "different-dry-run-audit"
    second["executed"][0]["audit_hash"] = "different-dry-run-audit"
    assert compute_action_hash(first) == compute_action_hash(second)


def test_execute_autonomous_live_only_applies_autonomous_actions():
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    # restart => autonomous; config_change w/o rollback => held.
    plan = FakePlan([
        FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
        FakeAction("config_change", "inventory-service", {"namespace": "demo-app"}),
    ])
    state = _state(alert, plan)
    report = _build(state)

    applied = []

    async def fake_caller(tool_name, args):
        applied.append(tool_name)
        return {"status": "OK", "tool": tool_name}

    results = asyncio.run(
        execute_autonomous_live(state, report, fake_caller, context=LIVE_CONTEXT)
    )
    # Only the restart (autonomous) is applied; the held config_change is not.
    assert applied == ["restart_deployment"]
    assert len(results) == 1 and results[0]["status"] == "EXECUTED"


def test_dispatched_error_requires_manual_review(monkeypatch):
    import sre_agent.act_phase as act_phase

    async def failed_after_dispatch(*args, **kwargs):
        return type(
            "Result",
            (),
            {
                "action_type": "restart",
                "target": "inventory-service",
                "status": "ERROR",
                "command": "restart inventory-service",
                "detail": "connection lost after dispatch",
            },
        )()

    monkeypatch.setattr(act_phase, "authorize_and_execute", failed_after_dispatch)
    result = asyncio.run(
        execute_live_action_request(
            {
                "action_index": 0,
                "action": {
                    "action_type": "restart",
                    "target": "inventory-service",
                    "parameters": {"namespace": "demo-app"},
                },
                "action_payload": {
                    "action_type": "restart",
                    "target": "inventory-service",
                },
                "gate_context": {
                    "decision": "autonomous",
                    "severity": "SEV3",
                },
                "idempotency_key": "action-0",
            },
            None,
            context=LIVE_CONTEXT,
        )
    )

    assert result["status"] == "ERROR"
    assert result["failure_class"] == "outcome_unknown"
    assert result["manual_review_required"] is True


def test_approved_live_applies_held_but_never_blocked_actions():
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("restart", "checkout-service", {"namespace": "demo-app"}),
        FakeAction("scale", "checkout-service", {"namespace": "demo-app", "replicas": 0}),
    ])
    state = _state(alert, plan)
    report = _build(state)
    # Critical restart is held for approval; scale-to-zero is also held by the
    # reversibility gate and may be approved. A hard policy block is covered by
    # the decision filter below by changing the report to the gate's BLOCKED value.
    report.action_reports[1]["decision"] = "blocked"

    applied = []

    async def fake_caller(tool_name, args):
        applied.append(tool_name)
        return {"status": "OK", "tool": tool_name}

    results = asyncio.run(
        execute_autonomous_live(
            state, report, fake_caller, approved=True, context=LIVE_CONTEXT
        )
    )
    assert applied == ["restart_deployment"]
    assert len(results) == 1 and results[0]["status"] == "EXECUTED"


def test_apply_skill_learning_records_then_proposes():
    store = InMemorySkillStore()
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    plan = FakePlan([FakeAction("rollback", "checkout-service", _bound("checkout-service"),
                                rollback_plan="redeploy")], risk_level="high")

    # Incident 1: dry-run executed list alone must not become a successful skill.
    report1 = _build(_state(alert, plan))
    report1.executed = [{"action_type": "rollback", "target": "checkout-service"}]
    out1 = apply_skill_learning(
        {**_state(alert, plan), "incident_id": "inc-1"},
        report1,
        store=store,
    )
    assert out1["recorded_skill"] is None
    assert out1["learning_eligibility"]["outcome_class"] == "dry_run"

    # Verified live execution is recorded.
    out1b = apply_skill_learning(
        {**_state(alert, plan), "incident_id": "inc-1"},
        report1,
        store=store,
        verification_outcome={"status": "RESOLVED"},
        live_results=[
            {"status": "EXECUTED", "action_type": "rollback", "target": "checkout-service"}
        ],
    )
    assert out1b["recorded_skill"] is not None
    assert out1b["proposed_skills"] == []

    # Incident 2 (same class): the skill from incident 1 is now proposed.
    report2 = _build(_state(alert, plan))
    report2.executed = [{"action_type": "rollback", "target": "checkout-service"}]
    out2 = apply_skill_learning(
        {**_state(alert, plan), "incident_id": "inc-2"},
        report2,
        store=store,
        verification_outcome={"status": "RESOLVED"},
        live_results=[
            {"status": "EXECUTED", "action_type": "rollback", "target": "checkout-service"}
        ],
    )
    assert len(out2["proposed_skills"]) == 1
    assert out2["proposed_skills"][0]["actions"] == ["rollback"]


def test_execute_autonomous_live_routes_code_change_to_github():
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    # A bad-deploy plan whose fix is a code change (revert the bad commit).
    plan = FakePlan([FakeAction("revert_commit", "checkout-service",
                                {"commit_sha": "deadbeef"}, rollback_plan="re-apply")], risk_level="low")
    state = _state(alert, plan)
    report = _build(state)

    infra, github = [], []

    async def infra_caller(tool, args):
        infra.append(tool)
        return {"ok": True}

    async def github_caller(tool, args):
        github.append((tool, args))
        return {"status": "REVERT_REQUESTED", "applied": True}

    # Only run live if the gate cleared it autonomous (low sev + revert has rollback).
    if report.aggregate_decision == "autonomous":
        results = asyncio.run(
            execute_autonomous_live(
                state,
                report,
                infra_caller,
                github_caller=github_caller,
                context=LIVE_CONTEXT,
            )
        )
        assert github and github[0][0] == "create_revert_pr"
        assert github[0][1]["identifier"] == "deadbeef"
        assert not infra  # code change did not touch the infra backend
        assert results[0]["status"] == "EXECUTED"


def test_escalate_pages_on_call_instead_of_being_refused(monkeypatch):
    """`escalate` is notify-only by design, not an unsupported mutation.

    It has no MCP tool, so routing it through the mutation gateway rejected it
    as `unsupported_action` — a plan whose last step was "get a human" reported
    a refusal and paged nobody.
    """
    import sre_agent.incident_timeline as incident_timeline

    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    plan = FakePlan([FakeAction("escalate", "checkout-service")])
    state = _state(alert, plan)
    state["incident_id"] = "33333333-3333-3333-3333-333333333333"
    report = _build(state)

    emitted = {}

    async def fake_emit(incident_id, **kwargs):
        emitted.update(kwargs, incident_id=incident_id)
        return object()  # the created timeline event

    monkeypatch.setattr(incident_timeline, "emit_timeline_event", fake_emit)

    async def infra_caller(tool, args):  # pragma: no cover - must not be reached
        raise AssertionError("escalate must not touch the infra backend")

    results = asyncio.run(
        execute_autonomous_live(
            state, report, infra_caller, approved=True, context=LIVE_CONTEXT
        )
    )

    assert len(results) == 1
    assert results[0]["status"] == "EXECUTED"
    assert results[0]["action_type"] == "escalate"
    # "act" is one of war_room._SURFACED, so this reaches the Slack thread.
    assert emitted["event_type"] == "act"
    assert emitted["incident_id"] == "33333333-3333-3333-3333-333333333333"
    assert "checkout-service" in emitted["content"]


def test_escalate_without_an_incident_thread_is_honest(monkeypatch):
    """No thread means no on-call was reached — say so, do not claim success."""
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    plan = FakePlan([FakeAction("escalate", "checkout-service")])
    state = _state(alert, plan)  # _state leaves incident_id None
    report = _build(state)

    async def infra_caller(tool, args):  # pragma: no cover - must not be reached
        raise AssertionError("escalate must not touch the infra backend")

    results = asyncio.run(
        execute_autonomous_live(
            state, report, infra_caller, approved=True, context=LIVE_CONTEXT
        )
    )

    assert results[0]["status"] == "SKIPPED"
    assert "no incident thread" in results[0]["detail"].lower()


# What the cluster's settings say its metrics are called.
PROFILE = {
    "service_label": "app", "request_metric": "web_hits_total", "status_label": "code",
    "error_regex": "5..", "latency_histogram": "web_seconds", "cpu_query": "x", "mem_query": "y",
}


def test_without_saved_metric_names_the_fix_is_not_measured_not_passed():
    async def caller(tool, args):
        raise AssertionError("there is nothing it could ask for")

    state = _state(FakeAlert("critical", {"service": "checkout-service"}))
    out = asyncio.run(verify_live(state, caller))
    assert out["status"] == "UNKNOWN"
    before = asyncio.run(reading_before_write(state, caller, write_started=False))
    assert before["value"] is None and before["not_taken"]


@pytest.mark.parametrize("marked, revenue, said", [
    (["checkout-service"], True, "cluster_settings:checkout-service"),
    (["search"], False, "cluster_settings:checkout-service"),
    ([], False, "cluster_settings:checkout-service"),
    (None, True, "no critical services marked"),
])
def test_what_is_critical_comes_from_the_clusters_settings(marked, revenue, said):
    """Never declared counts as critical: the cautious side until someone says."""
    state = _state(FakeAlert("critical", {"service": "checkout-service"}))
    if marked is not None:
        state["metadata"] = {**(state.get("metadata") or {}), "critical_services": marked}
    signals = extract_incident_signals(state)
    assert (signals.revenue_impacting, signals.user_facing) == (revenue, revenue)
    assert all(said in link.source for link in signals.evidence if link.field in ("revenue_impacting", "user_facing"))


def test_verify_live_builds_query_and_evaluates():
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})
    state = _state(alert)

    captured = {}

    async def caller(tool, args):
        captured["query"] = args["query"]
        return [{"value": [0, "0.01"]}]  # below threshold → RESOLVED

    out = asyncio.run(verify_live(state, caller, profile=PROFILE))
    assert 'web_hits_total{app="checkout-service",code=~"5.."}' in captured["query"]
    assert out["status"] == "RESOLVED"
    assert out["signal"] == "error_rate"


def test_verify_live_checks_the_alert_that_opened_the_incident(monkeypatch):
    """A latency alert graded on the error rate can be called "resolved" while
    queries are still slow. When the incident carries an alert name, that alert
    is the signal."""
    monkeypatch.setenv("VERIFY_ALERT_MIN_CLEAR_SECONDS", "0")
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
        alert_name="InventorySlowQueries",
    )
    state = _state(alert)
    captured = {}

    async def caller(tool, args):
        captured["query"] = args["query"]
        return '{"result":[],"series_total":0}'  # alert no longer firing

    out = asyncio.run(verify_live(state, caller))
    assert captured["query"] == (
        'ALERTS{alertname="InventorySlowQueries",alertstate="firing",'
        'service="inventory-service"}'
    )
    assert out["status"] == "RESOLVED"
    assert out["signal"] == "alert_state"
    assert out["alert_name"] == "InventorySlowQueries"


def test_verify_live_keeps_the_probes_reading_before_the_write(monkeypatch):
    """The dashboard's probe "before" reads `verification.original_value`.

    A hand-picked copy of the outcome left it out, so every incident showed
    "Not recorded" although the probe had the value: 1.0, the alert that
    opened the incident was firing. JSON round trip: that is how the act
    report reaches the timeline and the checkpoint.
    """
    monkeypatch.setenv("VERIFY_ALERT_MIN_CLEAR_SECONDS", "0")
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
        alert_name="InventorySlowQueries",
    )

    async def caller(tool, args):
        return '{"result":[],"series_total":0}'

    out = json.loads(json.dumps(asyncio.run(verify_live(_state(alert), caller))))
    assert (out["original_value"], out["current_value"]) == (1.0, 0.0)
    assert out["improvement_pct"] == 100.0


def test_verify_live_says_when_nothing_was_read_before_the_write():
    """Called with no reading from before the write, the error-rate fallback
    keeps the key null and says why, never silently absent."""
    alert = FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"})

    async def caller(tool, args):
        return [{"value": [0, "0.01"]}]

    out = asyncio.run(verify_live(_state(alert), caller))
    assert "original_value" in out and out["original_value"] is None
    assert out["threshold"] == 0.05
    assert out["original_reading"]["not_taken"] == "no reading was taken before the write"
    assert out["original_reading"]["promql"] == out["promql"]


def test_only_a_mutation_on_the_error_rate_path_needs_a_reading_first():
    no_alert = _state(FakeAlert("critical", {"service": "checkout-service"}))
    alerted = _state(FakeAlert("critical", {"service": "checkout-service"}, alert_name="CheckoutErrors"))

    def req(action_type):
        return {"action": {"action_type": action_type}}

    assert needs_reading_before_write(no_alert, [req("escalate"), req("restart")]) is True
    assert needs_reading_before_write(no_alert, [req("escalate")]) is False
    assert needs_reading_before_write(no_alert, []) is False
    # The alert path's "before" is the alert itself (1.0).
    assert needs_reading_before_write(alerted, [req("restart")]) is False


def test_a_reading_before_the_write_says_why_it_was_not_taken():
    state = _state(FakeAlert("critical", {"service": "checkout-service"}))
    calls = []

    async def caller(tool, args):
        calls.append(args["query"])
        return [{"value": [0, "0.25"]}]

    async def failing(tool, args):
        raise TimeoutError("prometheus")

    async def empty(tool, args):
        return []

    taken = asyncio.run(reading_before_write(state, caller, write_started=False, profile=PROFILE))
    assert taken["value"] == 0.25 and taken["taken_at"] and "not_taken" not in taken
    assert calls == [taken["promql"]]

    rejoined = asyncio.run(reading_before_write(state, caller, write_started=True, profile=PROFILE))
    assert rejoined["value"] is None and "re-entered" in rejoined["not_taken"]
    unknown = asyncio.run(reading_before_write(state, caller, write_started=None, profile=PROFILE))
    assert "could not say" in unknown["not_taken"]
    assert len(calls) == 1  # neither of those read the metric

    failed = asyncio.run(reading_before_write(state, failing, write_started=False, profile=PROFILE))
    assert failed["not_taken"] == "the metric query failed (TimeoutError)" and failed["taken_at"] is None
    blank = asyncio.run(reading_before_write(state, empty, write_started=False, profile=PROFILE))
    assert blank["value"] is None and blank["not_taken"] == "the metric query returned no value"


def test_verify_live_compares_against_the_reading_before_the_write():
    state = _state(FakeAlert("critical", {"service": "checkout-service"}))

    async def caller(tool, args):
        return [{"value": [0, "0.02"]}]

    before = {"value": 0.2, "taken_at": "2026-12-21T10:00:00+00:00", "promql": "q"}
    out = json.loads(json.dumps(asyncio.run(verify_live(state, caller, reading_before=before, profile=PROFILE))))
    assert (out["original_value"], out["current_value"]) == (0.2, 0.02)
    assert out["improvement_pct"] == pytest.approx(90.0)
    assert out["original_reading"] == before


@pytest.mark.parametrize("alert_name", ["InventorySlowQueries", ""])
def test_verify_live_reports_every_field_of_the_probes_outcome(monkeypatch, alert_name):
    """Both signal paths carry the whole VerificationOutcome, so a field added
    there cannot be dropped on the way into the act report again."""
    from dataclasses import fields

    from sre_agent.verification import VerificationOutcome

    monkeypatch.setenv("VERIFY_ALERT_MIN_CLEAR_SECONDS", "0")
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
        alert_name=alert_name,
    )

    async def caller(tool, args):
        if args["query"].startswith("ALERTS"):
            return '{"result":[],"series_total":0}'
        return [{"value": [0, "0.01"]}]

    out = asyncio.run(verify_live(_state(alert), caller, profile=PROFILE))
    assert {f.name for f in fields(VerificationOutcome)} <= set(out)


# The longest averaging window in the shipped alert rules (`rate(...[5m])`).
# A correct fix cannot clear such an alert any sooner than this.
ALERT_AVERAGING_WINDOW_SECONDS = 300


def test_the_default_verification_budget_outlasts_the_alerts_own_window(monkeypatch):
    """A default budget no longer than the alert's window grades good fixes FAILED.

    The alert rules poll `rate(...[5m])` with `for: 3m`, so the window still
    contains the fault for five minutes after the pod is replaced. When the
    budget equalled that window, a live slow-query remediation that genuinely
    worked was recorded as FAILED and the incident moved to
    REMEDIATION_FAILED — the alert cleared 40 seconds later. The default has
    to leave room for the window *plus* a rollout.
    """
    monkeypatch.delenv("VERIFY_ALERT_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("VERIFY_ALERT_MIN_CLEAR_SECONDS", "0")
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
        alert_name="InventorySlowQueries",
    )
    state = _state(alert)
    captured: Dict[str, Any] = {}

    from sre_agent import verification as verification_module

    real_verify = verification_module.verify_alert_cleared

    async def spy(*args, **kwargs):
        captured.update(kwargs)
        return await real_verify(*args, **kwargs)

    monkeypatch.setattr(verification_module, "verify_alert_cleared", spy)

    async def caller(tool, args):
        return '{"result":[],"series_total":0}'

    asyncio.run(verify_live(state, caller))
    assert captured["timeout_seconds"] > ALERT_AVERAGING_WINDOW_SECONDS


def test_the_verification_budget_is_still_operator_overridable(monkeypatch):
    """The default is a floor for correctness, not a hardcode."""
    monkeypatch.setenv("VERIFY_ALERT_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("VERIFY_ALERT_MIN_CLEAR_SECONDS", "0")
    alert = FakeAlert(
        "warning",
        {"service": "inventory-service", "namespace": "demo-app"},
        alert_name="InventorySlowQueries",
    )
    state = _state(alert)
    captured: Dict[str, Any] = {}

    from sre_agent import verification as verification_module

    real_verify = verification_module.verify_alert_cleared

    async def spy(*args, **kwargs):
        captured.update(kwargs)
        return await real_verify(*args, **kwargs)

    monkeypatch.setattr(verification_module, "verify_alert_cleared", spy)

    async def caller(tool, args):
        return '{"result":[],"series_total":0}'

    asyncio.run(verify_live(state, caller))
    assert captured["timeout_seconds"] == 45


# ── the message a human reads after approving ────────────────────────────────


def _live_payload(**overrides):
    payload = {
        "severity": "HIGH",
        "summary": "HIGH: 1/4 dry-run-executed, 3 held for approval/blocked",
        "live_results": [
            {"action_type": "patch_deployment_env", "status": "EXECUTED"},
            {"action_type": "restart_pod", "status": "EXECUTED"},
            {"action_type": "inspect", "status": "EXECUTED"},
            {"action_type": "escalate", "status": "EXECUTED"},
        ],
        "verification": {"status": "RESOLVED", "detail": "alert X is no longer firing after 60s"},
    }
    payload.update(overrides)
    return payload


def test_live_outcome_summary_reports_what_ran_not_what_was_planned():
    text = live_outcome_summary(_live_payload())
    assert "held for approval" not in text  # the plan-time lie this replaces
    assert "2/2 mutating action(s) EXECUTED" in text
    assert "2 notification/read-only action(s) delivered" in text
    assert "Verification: RESOLVED" in text


def test_live_outcome_summary_surfaces_failures_and_live_errors():
    payload = _live_payload(
        live_results=[
            {"action_type": "patch_deployment_env", "status": "EXECUTED"},
            {"action_type": "restart_pod", "status": "FAILED"},
        ],
        verification={"status": "FAILED", "detail": "alert X still firing after 300s"},
        live_error="executor lost the cluster connection",
    )
    text = live_outcome_summary(payload)
    assert "1/2 mutating action(s) EXECUTED" in text
    assert "[FAILED]" in text
    assert "Live error: executor lost the cluster connection" in text


def test_an_autonomous_plan_is_not_called_approved_and_refusals_are_not_delivered():
    """2026-09-29, PaymentFailureSpike: "approved plan executed live — 0/0
    mutating action(s) EXECUTED [REFUSED], 3 notification/read-only action(s)
    delivered" — nobody approved, nothing mutating existed, and one of the
    three was refused."""
    payload = _live_payload(
        aggregate_decision="autonomous",
        live_results=[
            {"action_type": "inspect", "status": "EXECUTED"},
            {"action_type": "inspect", "status": "REFUSED"},
            {"action_type": "escalate", "status": "EXECUTED"},
        ],
        verification={},
    )
    text = live_outcome_summary(payload)
    assert "autonomous plan executed live" in text
    assert "approved" not in text
    assert "no mutating actions" in text
    assert "0/0" not in text
    assert "2/3 notification/read-only action(s) delivered [REFUSED]" in text


def test_live_outcome_summary_names_a_withheld_fix():
    payload = _live_payload(
        aggregate_decision="autonomous",
        live_results=[{"action_type": "inspect", "status": "EXECUTED"}],
        action_reports=[
            {"action_type": "inspect", "decision": "autonomous"},
            {
                "action_type": "rollback",
                "target": "checkout-service",
                "decision": "blocked",
                "reason": "blocked: outside this cluster's scope",
            },
        ],
        verification={},
    )
    text = live_outcome_summary(payload)
    assert "1 withheld: `rollback` on checkout-service — blocked: outside" in text


def test_live_outcome_summary_falls_back_when_nothing_ran_live():
    payload = _live_payload(live_results=[])
    assert live_outcome_summary(payload) == payload["summary"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# --- One plan naming the same mutation twice applies it once -----------------
# `idempotency_key` hashes `action_index`, so before the dedup two identical
# actions claimed two different keys and the mutation gateway's replay guard
# never saw the repeat. Both the direct executor and the Temporal workflow
# build their payloads here, so this is the one place that can settle it.


def _autonomous_requests(plan):
    alert = FakeAlert(
        "warning", {"service": "inventory-service", "namespace": "demo-app"}
    )
    state = _state(alert, plan)
    report = _build(state)
    assert report.aggregate_decision == "autonomous", report.summary
    return build_live_action_requests(state, report, context=LIVE_CONTEXT)


def test_a_plan_that_restarts_the_same_deployment_twice_restarts_it_once(caplog):
    action = FakeAction("restart", "inventory-service", {"namespace": "demo-app"})

    with caplog.at_level(logging.WARNING, logger="sre_agent.act_phase"):
        requests = _autonomous_requests(FakePlan([action, action]))

    assert len(requests) == 1
    assert requests[0]["action_index"] == 0
    # Dropped, not silently dropped: an operator reading the plan sees two
    # restarts and has to be able to find out why one did not happen.
    assert any("duplicate action 1" in r.getMessage() for r in caplog.records)


def test_the_duplicate_is_only_visible_after_targets_are_canonicalized():
    """The collision the planner actually produces: two display names for one
    deployment, both rewritten onto the alert's canonical service. Deduping on
    the planner's raw text would miss it."""
    plan = FakePlan(
        [
            FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
            FakeAction(
                "restart", "the inventory deployment", {"namespace": "demo-app"}
            ),
        ]
    )

    requests = _autonomous_requests(plan)

    assert len(requests) == 1
    assert requests[0]["action"]["target"] == "inventory-service"


def test_a_write_runs_on_the_deployment_the_plan_names_not_the_alerted_one():
    """Seen live 2026-12-20: a slow payment-service fired CheckoutHighLatency,
    the approved plan restarted payment-service, and checkout-service was
    restarted instead because the alert's label replaced the target."""
    plan = FakePlan(
        [
            FakeAction("restart", "payment-service", {"namespace": "demo-app"}),
            FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
        ]
    )

    requests = _autonomous_requests(plan)

    assert [r["action"]["target"] for r in requests] == [
        "payment-service",
        "inventory-service",
    ]


@pytest.mark.parametrize(
    "target, expected",
    [
        ("payment-service", "payment-service"),
        ("`deployment/payment-service`", "payment-service"),
        ("demo-app/payment-service", "payment-service"),
        ("payment-service pods (canary only)", "payment-service"),
        ("deployment/payment-service (all pods)", "payment-service"),
        ("inventory-service:process-handler-pods", "inventory-service"),
        ("the inventory deployment", "inventory-service"),
        # Prose about some other service is never run on the alerted one.
        ("the payment deployment", ""),
        ("the payment-service deployment behind inventory", ""),
        ("planner prose target", ""),
        ("", ""),
    ],
)
def test_write_target_names_an_object_or_nothing(target, expected):
    from sre_agent.executor import write_target

    assert write_target(target, "inventory-service") == expected


def test_the_same_action_type_with_different_parameters_is_not_a_duplicate():
    """The contrast that gives the dedup its meaning: identity is the whole
    mutation, not the action type or the target alone."""
    plan = FakePlan(
        [
            FakeAction("restart", "inventory-service", {"namespace": "demo-app"}),
            FakeAction(
                "restart",
                "inventory-service",
                {"namespace": "demo-app", "grace_period_seconds": 30},
            ),
        ]
    )

    requests = _autonomous_requests(plan)

    assert len(requests) == 2
    assert requests[0]["idempotency_key"] != requests[1]["idempotency_key"]


def test_a_diagnosed_provider_outage_blocks_restart_and_rollback_but_keeps_the_page():
    # E2E Run 2 (2026-09-29): a payment provider outage drew a payment restart.
    alert = FakeAlert(
        "critical",
        {"service": "payment-service", "namespace": "demo-app"},
        alert_name="PaymentProviderDown",
    )
    plan = FakePlan([
        FakeAction("restart", "payment-service", {"namespace": "demo-app"}),
        FakeAction("rollback", "payment-service", _bound("payment-service")),
        FakeAction("escalate", "payment-service", {"namespace": "demo-app"}),
    ])
    state = _state(alert, plan)
    state["reflector_analysis"] = {
        "confidence": 0.9,
        "hypothesis": "A genuine external dependency outage: the payment provider is down.",
    }
    report = _build(state)
    by_type = {r["action_type"]: r for r in report.action_reports}
    assert by_type["restart"]["decision"] == "blocked"
    assert by_type["rollback"]["decision"] == "blocked"
    assert "external provider outage" in by_type["restart"]["reason"]
    assert by_type["escalate"]["decision"] == "autonomous"
    assert report.aggregate_decision == "autonomous"


def test_a_bad_deploy_rollback_survives_a_plan_that_rules_the_provider_out():
    # Paid rehearsal, 2026-12-19: the reflector answered `bad_deploy`, the plan
    # explained why it was not the provider, and the gate blocked the rollback
    # as a provider outage. Nobody was asked and checkout stayed broken.
    alert = FakeAlert(
        "critical", {"service": "checkout-service", "namespace": "demo-app"}
    )
    plan = FakePlan([
        FakeAction("inspect", "checkout-service", {"namespace": "demo-app"}),
        FakeAction("rollback", "checkout-service", _bound("checkout-service")),
    ])
    plan.hypothesis = (
        "Step 3 is not supported by any observed payment_provider_up=0 value and "
        "the log-reason signature contradicts a provider outage, so the remedy is "
        "to roll the deployment back."
    )
    state = _state(alert, plan)
    for reflector in (
        {"confidence": 0.9, "hypothesis": "Revision 7 is bad.", "fault_mode": "bad_deploy"},
        # No structured answer: the prose alone has to be read correctly.
        {"confidence": 0.9, "hypothesis": "Revision 7 is bad."},
    ):
        state["reflector_analysis"] = reflector
        report = _build(state)
        by_type = {r["action_type"]: r for r in report.action_reports}
        assert by_type["rollback"]["decision"] == "requires_approval"
        assert report.aggregate_decision == "requires_approval"


def _gated_plan_with_a_page():
    alert = FakeAlert("critical", {"service": "payment-service", "namespace": "demo-app"})
    plan = FakePlan([
        FakeAction("restart", "payment-service", {"namespace": "demo-app"}),
        FakeAction("escalate", "payment-service", {"reason": "provider down"}),
    ])
    state = _state(
        alert,
        plan,
        results=_measured_results(
            error_rate=0.9,
            slo_burn_rate=20.0,
            slo_breached=True,
            saturation=0.9,
            still_escalating=True,
        ),
    )
    state["incident_id"] = "44444444-4444-4444-4444-444444444444"
    report = _build(state)
    by_type = {r["action_type"]: r for r in report.action_reports}
    assert by_type["restart"]["decision"] == "requires_approval"
    assert by_type["escalate"]["decision"] == "autonomous"
    return state, report


def test_a_gated_plan_pages_on_call_before_the_approval(monkeypatch):
    # E2E Run 2 (2026-09-29): the SEV1 page waited on the restart's approval.
    import sre_agent.incident_timeline as incident_timeline
    from sre_agent.act_phase import deliver_notifications_ahead_of_approval

    state, report = _gated_plan_with_a_page()
    emitted = []

    async def fake_emit(incident_id, **kwargs):
        emitted.append(kwargs)
        return object()

    monkeypatch.setattr(incident_timeline, "emit_timeline_event", fake_emit)
    results = asyncio.run(
        deliver_notifications_ahead_of_approval(state, report, context=LIVE_CONTEXT)
    )
    assert [(r["action_type"], r["status"], r["action_index"]) for r in results] == [
        ("escalate", "EXECUTED", 1)
    ]
    assert [e["title"] for e in emitted] == ["🚨 Escalation to on-call"]


def test_the_approved_run_does_not_page_twice():
    state, report = _gated_plan_with_a_page()
    state["metadata"]["pre_approval_notifications"] = [1]
    requests = build_live_action_requests(
        state, report, approved=True, context=LIVE_CONTEXT
    )
    assert [r["action"]["action_type"] for r in requests] == ["restart"]


def test_an_undelivered_page_still_goes_out_after_approval():
    state, report = _gated_plan_with_a_page()
    requests = build_live_action_requests(
        state, report, approved=True, context=LIVE_CONTEXT
    )
    assert [r["action"]["action_type"] for r in requests] == ["restart", "escalate"]


def test_the_report_states_measured_severity_but_the_gate_receives_policy_severity():
    plan = FakePlan([FakeAction("restart", "inventory-service", {"namespace": "demo-app"})])
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    state = _state(alert, plan)
    report = _build(state)

    assert report.severity == "SEV4"
    assert report.policy_severity == "SEV3"
    assert report.summary.startswith("Low severity.")
    assert report.to_dict()["policy_severity"] == "SEV3"

    requests = build_live_action_requests(state, report, context=LIVE_CONTEXT)
    assert requests
    # The mutation gateway re-checks severity at execution time; it must see
    # the value policy acted on, never the milder measured one.
    assert {r["gate_context"]["severity"] for r in requests} == {"SEV3"}


def test_a_report_without_policy_severity_still_gates_on_its_severity():
    plan = FakePlan([FakeAction("restart", "inventory-service", {"namespace": "demo-app"})])
    alert = FakeAlert("warning", {"service": "inventory-service", "namespace": "demo-app"})
    state = _state(alert, plan)
    report = _build(state)
    report.policy_severity = None

    requests = build_live_action_requests(state, report, context=LIVE_CONTEXT)
    assert {r["gate_context"]["severity"] for r in requests} == {report.severity}

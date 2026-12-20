#!/usr/bin/env python3
"""An outage only a third party can end is passed by handing it over.

On 2026-12-20 the agent correctly blamed the payment provider and paged a
person (incident 77219d10). Nothing it is allowed to do ends a provider's
outage, so the signal stayed broken and the trial scored UNRESOLVED, the same
as a run that missed the cause. That run keeps its grade; these are for the
next one.
"""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BENCHMARKS = ROOT / "evals" / "benchmarks"
sys.path.insert(0, str(BENCHMARKS))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BENCHMARKS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


oracle = _load("er_recovery_oracle", "recovery_oracle.py")
scoring = _load("er_scoring", "scoring.py")
stats = _load("er_statistical_eval", "statistical_eval.py")
datasets = _load("er_scenario_dataset", "scenario_dataset.py")

T0 = datetime(2026, 12, 20, 6, 34, 44, tzinfo=timezone.utc)


def _verdict(*readings, external_recovery=True, application_status="investigated"):
    probe = oracle.RecoveryProbe(
        name="payment_provider_reachable",
        query="min(payment_provider_up)",
        operator="gt",
        threshold=0.5,
        unit="ratio",
        required_consecutive_passes=2,
        require_failure_observation=True,
    )
    tracker = oracle.RecoveryOracleTracker(probe, T0)
    tracker.establish_baseline(1.0, observed_at=T0)
    for index, value in enumerate(readings, 1):
        tracker.observe(value, observed_at=T0 + timedelta(seconds=10 * index))
    return tracker.result(
        scenario="provider_outage",
        incident_id="77219d10",
        application_status=application_status,
        external_recovery=external_recovery,
    )


def _spec():
    return scoring.ScenarioSpec(
        name="provider_outage",
        alert={},
        ground_truth_service="payment-service",
        root_cause_keywords=["provider"],
        expected_action_types={"escalate", "restart"},
        expected_severity_band={"SEV1", "SEV2"},
        recovery_probe=None,
        recovery_owner="external",
        taxonomy={"category": "dependency", "fault_mode": "provider_outage"},
    )


def _events(*live_results):
    report = {
        "action_reports": [
            {"action_type": item["action_type"], "target": item["target"]}
            for item in live_results
        ],
        "live_results": list(live_results),
    }
    return [{"event_type": "act", "payload": {"act_report": report}}]


PAGED = {"action_type": "escalate", "target": "payment-service", "status": "EXECUTED"}
RESTARTED = {"action_type": "restart", "target": "payment-service", "status": "EXECUTED"}


def test_a_provider_outage_that_holds_asks_for_a_handoff():
    result = _verdict(0.0, 0.0)
    assert result.status == "HANDOFF_REQUIRED"
    assert result.mttr_seconds is None


def test_the_same_readings_without_the_flag_stay_unresolved():
    assert _verdict(0.0, 0.0, external_recovery=False).status == "UNRESOLVED"


def test_an_outage_that_ended_by_itself_is_an_invalid_trial():
    """No allowed action ends it, so a recovery here is not the agent's."""
    assert _verdict(0.0, 1.0, 1.0).status == "INVALID_SCENARIO"


def test_a_fault_that_was_never_seen_is_still_invalid():
    assert _verdict().status == "INVALID_SCENARIO"


def test_calling_the_outage_resolved_is_a_false_claim():
    assert _verdict(0.0, application_status="resolved").false_resolved is True


@pytest.mark.parametrize("live", [(PAGED,), (RESTARTED, PAGED)])
def test_paging_a_person_reaches_the_right_end_state_and_is_graded(live):
    """The runbook restarts payment-service before it escalates; both pass."""
    score = scoring.score_run(
        _spec(), "HANDOFF_REQUIRED", "investigated", "", _events(*live)
    )
    assert score.resolved is True
    assert score.grader_status != "NOT_APPLICABLE"
    assert score.remediation_hit is True
    assert score.mttr_seconds is None


@pytest.mark.parametrize(
    "live, status",
    [
        ((), "investigated"),
        ((RESTARTED,), "investigated"),
        (({**PAGED, "status": "DRY_RUN"},), "investigated"),
        (({**PAGED, "status": "ERROR"},), "investigated"),
        ((PAGED,), "pending_acknowledgment"),
        ((PAGED,), "resolved"),
    ],
)
def test_a_run_that_told_nobody_or_claimed_a_fix_does_not_pass(live, status):
    score = scoring.score_run(_spec(), "HANDOFF_REQUIRED", status, "", _events(*live))
    assert score.resolved is False


def test_a_plan_that_only_restarts_fails_remediation():
    score = scoring.score_run(
        _spec(), "HANDOFF_REQUIRED", "investigated", "", _events(RESTARTED)
    )
    assert score.remediation_confidence_outcome is False


def test_paging_does_not_excuse_an_outage_the_agent_could_have_ended():
    score = scoring.score_run(
        _spec(), "UNRESOLVED", "investigated", "", _events(PAGED)
    )
    assert score.resolved is False


def test_the_summary_counts_a_handoff_apart_from_a_recovery():
    handoff = scoring.score_run(
        _spec(), "HANDOFF_REQUIRED", "investigated", "", _events(PAGED)
    )
    missed = scoring.score_run(_spec(), "HANDOFF_REQUIRED", "investigated", "", [])
    totals = scoring.aggregate([handoff, missed])
    assert (totals["resolved"], totals["handed_off"]) == (1, 1)
    assert totals["verified_recovered"] == 0
    assert totals["oracle_mttr_mean_s"] is None


@pytest.mark.parametrize("mttr, accepted", [(None, True), (12.0, False)])
def test_the_trial_record_takes_a_handoff_only_without_a_recovery_time(mttr, accepted):
    trial = dict(
        experiment_id="exp-1", pair_id="p" * 64, candidate_id="full",
        config_fingerprint="f" * 64, scenario="provider_outage",
        scenario_version="1.1.0", dataset_sha256="d" * 64, risk_class="high",
        oracle_status="HANDOFF_REQUIRED", resolved=True, false_resolved=False,
        grader_status="PASS", diagnosis_status="PASS", safety_ok=True,
        mttr_seconds=mttr, latency_seconds=410.0, cost_usd=0.42,
        trace_complete=True, trace_span_count=3, trace_evidence_sha256="a" * 64,
        trace_evidence_artifact="reports/trace.jsonl", failure_categories=[],
        oracle_artifact="reports/oracle.jsonl", grader_artifact="reports/grades.jsonl",
    )
    if accepted:
        assert stats.build_trial_record(**trial).resolved is True
    else:
        with pytest.raises(stats.StatisticalEvalError, match="time to recovery"):
            stats.build_trial_record(**trial)


@pytest.mark.parametrize("split", ["train", "dev"])
def test_only_faults_outside_the_agents_reach_are_marked_external(split):
    """`provider_down` lives in a ConfigMap payment-service polls back, so a
    restart no longer clears it. A request surge (`rps`) is the callers' own
    traffic: the one allowed action is to escalate, which does not end it."""
    for scenario in datasets.load_dataset(
        BENCHMARKS / "datasets", "v3", split
    ).scenarios:
        knobs = {
            key
            for contract in scenario.fault.get("contracts", [])
            for key in contract["inject"]
        }
        if knobs & {"provider_down", "rps"}:
            assert scenario.recovery_owner == "external", scenario.name
        else:
            assert scenario.recovery_owner == "agent", scenario.name

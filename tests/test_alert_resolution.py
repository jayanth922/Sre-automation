#!/usr/bin/env python3
"""Tests for Alertmanager resolved-alert reconciliation (R11)."""

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, _ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_ar = _load("alert_resolution_under_test", "src/sre_agent/alert_resolution.py")
reconcile_resolved_alert = _ar.reconcile_resolved_alert
is_active_incident_status = _ar.is_active_incident_status


@pytest.mark.parametrize(
    "status,mark_resolved,masked,new_status",
    [
        ("open", True, False, "resolved"),
        ("investigating", True, False, "resolved"),
        ("investigated", True, False, "resolved"),
        ("awaiting_approval", True, False, "resolved"),
        ("remediation_in_progress", False, False, "remediation_in_progress"),
        ("verification_unknown", True, False, "resolved"),
        ("remediation_failed", False, True, "remediation_failed"),
        ("resolved", False, False, None),
    ],
)
def test_reconcile_resolved_alert(status, mark_resolved, masked, new_status):
    decision = reconcile_resolved_alert(status)
    assert decision.mark_resolved is mark_resolved
    assert decision.masked_failed_remediation is masked
    assert decision.new_status == new_status
    if status == "resolved":
        assert decision.matched is False
    elif status == "remediation_failed":
        assert decision.matched is True
        assert decision.reason == "alert_cleared_but_remediation_failed"
    else:
        assert decision.matched is True
    assert decision.awaiting_verification is (status == "remediation_in_progress")


def test_a_clear_during_a_verified_write_is_left_to_verification():
    """Rehearsal 4 (2026-12-19): our approved rollback cleared the alert while
    it was being verified, and the clear closed the incident as external. A
    write has been applied by the time the status reads in-progress, so the
    clear is evidence for verification, not a verdict."""
    decision = reconcile_resolved_alert("remediation_in_progress")
    assert decision.matched is True
    assert decision.mark_resolved is False
    assert decision.new_status == "remediation_in_progress"
    assert decision.masked_failed_remediation is False
    assert decision.awaiting_verification is True
    assert decision.reason == "alert_cleared_during_remediation"


def test_a_crash_during_a_verified_write_is_still_recorded_as_a_crash():
    decision = reconcile_resolved_alert(
        "remediation_in_progress", workload_crashed=True
    )
    assert decision.mark_resolved is False
    assert decision.cleared_by_workload_crash is True
    assert decision.awaiting_verification is False


def test_active_status_helper():
    assert is_active_incident_status("awaiting_approval")
    assert is_active_incident_status("remediation_failed")
    assert not is_active_incident_status("resolved")
    assert not is_active_incident_status("not-a-status")


@pytest.mark.parametrize(
    "status", ["open", "investigating", "awaiting_approval", "verification_unknown"]
)
def test_a_clear_caused_by_a_workload_crash_keeps_the_incident_open(status):
    decision = reconcile_resolved_alert(status, workload_crashed=True)
    assert decision.matched is True
    assert decision.mark_resolved is False
    assert decision.new_status == status
    assert decision.cleared_by_workload_crash is True
    assert decision.reason == "alert_cleared_by_workload_crash"


def test_a_failed_remediation_stays_failed_even_when_the_workload_crashed():
    decision = reconcile_resolved_alert("remediation_failed", workload_crashed=True)
    assert decision.new_status == "remediation_failed"
    assert decision.masked_failed_remediation is True
    assert decision.cleared_by_workload_crash is False


def test_a_crash_flag_on_a_closed_incident_is_still_a_no_op():
    decision = reconcile_resolved_alert("resolved", workload_crashed=True)
    assert decision.matched is False
    assert decision.cleared_by_workload_crash is False

#!/usr/bin/env python3
"""A leak that has failed no request yet is rated by how soon it kills the
service, not SEV4.

A memory leak fails nothing until the container reaches its limit and is
OOM-killed. Until then impact reads zero errors, and impact × urgency put
every no-error leak at SEV4 while the scenarios expect SEV1/SEV2: the service
is minutes from going down. The saturation ratio could not tell memory from
CPU (its outer `max` drops the `resource` label), so the platform now reads
memory against its limit, and its trend, from its own query.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from sre_agent import metrics_profile as mp
from sre_agent import severity_telemetry as st
from sre_agent.act_phase import extract_incident_signals
from sre_agent.severity_engine import (
    IncidentSignals,
    Severity,
    classify_severity,
    seconds_to_memory_exhaustion,
)

ROOT = Path(__file__).resolve().parents[1]
PROFILE = {
    "service_label": "service",
    "request_metric": "http_requests_total",
    "status_label": "status",
    "error_regex": "5..",
    "latency_histogram": "http_request_duration_seconds",
    "cpu_query": "avg(rate(container_cpu_usage_seconds_total[5m])) * 100",
    "mem_query": "sum(container_memory_usage_bytes)",
    "saturation_query": "avg(cpu_used) / avg(cpu_limit)",
    "memory_saturation_query": 'max(rss{job="$service"}) / max(mem_limit{container="$service"})',
    "slo_target": "0.99",
}


def _leak(**overrides) -> IncidentSignals:
    """Checkout leaking: traffic healthy, no errors, memory climbing."""
    values = dict(
        affected_services=1,
        user_facing=True,
        revenue_impacting=True,
        error_rate=0.0,
        slo_breached=False,
        slo_burn_rate=0.0,
        error_rate_slope=0.0,
        saturation=0.75,
        memory_saturation=0.75,
        # 0.1% of the limit a second: the limit in ~250 s.
        memory_saturation_slope=0.001,
    )
    values.update(overrides)
    return IncidentSignals(**values)


# ── The engine ───────────────────────────────────────────────────────────────
def test_a_no_error_leak_used_to_measure_sev4():
    """The bug, pinned: without the memory reading the matrix says SEV4."""
    assessment = classify_severity(_leak(memory_saturation=None, memory_saturation_slope=None))
    assert assessment.measured_severity is Severity.SEV4


def test_a_leak_about_to_kill_a_revenue_service_measures_sev2():
    assessment = classify_severity(_leak())
    assert assessment.measured_severity is Severity.SEV2
    assert "memory at 75% of its limit, reaching it in ~250s raises it to SEV2" in assessment.rationale
    # Policy escalation still runs on top of the measured answer.
    assert int(assessment.severity) <= int(Severity.SEV2)


def test_memory_at_its_limit_counts_with_no_trend():
    assessment = classify_severity(_leak(memory_saturation=1.02, memory_saturation_slope=None))
    assert assessment.measured_severity is Severity.SEV2
    assert "(OOM-kill)" in assessment.rationale


def test_an_internal_service_is_raised_to_sev3():
    assessment = classify_severity(_leak(user_facing=False, revenue_impacting=False))
    assert assessment.measured_severity is Severity.SEV3


@pytest.mark.parametrize(
    "memory, slope",
    [
        (0.75, 0.0),  # flat
        (0.75, -0.001),  # falling, e.g. after a restart
        (0.2, 0.0001),  # rising, but the limit is ~2.2 hours away
        (None, 0.01),  # a trend with no reading says nothing
    ],
    ids=["flat", "falling", "far", "no reading"],
)
def test_memory_that_is_not_about_to_run_out_changes_nothing(memory, slope):
    signals = _leak(memory_saturation=memory, memory_saturation_slope=slope)
    assert classify_severity(signals).measured_severity is Severity.SEV4
    assert "memory at" not in classify_severity(signals).rationale


@pytest.mark.parametrize("start_mb", [60, 190], ids=["fresh pod", "largest start seen"])
@pytest.mark.parametrize("planned_after", [339, 520, 854], ids=["fastest", "typical", "slowest"])
def test_the_benchmark_leak_measures_sev2_when_the_plan_is_ready(start_mb, planned_after):
    """320 KB per checkout at 2.25/s under 1536Mi; the alert comes at ~331 s and
    memory is read once the plan exists (recorded runs: 339-854 s later)."""
    limit = 1536 * 1024 * 1024
    per_second = 320 * 1024 * 2.25
    used = start_mb * 1e6 + per_second * (331 + planned_after)
    signals = _leak(
        saturation=used / limit,
        memory_saturation=used / limit,
        memory_saturation_slope=per_second / limit,
    )
    assert classify_severity(signals).measured_severity is Severity.SEV2


@pytest.mark.parametrize(
    "seconds_left, expected", [(1790, Severity.SEV2), (1810, Severity.SEV4)]
)
def test_the_horizon_is_thirty_minutes(seconds_left, expected):
    signals = _leak(memory_saturation=0.5, memory_saturation_slope=0.5 / seconds_left)
    assert classify_severity(signals).measured_severity is expected


def test_the_floor_never_lowers_a_worse_reading():
    """Errors already burning the budget stay SEV1, whatever memory says."""
    burning = _leak(error_rate=0.6, slo_breached=True, slo_burn_rate=60.0, error_rate_slope=0.05)
    assert classify_severity(burning).measured_severity is Severity.SEV1


def test_the_countdown():
    assert seconds_to_memory_exhaustion(_leak()) == pytest.approx(250.0)
    assert seconds_to_memory_exhaustion(_leak(memory_saturation=1.0)) == 0.0
    assert seconds_to_memory_exhaustion(_leak(memory_saturation_slope=0.0)) is None
    assert seconds_to_memory_exhaustion(_leak(memory_saturation=None)) is None


# ── Measurement ──────────────────────────────────────────────────────────────
def _prometheus(monkeypatch, values):
    """A Prometheus that answers each query from the first matching substring."""
    real = httpx.AsyncClient
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        seen.append(query)
        for needle, value in values.items():
            if needle in query:
                result = [] if value is None else [{"value": [0, str(value)]}]
                return httpx.Response(200, json={"status": "success", "data": {"result": result}})
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    monkeypatch.setattr(
        st.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler))
    )
    return seen


def _measure(profile=PROFILE):
    import asyncio

    return asyncio.run(
        st.measure_severity_signals(
            prometheus_url="http://prom:9090",
            metrics_config=json.dumps(profile),
            service="checkout",
            namespace="prod",
        )
    )


def test_memory_and_its_trend_are_measured_for_the_alerting_service(monkeypatch):
    seen = _prometheus(monkeypatch, {"deriv((": 0.0008, 'rss{job="checkout"}': 0.81, "[5m]": 2.0})

    out = _measure()

    assert out["metrics"]["memory_saturation"] == pytest.approx(0.81)
    assert out["metrics"]["memory_saturation_slope"] == pytest.approx(0.0008)
    mem_query = 'max(rss{job="checkout"}) / max(mem_limit{container="checkout"})'
    assert out["sources"]["memory_saturation"] == mem_query
    assert out["sources"]["memory_saturation_slope"] == f"deriv(({mem_query})[5m:30s])"
    assert any(q.startswith("deriv((") for q in seen)


def test_past_the_limit_is_not_clamped(monkeypatch):
    _prometheus(monkeypatch, {"deriv((": None, 'rss{job="checkout"}': 1.04, "[5m]": 2.0})

    metrics = _measure()["metrics"]

    assert metrics["memory_saturation"] == pytest.approx(1.04)
    assert "memory_saturation_slope" not in metrics


def test_no_memory_query_measures_no_memory(monkeypatch):
    seen = _prometheus(monkeypatch, {"[5m]": 2.0})
    profile = {k: v for k, v in PROFILE.items() if k != "memory_saturation_query"}

    metrics = _measure(profile)["metrics"]

    assert "memory_saturation" not in metrics and "memory_saturation_slope" not in metrics
    assert not any("deriv" in q for q in seen)


def test_no_memory_reading_asks_for_no_trend(monkeypatch):
    seen = _prometheus(monkeypatch, {'rss{job="checkout"}': None, "[5m]": 2.0})

    metrics = _measure()["metrics"]

    assert "memory_saturation" not in metrics
    assert not any("deriv" in q for q in seen)


# ── From the platform's reading to the graded severity ───────────────────────
def test_platform_memory_telemetry_reaches_the_measured_severity():
    state = {
        "alert_context": {
            "labels": {"service": "checkout", "severity": "critical"},
            "annotations": {},
        },
        "agent_results": {},
        "metadata": {
            "severity_telemetry": {
                "metrics": {
                    "error_rate": 0.0,
                    "slo_burn_rate": 0.0,
                    "slo_breached": False,
                    "error_rate_slope": 0.0,
                    "saturation": 0.78,
                    "memory_saturation": 0.78,
                    "memory_saturation_slope": 0.0005,
                },
                "service": "checkout",
            }
        },
    }

    signals = extract_incident_signals(state)

    assert signals.memory_saturation == 0.78
    assert signals.memory_saturation_slope == 0.0005
    assert classify_severity(signals).measured_severity is Severity.SEV2


# ── Configuration ────────────────────────────────────────────────────────────
def test_the_memory_query_is_scoped_like_the_saturation_query():
    profile = mp.resolve(json.dumps(PROFILE), "prod")
    assert mp.q_sev_memory_saturation(profile, "checkout") == (
        'max(rss{job="checkout"}) / max(mem_limit{container="checkout"})'
    )
    # A scoped query with nothing to scope it to is not sent.
    assert mp.q_sev_memory_saturation(profile, "") is None


def test_the_examples_agree_and_read_memory_against_its_limit():
    example = mp.SEVERITY_EXAMPLES["memory_saturation_query"]
    meridian = json.loads((ROOT / "examples/meridian/deployment/metrics-config.json").read_text())
    settings = (ROOT / "apps/dashboard/app/(dashboard)/clusters/[id]/settings/page.tsx").read_text()
    for query in (example, meridian["memory_saturation_query"]):
        assert 'resource="memory"' in query and "$service" in query
        assert 'resource="cpu"' not in query
    assert example in settings, "the settings page shows a different example"

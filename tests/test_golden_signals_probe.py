"""The metrics lane starts from a golden-signals reading it did not spend a turn on.

Rehearsal 6 (2026-12-19, incident 0cfa5abd): the first metrics round made
nine `get_metric_range` calls and never called `get_golden_signals`. The
reviewing step found latency and saturation never measured, and the incident
paid for a second metrics round to read them. The runtime now makes that one
overview call before the lane's first model turn, through the lane's own
bound tool, and carries the reading into the lane's report the way it
already carries the runbook probe.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from sre_agent import agent_nodes
from sre_agent.agent_nodes import (
    _GOLDEN_NOTE_HEADER,
    _PROBE_NOTE_HEADER,
    _probe_measurement_note,
    _salvaged_evidence,
)
from sre_agent.narrative import build_specialist_task_brief
from sre_agent.prompt_guard import wrap_untrusted
from sre_agent.runbook_probe import (
    GOLDEN_SIGNALS_PROBE_SOURCE,
    RUNBOOK_PROBE_SOURCE,
    probe_golden_signals,
    probe_payload,
)

SERVICE = "checkout-service"
SUMMARY = (
    "latency_p99_seconds=0.2412; traffic_rps=4.1; errors_rps=1.9; "
    "saturation MEASURED: cpu_cores=0.026 of limit 0.5, "
    "memory_bytes=7.09e+07 of limit 2.684e+08"
)
# The rest of a real answer: every query and label set, thousands of
# characters the brief must not carry.
BULK = "q" * 3000
ANSWER = json.dumps(
    {
        "summary": SUMMARY,
        "latency": {"query": BULK, "value": {"result": []}},
        "query_scope": {
            "time_argument": "now",
            "evaluated_at": "2026-12-19T23:31:02+00:00",
            "evaluated_at_source": "first sample",
        },
    }
)


class _Recorder:
    def __init__(self, result=ANSWER, error=None, delay=0.0):
        self.result, self.error, self.delay = result, error, delay
        self.calls = []

    async def __call__(self, tool_name, args):
        self.calls.append((tool_name, dict(args)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


def _probe(recorder, service=SERVICE, **kwargs):
    return asyncio.run(probe_golden_signals(service, tool_caller=recorder, **kwargs))


# --- the probe itself --------------------------------------------------------


def test_the_probe_reads_the_summary_line_and_the_instant_it_measured():
    recorder = _Recorder()

    block = _probe(recorder)

    assert recorder.calls == [
        ("get_golden_signals", {"service": SERVICE, "time": "now"})
    ]
    payload = probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)
    assert SUMMARY in payload
    assert "evaluated at 2026-12-19T23:31:02+00:00 (first sample)" in payload
    assert 'get_golden_signals(service="checkout-service", time="now")' in payload
    assert "already been called for you" in block
    assert BULK[:100] not in block, "the brief carries the summary, not the payload"


@pytest.mark.parametrize(
    "wrapped",
    [
        [{"type": "text", "text": ANSWER}],
        ([{"type": "text", "text": ANSWER}], {"artifact": True}),
    ],
    ids=["content-blocks", "content-and-artifact"],
)
def test_the_bound_tools_wrapping_is_removed_before_reading(wrapped):
    block = _probe(_Recorder(result=wrapped))

    assert SUMMARY in probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)


def test_an_error_answer_is_reported_as_no_reading_never_as_normal():
    block = _probe(_Recorder(result="Error: Could not connect to Prometheus."))

    payload = probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)
    assert "Could not connect" in payload
    assert "got no readings back" in block
    assert "already been called for you" not in block


def test_a_failing_probe_says_so_and_does_not_raise():
    block = _probe(_Recorder(error=RuntimeError("prometheus is on fire")))

    payload = probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)
    assert "probe failed: RuntimeError: prometheus is on fire" in payload
    assert "got no readings back" in block


def test_a_slow_probe_is_abandoned_rather_than_holding_the_lane():
    block = _probe(_Recorder(delay=1.0), timeout_seconds=0.01)

    assert "timed out" in probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)


def test_an_answer_without_a_summary_is_shown_capped():
    block = _probe(_Recorder(result=json.dumps({"latency": {"query": BULK}})))

    payload = probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)
    assert len(payload) < 800
    assert "got no readings back" in block


@pytest.mark.parametrize("service, caller", [("", _Recorder()), (SERVICE, None)])
def test_no_service_or_no_tool_probes_nothing(service, caller):
    assert _probe(caller, service=service) == ""
    if caller is not None:
        assert caller.calls == []


def test_the_probes_arguments_survive_the_runtime_scope_gate():
    """The probe goes through the same wrapper as any model-issued call, so its
    arguments are checked against the real enforcement function."""
    from sre_agent.namespace_scope import _enforce_investigation_query_scope

    recorder = _Recorder()
    _probe(recorder)
    tool_name, args = recorder.calls[0]

    _enforce_investigation_query_scope(tool_name, args)


def test_either_probes_envelope_is_found_whichever_comes_first():
    runbook = wrap_untrusted(RUNBOOK_PROBE_SOURCE, "ratio peak 0.62", max_len=None)
    golden = _probe(_Recorder())

    for blocks in (f"{runbook}\n\n{golden}", f"{golden}\n\n{runbook}"):
        assert probe_payload(blocks) == "ratio peak 0.62"
        assert SUMMARY in probe_payload(blocks, source=GOLDEN_SIGNALS_PROBE_SOURCE)


# --- the other services, read in the same pass --------------------------------
#
# Paid rerun of 2026-12-27 (incident c7eabbdb): inventory-service's p99 went
# from 0.049s to 2.118s before the memory alert fired. The specialist was told
# to compare every service with the latency query from this reading, the
# reading did not carry one, so it skipped the comparison and the diagnosis
# said nothing else was abnormal. These are that run's own numbers.

LATENCY_QUERY = (
    "histogram_quantile(0.99, rate(http_request_duration_seconds_bucket"
    '{service="checkout-service",namespace="meridian"}[5m]))'
)
REAL_ANSWER = json.dumps(
    {"summary": SUMMARY, "latency": {"query": LATENCY_QUERY, "value": {"result": []}}}
)


def _series(service, *values):
    return {
        "metric": {"service": service},
        "values": [
            [f"2026-12-27T10:{10 + 4 * i:02d}:15Z", str(value)]
            for i, value in enumerate(values)
        ],
    }


ALL_SERVICES = {
    "result": [
        _series("api-gateway", 0.147, 0.148, 0.149, 0.15, 1.767),
        _series("checkout-service", 0.161, 0.1, 0.097, 0.097, 0.097),
        _series("inventory-service", 0.049, 0.05, 0.05, 0.05, 2.118),
        _series("payment-service", 0.01, 0.01, 0.01, 0.01, 0.01),
    ],
    "series_truncated": False,
}


class _Metrics:
    """Both tools: the overview, and a range answer that can be made to fail."""

    def __init__(self, ranges=ALL_SERVICES, golden=REAL_ANSWER, delay=0.0):
        self.ranges, self.golden, self.delay = ranges, golden, delay
        self.calls = []

    async def __call__(self, tool_name, args):
        self.calls.append((tool_name, dict(args)))
        if tool_name == "get_golden_signals":
            return self.golden
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.ranges, Exception):
            raise self.ranges
        return self.ranges if isinstance(self.ranges, str) else json.dumps(self.ranges)


def _others(metrics, **kwargs):
    block = _probe(metrics, **kwargs)
    return block, probe_payload(block, source=GOLDEN_SIGNALS_PROBE_SOURCE)


def test_every_other_services_latency_is_read_and_the_largest_change_comes_first():
    metrics = _Metrics()

    block, payload = _others(metrics)

    assert [name for name, _ in metrics.calls] == [
        "get_golden_signals",
        "get_metric_range",
    ]
    slowed = payload.index(
        "inventory-service: lowest 0.049 at 10:10:15Z, "
        "peak 2.118 at 10:26:15Z, latest 2.118 at 10:26:15Z"
    )
    assert slowed < payload.index("api-gateway: lowest 0.147")
    assert payload.index("api-gateway:") < payload.index("payment-service:")
    assert "checkout-service: lowest" not in payload, "the overview already has it"
    assert SUMMARY in payload
    assert "is already done" in block


def test_the_comparison_uses_the_clusters_own_names_and_the_slowest_requests():
    """p95 stayed at 0.049s while one request in twenty took two seconds."""
    metrics = _Metrics(
        golden=REAL_ANSWER.replace("http_request_duration_seconds", "rpc_seconds")
        .replace("service=", "app=")
    )

    _others(metrics)

    assert metrics.calls[1][1]["query"] == (
        "histogram_quantile(0.99, sum by (le, app) "
        '(rate(rpc_seconds_bucket{app=~".+"}[5m])))'
    )


def test_the_comparison_passes_the_runtime_scope_gate():
    from sre_agent.namespace_scope import _enforce_investigation_query_scope

    metrics = _Metrics()
    _others(metrics)

    _enforce_investigation_query_scope(*metrics.calls[1])


@pytest.mark.parametrize(
    "metrics, reason, kwargs",
    [
        (_Metrics(ranges=RuntimeError("no such tool")), "no such tool", {}),
        (_Metrics(ranges="Error querying metric range: HTTP 500"), "HTTP 500", {}),
        (_Metrics(ranges={"result": []}), "no series", {}),
        (_Metrics(delay=1.0), "timed out", {"timeout_seconds": 0.05}),
    ],
    ids=["raises", "error-text", "empty", "slow"],
)
def test_a_comparison_that_fails_is_unread_never_normal(metrics, reason, kwargs):
    block, payload = _others(metrics, **kwargs)

    assert SUMMARY in payload, "the overview is kept"
    assert "other services: not read" in payload
    assert reason in payload
    assert "report the other services as not read, never as normal" in block
    assert "is already done" not in block


def test_a_service_with_no_requests_is_named_as_unread():
    ranges = {"result": [_series("payment-service", "NaN", "NaN")]}

    _, payload = _others(_Metrics(ranges=ranges))

    assert "payment-service: no requests measured" in payload


def test_services_left_off_the_list_are_counted():
    ranges = {
        "result": [_series(f"svc-{i:02d}", 0.01, 0.01 + i / 10) for i in range(12)],
        "series_truncated": True,
        "series_total": 40,
    }

    _, payload = _others(_Metrics(ranges=ranges))

    assert "svc-11: lowest" in payload
    assert "svc-00:" not in payload
    assert "4 more changed less than these" in payload
    assert "28 services were not returned and are not read" in payload


# --- the reading survives the lane -------------------------------------------


def _both_blocks():
    runbook = "Runbook queries already executed for you.\n" + wrap_untrusted(
        RUNBOOK_PROBE_SOURCE, "ratio peak 0.62", max_len=None
    )
    return f"{runbook}\n\n{_probe(_Recorder())}"


def test_the_lane_note_carries_both_probes_runbook_first():
    note = _probe_measurement_note(_both_blocks())

    assert note.index(_PROBE_NOTE_HEADER) < note.index(_GOLDEN_NOTE_HEADER)
    assert "ratio peak 0.62" in note
    assert SUMMARY in note


def test_a_note_already_carried_is_not_said_again():
    blocks = _both_blocks()
    carried = _probe_measurement_note(blocks)[:120]

    again = _probe_measurement_note(blocks, carried)

    assert _PROBE_NOTE_HEADER not in again
    assert _GOLDEN_NOTE_HEADER in again


def test_a_silent_lane_still_reports_the_golden_signals():
    salvage = _salvaged_evidence([], _probe(_Recorder()))

    assert _GOLDEN_NOTE_HEADER in salvage
    assert "saturation MEASURED" in salvage


# --- the brief ---------------------------------------------------------------


def _alert(runbook=None):
    annotations = {"runbook_context": runbook} if runbook else {}
    return {
        "alert_name": "CheckoutHighErrorRate",
        "labels": {"service": SERVICE},
        "annotations": annotations,
        "starts_at": "2026-12-19T23:20:00Z",
    }


def test_the_brief_shows_the_reading_with_no_runbook_at_all():
    golden = _probe(_Recorder())

    brief = build_specialist_task_brief(
        specialist_role="Performance Metrics Agent",
        objective="Investigate",
        alert_context=_alert(),
        golden_signals_probe=golden,
    )

    assert SUMMARY in brief


# --- the metrics lane, wired as in production --------------------------------


@pytest.fixture
def lane(monkeypatch):
    """A lane holding real bound tools, with the model stubbed out.

    Records the order of events, so a test can say the probe ran before the
    model's first turn, and the briefs the model was handed.
    """
    from langchain_core.tools import StructuredTool

    events = []
    briefs = []

    async def get_golden_signals(service: str, time: str, namespace: str = "") -> str:
        events.append(("golden", {"service": service, "time": time}))
        return ANSWER

    async def get_metric_range(
        query: str, start_time: str, end_time: str, step: str = "15s"
    ) -> str:
        events.append(("range", {"query": query}))
        return "[]"

    def _tools(*names):
        made = {
            "get_golden_signals": StructuredTool.from_function(
                coroutine=get_golden_signals,
                name="get_golden_signals",
                description="Golden signals for a service.",
            ),
            "get_metric_range": StructuredTool.from_function(
                coroutine=get_metric_range,
                name="get_metric_range",
                description="Range query against Prometheus.",
            ),
        }
        return [made[name] for name in names]

    async def fake_astream(payload, config=None):
        events.append(("turn", None))
        briefs.append(str(payload))
        yield {"tools": {"messages": []}}

    async def fake_artifact_metadata(state, **kwargs):
        return {}, None

    async def fake_emit(*args, **kwargs):
        return None

    async def fake_narrate(*args, **kwargs):
        return "a paraphrase"

    monkeypatch.setattr(agent_nodes, "_create_llm", lambda *a, **k: object())
    monkeypatch.setattr(
        agent_nodes,
        "create_agent",
        lambda model, tools, **kwargs: SimpleNamespace(astream=fake_astream),
    )
    monkeypatch.setattr(
        agent_nodes, "_artifact_backed_trace_metadata", fake_artifact_metadata
    )
    monkeypatch.setattr(agent_nodes, "emit_timeline_event", fake_emit)
    monkeypatch.setattr(agent_nodes, "narrate_specialist_finding", fake_narrate)

    def _run(name, *tool_names, alert=None):
        node = agent_nodes.BaseAgentNode(
            name=name, description="reads metrics", tools=_tools(*tool_names)
        )
        result = asyncio.run(
            node(
                {
                    "current_query": "Investigate CheckoutHighErrorRate",
                    "alert_context": alert or _alert(),
                    "metadata": {},
                    "agent_results": {},
                }
            )
        )
        return result

    return SimpleNamespace(run=_run, events=events, briefs=briefs)


def _report(result):
    results = result["agent_results"]
    assert len(results) == 1, results.keys()
    return str(next(iter(results.values())))


def test_the_metrics_lane_reads_golden_signals_before_its_first_turn(lane):
    result = lane.run(
        "Performance Metrics Agent", "get_metric_range", "get_golden_signals"
    )

    kinds = [kind for kind, _ in lane.events]
    assert kinds.index("golden") < kinds.index("turn")
    assert lane.events[kinds.index("golden")][1] == {"service": SERVICE, "time": "now"}
    assert SUMMARY in lane.briefs[0]
    assert "already been called for you" in lane.briefs[0]
    # The lane wrote nothing, and its report still says what was measured.
    assert _GOLDEN_NOTE_HEADER in _report(result)
    assert "saturation MEASURED" in _report(result)


def test_the_lanes_report_keeps_the_other_services(lane, monkeypatch):
    """The reviewing step reads the report, not the brief."""
    monkeypatch.setattr(
        agent_nodes, "metrics_probe_caller", lambda *args, **kwargs: _Metrics()
    )

    result = lane.run(
        "Performance Metrics Agent", "get_metric_range", "get_golden_signals"
    )

    assert "inventory-service: lowest 0.049" in lane.briefs[0]
    assert "inventory-service: lowest 0.049" in _report(result)


def test_another_lane_is_never_probed_even_holding_the_tool(lane):
    lane.run("Application Logs Agent", "get_golden_signals")

    assert "golden" not in [kind for kind, _ in lane.events]
    assert "already been called for you" not in lane.briefs[0]


def test_an_alert_naming_no_service_probes_nothing(lane):
    alert = _alert()
    alert["labels"] = {}

    lane.run(
        "Performance Metrics Agent", "get_metric_range", "get_golden_signals", alert=alert
    )

    assert "golden" not in [kind for kind, _ in lane.events]


def test_a_probe_that_explodes_does_not_stop_the_lane(lane, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("prometheus is on fire")

    monkeypatch.setattr(agent_nodes, "probe_golden_signals", boom)

    result = lane.run(
        "Performance Metrics Agent", "get_metric_range", "get_golden_signals"
    )

    assert "agent_results" in result
    assert lane.briefs, "the lane still ran, minus the golden-signals block"
    assert _GOLDEN_NOTE_HEADER not in _report(result)

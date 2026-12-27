"""A citation counts only when the call it names really ran."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from sre_agent import evidence_grounding as eg
from sre_agent import graph_builder, trace_evidence
from sre_agent.evidence_artifacts import encode_specialist_trace

QUERY = 'sum(rate(http_requests_total{service="checkout-service"}[5m]))'


def _call(name, args, content, *, status="success", call_id="1"):
    return [
        AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}]),
        ToolMessage(content=content, name=name, tool_call_id=call_id, status=status),
    ]


METRICS = _call("get_metric_range", {"query": QUERY, "step": "30s"}, "2.25 rps")
LOGS = _call(
    "query_logs",
    {"logql": '{service="inventory-service", namespace="shop"} |= "Config updated"'},
    "Config updated: slow_query_rate 1.0",
)
BOOK = _call("search_runbooks", {"query": "HighErrorRate"}, "Checkout rollback procedure")


def _verdicts(messages, *references, raw="", alert=""):
    return eg.check_citations(references, eg.readings_from_trace(messages, raw), alert)


@pytest.mark.parametrize(
    "reference",
    [
        f"get_metric_range: {QUERY}, 04:59:55Z→05:05:25Z step 30s — flat 2.25 rps",
        f"get_metric_range({QUERY.replace(chr(34), chr(39))}) over 04:06Z-04:13Z — flat",
        # The namespace the call also matched on is left out by the writer.
        'query_logs: {service="inventory-service"} |= "Config updated", '
        "window 03:44Z-03:58Z → single match",
    ],
)
def test_a_reference_written_for_a_person_still_finds_its_call(reference):
    assert _verdicts(METRICS + LOGS, reference) == [eg.MATCHED]


@pytest.mark.parametrize(
    "reference",
    [
        'get_metric: histogram_quantile(0.95, payment_latency_bucket{job="payment"}) — 3.1s',
        'query_logs({service="payment-service"} |= "Connection refused") → 40 lines',
        "the cluster",
        "",
    ],
)
def test_a_reference_to_nothing_that_ran_is_not_found(reference):
    assert _verdicts(METRICS + LOGS, reference) == [eg.UNMATCHED]


def test_words_spread_over_two_calls_are_not_one_source():
    crossed = 'query_logs({service="checkout-service"} |= "slow_query_rate updated")'
    assert _verdicts(METRICS + LOGS, crossed) == [eg.UNMATCHED]


def test_a_failed_call_supports_nothing():
    failed = _call("get_metric_range", {"query": QUERY}, "timeout", status="error")
    assert _verdicts(failed, f"get_metric_range: {QUERY}") == [eg.UNMATCHED]


def test_the_models_own_prose_supports_nothing():
    assert _verdicts([AIMessage(content=QUERY)], QUERY, raw=f"I measured {QUERY}") == [
        eg.UNMATCHED
    ]


def test_what_the_runtime_measured_itself_counts():
    note = (
        "Runbook query probe -- measured by the runtime before this lane's first "
        f"turn, so these are arithmetic:\n{QUERY}: first 2.2, peak 2.3\n\nmy thoughts"
    )
    assert _verdicts([], f"Runbook query probe: {QUERY} — peak 2.3", raw=note) == [eg.MATCHED]


def test_a_runbook_or_the_alert_is_not_a_live_reading():
    assert _verdicts(BOOK, "Checkout rollback procedure") == [eg.RUNBOOK]
    assert _verdicts([], "alert PaymentProviderDown", alert='"PaymentProviderDown"') != [
        eg.MATCHED
    ]
    rule = 'alert_rule: payment_provider_up{service="payment-service"} == 0'
    assert _verdicts([], rule, alert=f"alert_rule {rule}") == [eg.ALERT]


def _analysis(*references):
    return SimpleNamespace(evidence=[SimpleNamespace(reference=r) for r in references])


def _ground(state, *references):
    return asyncio.run(eg.ground_analysis(state, _analysis(*references)))


def test_stored_and_in_state_transcripts_are_both_read(monkeypatch):
    async def load(*, incident_id, artifact_id):
        assert (incident_id, artifact_id) == ("i", "a")
        # What a stored transcript really looks like when it is read back.
        canonical, *_ = encode_specialist_trace(
            agent_name="metrics_agent", messages=METRICS, raw_response="", tool_failures=[]
        )
        return json.loads(canonical)

    monkeypatch.setattr(eg, "load_evidence_artifact", load)
    state = {
        "incident_id": "i",
        "metadata": {
            "evidence_artifact_refs": {"metrics_agent": [{"artifact_id": "a"}]},
            "logs_agent_trace": LOGS,
        },
    }
    got = _ground(state, QUERY, '{service="inventory-service"} |= "Config updated"', "made_up up")
    assert got == {
        "status": "checked",
        "citations": [eg.MATCHED, eg.MATCHED, eg.UNMATCHED],
        "matched": 2,
        "total": 3,
    }


def test_a_transcript_that_cannot_be_read_accuses_nobody(monkeypatch):
    async def gone(**_):
        raise RuntimeError("database is down")

    monkeypatch.setattr(eg, "load_evidence_artifact", gone)
    state = {
        "metadata": {
            "evidence_artifact_refs": {"metrics_agent": [{"artifact_id": "a"}]},
            "logs_agent_trace": LOGS,
        }
    }
    got = _ground(state, QUERY)
    assert got["status"] == "unchecked"
    assert eg.ungrounded_reason({"evidence_grounding": got}) is None
    assert _ground({"metadata": {}}, QUERY)["status"] == "unchecked"


@pytest.mark.parametrize(
    "grounding, held",
    [
        (None, False),
        ({"status": "unchecked"}, False),
        ({"status": "checked", "matched": 1, "total": 9}, False),
        ({"status": "checked", "matched": 0, "total": 4}, True),
        ({"status": "checked", "matched": 0, "total": 0}, True),
    ],
)
def test_only_a_checked_diagnosis_with_no_source_is_held(grounding, held):
    assert bool(eg.ungrounded_reason({"evidence_grounding": grounding})) is held


def test_every_specialist_run_is_an_agent_span(monkeypatch):
    spans = []
    monkeypatch.setattr(
        trace_evidence, "record_span_from_state", lambda state, **kw: spans.append(kw)
    )

    async def fine(state):
        return {"agent_results": {"logs_agent": "ok"}}

    async def broken(state):
        raise RuntimeError("no route")

    async def run():
        await graph_builder._agent_span("logs_agent", fine)({})
        with pytest.raises(RuntimeError):
            await graph_builder._agent_span("logs_agent", broken)({})

    asyncio.run(run())
    assert [span["status"] for span in spans] == ["success", "error"]
    assert spans[0]["attributes"] == {"gen_ai.agent.name": "logs_agent"}


def test_an_agent_span_says_so_in_the_standard_words():
    recorder = trace_evidence.RunTraceRecorder()
    recorder.record_span(
        root_trace_id="t",
        span_kind="agent",
        name="invoke_agent logs_agent",
        attributes={"gen_ai.agent.name": "logs_agent"},
    )
    (record,) = recorder.records("t")
    assert record["attributes"]["gen_ai.operation.name"] == "invoke_agent"
    assert record["attributes"]["gen_ai.agent.name"] == "logs_agent"


@pytest.mark.parametrize(
    "text, found",
    [
        ("slow_query_rate 1.0", True),
        ("SLOW_QUERY_RATE   1.0", True),
        ("Checkout rollback procedure", False),
        ('namespace="shop"', False),
        ("", False),
    ],
)
def test_a_quote_must_come_from_what_a_live_tool_returned(monkeypatch, text, found):
    """Not from a runbook, and not from the query that asked."""

    async def readings(*_args):
        return eg.readings_from_trace(LOGS + BOOK, "")

    monkeypatch.setattr(eg, "_load_readings", readings)
    assert asyncio.run(eg.quoted_from_evidence({"incident_id": "i"}, text)) is found


def test_a_record_that_cannot_be_read_is_not_a_missing_quote(monkeypatch):
    async def readings(*_args):
        raise RuntimeError("store down")

    monkeypatch.setattr(eg, "_load_readings", readings)
    assert asyncio.run(eg.quoted_from_evidence({"incident_id": "i"}, "anything")) is None

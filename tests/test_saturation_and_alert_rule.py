"""Saturation must be measured before it is ruled out, and the alert's own rule
must reach the agent.

Five rehearsal diagnoses (2026-12-19) were labeled against the rubric. Three
called CPU and memory "normal" when every saturation query had matched nothing:
`get_golden_signals` averaged `container_cpu_usage_seconds_total`, a cAdvisor
series this cluster never scrapes, and handed back a bare `[]`. Three credited
the runbook's 0.45 acting threshold with firing CheckoutHighErrorRate, whose
rule fires above 0.10; the agent never saw the rule.
"""

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_MCP = Path(__file__).resolve().parents[1] / "services" / "edge_mcp_servers" / "mcp_servers"

if "prometheus_api_client" not in sys.modules:
    try:
        importlib.import_module("prometheus_api_client")
    except ModuleNotFoundError:
        _stub = types.ModuleType("prometheus_api_client")
        _stub.PrometheusConnect = MagicMock()
        sys.modules["prometheus_api_client"] = _stub

_spec = importlib.util.spec_from_file_location(
    "prometheus_real_saturation", _MCP / "prometheus_real" / "server.py"
)
prom = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prom)

from sre_agent import act_phase  # noqa: E402
from sre_agent.agent_state import AlertContext  # noqa: E402
from sre_agent.context_builder import (  # noqa: E402
    ContextBuilder,
    render_alert_rule,
    resolve_alert_rule,
)
from sre_agent.narrative import build_specialist_task_brief  # noqa: E402

INCIDENT_UNIX = 1797660299.0


def _sample(value):
    return [{"metric": {}, "value": [INCIDENT_UNIX, str(value)]}]


def _client(answer):
    """A Prometheus client whose answer depends only on the query text."""
    client = MagicMock()
    client.queries = []

    def custom_query(query, params=None):
        client.queries.append(query)
        return answer(query)

    client.custom_query.side_effect = custom_query
    client.custom_query_range.side_effect = lambda query, *a, **k: answer(query)
    return client


# What the cluster's settings say its metrics are called.
SAVED_NAMES = {
    "service_label": "service",
    "request_metric": "http_requests_total",
    "status_label": "status",
    "error_regex": "5..",
    "latency_histogram": "http_request_duration_seconds",
}


def _golden(answer, names=SAVED_NAMES, **kwargs):
    client = _client(answer)
    with (
        patch.object(prom, "get_prom_client", return_value=client),
        patch.object(prom, "get_metrics_config", return_value=names),
    ):
        payload = json.loads(
            asyncio.run(
                prom.get_golden_signals(
                    service="checkout-service", time="2026-12-19T06:04:59Z", **kwargs
                )
            )
        )
    return payload, client.queries


# --------------------------------------------------------------------------
# An empty result says it measured nothing.
# --------------------------------------------------------------------------


def test_an_empty_instant_query_is_marked_no_data():
    with patch.object(prom, "get_prom_client", return_value=_client(lambda q: [])):
        payload = json.loads(
            asyncio.run(prom.get_metric(query='up{job="x"}', time="now"))
        )
    assert payload["no_data"] is True
    assert "not evidence that the signal was normal" in payload["no_data_note"]


def test_a_query_with_a_series_claims_nothing_about_absence():
    with patch.object(prom, "get_prom_client", return_value=_client(lambda q: _sample(1))):
        payload = json.loads(
            asyncio.run(prom.get_metric(query='up{job="x"}', time="now"))
        )
    assert "no_data" not in payload


def test_an_empty_range_query_is_marked_no_data():
    with patch.object(prom, "get_prom_client", return_value=_client(lambda q: [])):
        payload = json.loads(
            asyncio.run(
                prom.get_metric_range(
                    query='up{job="x"}',
                    start_time="2026-12-19T06:00:00Z",
                    end_time="2026-12-19T06:10:00Z",
                )
            )
        )
    assert payload["no_data"] is True


# --------------------------------------------------------------------------
# Saturation is read from a series that exists, or declared unmeasured.
# --------------------------------------------------------------------------


def _meridian(query):
    """Meridian: no cAdvisor, no namespace label on service scrapes; the
    service's own process metrics, scraped at <svc>.<ns>.svc, and KSM limits."""
    if query.startswith("sum(rate(process_cpu_seconds_total") and "instance=~" in query:
        return _sample(0.031)
    if query.startswith("sum(process_resident_memory_bytes") and "instance=~" in query:
        return _sample(61_000_000)
    if 'resource="cpu"' in query:
        return _sample(0.5)
    if 'resource="memory"' in query:
        return _sample(268_435_456)
    return []


def test_saturation_falls_back_to_the_services_own_process_metrics():
    payload, _ = _golden(_meridian, namespace="meridian")
    saturation = payload["saturation"]

    assert saturation["measured"] is True
    cpu = saturation["cpu_cores"]
    assert cpu["query"].startswith("sum(rate(process_cpu_seconds_total{")
    assert cpu["value"]["result"][0]["value"][1] == "0.031"
    assert cpu["tried_without_data"][0].startswith(
        "sum(rate(container_cpu_usage_seconds_total{"
    )
    assert saturation["memory_bytes"]["value"]["result"][0]["value"][1] == "61000000"
    assert saturation["cpu_limit_cores"]["value"]["result"][0]["value"][1] == "0.5"
    assert "compare cpu_cores with cpu_limit_cores" in saturation["note"]


def test_a_cluster_with_no_usage_series_says_saturation_is_unknown():
    payload, _ = _golden(lambda q: [], namespace="meridian")
    saturation = payload["saturation"]

    assert saturation["measured"] is False
    assert saturation["note"].startswith("NOT MEASURED")
    assert "not observed to be normal" in saturation["note"]
    for reading in ("cpu_cores", "memory_bytes", "cpu_limit_cores", "memory_limit_bytes"):
        assert saturation[reading]["no_data"] is True
    assert payload["latency"]["no_data"] is True


def test_golden_signals_are_read_with_the_names_the_cluster_saved():
    names = {
        "service_label": "app", "request_metric": "web_hits_total", "status_label": "code",
        "error_regex": "[45]..", "latency_histogram": "web_seconds",
    }
    payload, queries = _golden(lambda q: _sample(1), names=names)
    assert 'web_seconds_bucket{app="checkout-service"}' in payload["latency"]["query"]
    assert payload["traffic"]["query"] == 'sum(rate(web_hits_total{app="checkout-service"}[5m]))'
    assert 'code=~"[45].."' in payload["errors"]["query"]
    assert not any("http_request" in q for q in queries)


def test_a_signal_whose_names_were_not_saved_is_not_asked_and_says_so():
    payload, queries = _golden(lambda q: [], names={"service_label": "app", "request_metric": "web_hits_total"})
    assert "latency_histogram" in payload["latency"]["not_configured"]
    assert "status_label" in payload["errors"]["not_configured"]
    assert payload["traffic"]["no_data"] is True
    assert not any("None" in q for q in queries)
    bare, _ = _golden(lambda q: [], names={})
    assert all("NOT MEASURED" in bare[k]["not_configured"] for k in ("latency", "traffic", "errors"))


def test_every_saturation_query_stays_inside_the_tenant_namespace():
    _, queries = _golden(lambda q: [], namespace="meridian")
    saturation_queries = [q for q in queries if "cpu" in q or "memory" in q]
    assert len(saturation_queries) == 8
    for query in saturation_queries:
        assert 'namespace="meridian"' in query or "[.]meridian[.]svc" in query, query


def test_container_cpu_is_a_rate_over_real_containers_not_an_average_counter():
    _, queries = _golden(lambda q: [], namespace="meridian")
    container = [q for q in queries if "container_cpu_usage_seconds_total" in q]
    assert container == [
        'sum(rate(container_cpu_usage_seconds_total{pod=~"checkout-service.*",'
        'container!="",container!="POD",namespace="meridian"}[5m]))'
    ]


def test_raw_cores_and_bytes_never_fill_the_severity_engines_fraction():
    """The severity engine reads `saturation` as 0-1 utilization."""
    payload, _ = _golden(_meridian, namespace="meridian")
    assert "saturation" not in act_phase._walk_metrics(payload)


# --------------------------------------------------------------------------
# The alert rule: read from Prometheus, carried to every specialist.
# --------------------------------------------------------------------------

RULES = {
    "status": "success",
    "data": {
        "groups": [
            {
                "name": "meridian.rules",
                "rules": [
                    {
                        "type": "alerting",
                        "name": "CheckoutHighErrorRate",
                        "query": '(\n  sum by(service) (rate(http_errors_total{service="checkout-service"}[5m]))\n  /\n  sum by(service) (rate(http_requests_total{service="checkout-service"}[5m]))\n) > 0.10',
                        "duration": 120,
                        "labels": {"severity": "critical", "service": "checkout-service"},
                        "annotations": {"summary": "High error rate on checkout-service"},
                        "health": "ok",
                        "state": "firing",
                        "alerts": [{"value": "3.728e-01"}],
                    },
                    {"type": "alerting", "name": "CheckoutHighLatency", "query": "x > 1.5"},
                    {"type": "recording", "name": "CheckoutHighErrorRate", "query": "y"},
                ],
            }
        ]
    },
}

ALERT_LABELS = {
    "alertname": "CheckoutHighErrorRate",
    "severity": "critical",
    "service": "checkout-service",
}


def _rule_lookup(payload):
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    get = MagicMock(return_value=response)
    return patch.object(prom, "_prometheus_get", lambda: ("http://prometheus:9090", get))


def test_get_alert_rule_returns_only_the_named_alerting_rule():
    with _rule_lookup(RULES):
        payload = json.loads(asyncio.run(prom.get_alert_rule("CheckoutHighErrorRate")))

    assert payload["found"] == 1
    rule = payload["rules"][0]
    assert rule["expr"].endswith("> 0.10")
    assert rule["for"] == "2m"
    # Bounded: the active alert instances are not part of a definition.
    assert "alerts" not in rule


@pytest.mark.parametrize(
    "seconds,written", [(0, "0s"), (120, "2m"), (3600, "1h"), (90, "90s"), ("bad", "bad")]
)
def test_rule_duration_reads_as_it_was_written(seconds, written):
    assert prom._format_duration(seconds) == written


def _tool_answer():
    with _rule_lookup(RULES):
        return asyncio.run(prom.get_alert_rule("CheckoutHighErrorRate"))


def test_the_rule_renders_as_the_condition_that_fired_the_alert():
    line = render_alert_rule(_tool_answer(), ALERT_LABELS)
    assert line == (
        "fires once it has held for 2m: ( sum by(service) "
        '(rate(http_errors_total{service="checkout-service"}[5m])) / sum by(service) '
        '(rate(http_requests_total{service="checkout-service"}[5m])) ) > 0.10'
    )


def test_the_rule_arrives_through_an_mcp_content_block_envelope():
    blocks = [{"type": "text", "text": _tool_answer()}]
    assert render_alert_rule(blocks, ALERT_LABELS).endswith("> 0.10")


def test_a_rule_whose_labels_the_alert_lacks_did_not_fire_it():
    labels = {**ALERT_LABELS, "service": "payment-service"}
    assert render_alert_rule(_tool_answer(), labels) is None


def test_disagreeing_rules_render_nothing_rather_than_a_guess():
    two = {
        "rules": [
            {"expr": "a > 0.10", "for": "2m", "labels": {}},
            {"expr": "a > 0.30", "for": "2m", "labels": {}},
        ]
    }
    assert render_alert_rule(json.dumps(two), ALERT_LABELS) is None


@pytest.mark.parametrize("raw", ['{"rules":[],"error":"PROMETHEUS_URL not set"}', "", None])
def test_no_rule_renders_nothing(raw):
    assert render_alert_rule(raw, ALERT_LABELS) is None


class FakeTool:
    def __init__(self, name, handler):
        self.name = name
        self._handler = handler
        self.calls = []

    async def ainvoke(self, args):
        self.calls.append(args)
        return self._handler(args)


def test_resolve_alert_rule_asks_for_the_alerts_own_rule():
    answer = _tool_answer()
    tool = FakeTool("get_alert_rule", lambda args: answer)
    line = asyncio.run(
        resolve_alert_rule([tool], alert_name="CheckoutHighErrorRate", labels=ALERT_LABELS)
    )
    assert tool.calls == [{"alert_name": "CheckoutHighErrorRate"}]
    assert line.endswith("> 0.10")


def test_a_failing_rule_lookup_degrades_to_no_rule():
    def boom(args):
        raise RuntimeError("prometheus down")

    tool = FakeTool("get_alert_rule", boom)
    assert (
        asyncio.run(resolve_alert_rule([tool], alert_name="CheckoutHighErrorRate"))
        is None
    )
    assert asyncio.run(resolve_alert_rule([], alert_name="CheckoutHighErrorRate")) is None


def test_the_local_path_enriches_the_alert_with_its_rule():
    answer = _tool_answer()
    builder = ContextBuilder([FakeTool("get_alert_rule", lambda args: answer)])
    context = asyncio.run(
        builder.enrich_alert_context({"labels": ALERT_LABELS, "annotations": {}})
    )
    assert context.annotations["alert_rule"].endswith("> 0.10")


def test_every_specialist_brief_carries_the_alert_rule():
    alert = AlertContext(
        alert_name="CheckoutHighErrorRate",
        severity="critical",
        labels=ALERT_LABELS,
        annotations={
            "description": "checkout-service error rate is 37.28% over the last 5 minutes.",
            "alert_rule": "fires once it has held for 2m: (errors / requests) > 0.10",
        },
    )
    brief = build_specialist_task_brief(
        specialist_role="metrics_agent", objective="investigate", alert_context=alert
    )
    assert "alert rule (what fired it): fires once it has held for 2m" in brief


# --------------------------------------------------------------------------
# Every reading survives a cut: the summary comes first.
# --------------------------------------------------------------------------


def _meridian_with_traffic(query):
    if query.startswith("histogram_quantile("):
        return _sample(0.0985)
    if query.startswith("sum(rate(http_requests_total") and "5.." in query:
        return _sample(1.3627)
    if query.startswith("sum(rate(http_requests_total"):
        return _sample(2.2)
    return _meridian(query)


def test_the_summary_is_the_first_key_and_names_every_reading():
    payload, _ = _golden(_meridian_with_traffic, namespace="meridian")
    text = json.dumps(payload, separators=(",", ":"))

    assert next(iter(payload)) == "summary"
    summary = payload["summary"]
    assert "latency_p99_seconds=0.0985" in summary
    assert "traffic_rps=2.2" in summary
    assert "errors_rps=1.363" in summary
    assert "saturation MEASURED: cpu_cores=0.031 of limit 0.5" in summary
    assert "memory_bytes=6.1e+07 of limit 2.684e+08" in summary
    # Rehearsal 5's cut-short digest kept ~600 characters of this answer.
    assert "saturation MEASURED" in text[:600]


def test_the_summary_says_unmeasured_and_never_prints_a_number_for_no_data():
    payload, _ = _golden(lambda q: [], namespace="meridian")
    summary = payload["summary"]

    assert "saturation NOT MEASURED" in summary
    assert "latency_p99_seconds=no data" in summary
    assert "errors_rps=no data" in summary


def test_a_healthy_service_reads_zero_errors_not_unmeasured():
    """Rehearsal 8: checkout served 2.2 rps with no 5xx, and read "no data"."""

    def answer(query):
        # What Prometheus does: no 5xx series exists, so only the fallback over
        # the counted requests can answer.
        if "5.." in query:
            return _sample(0) if " or 0 * sum(rate(" in query else []
        return _meridian_with_traffic(query)

    payload, queries = _golden(answer, namespace="meridian")

    assert "errors_rps=0;" in payload["summary"]
    assert "no_data" not in payload["errors"]
    errors = next(q for q in queries if "5.." in q)
    fallback = errors.split(" or ", 1)[1]
    # Same service and namespace, and only requests that carry a status: a
    # metric without that label could never show a 5xx, so it stays "no data".
    assert 'namespace="meridian"' in fallback
    assert 'status!=""' in fallback


def test_a_failed_query_reads_as_failed_in_the_summary():
    def answer(query):
        if query.startswith("histogram_quantile("):
            raise RuntimeError("prometheus unreachable")
        return _meridian_with_traffic(query)

    payload, _ = _golden(answer, namespace="meridian")
    assert "latency_p99_seconds=query failed" in payload["summary"]


def test_a_service_that_stopped_being_scraped_says_its_readings_are_old():
    """Incident 0e784c94: `up` read 0 while the 5m rate still answered, and the
    investigation concluded that the service "is being scraped"."""

    def answer(query):
        if query.startswith("min(up{"):
            return _sample(0)
        return _meridian_with_traffic(query)

    payload, _ = _golden(answer, namespace="meridian")

    assert "traffic_rps=2.2" in payload["summary"]
    assert "scrape_up=0 NOT BEING SCRAPED, readings may be old" in payload["summary"]
    assert "NOT BEING SCRAPED" in payload["scrape"]["note"]


def test_a_scraped_service_carries_no_warning():
    def answer(query):
        if query.startswith("min(up{"):
            return _sample(1)
        return _meridian_with_traffic(query)

    payload, _ = _golden(answer, namespace="meridian")

    assert payload["summary"].endswith("scrape_up=1")
    assert "note" not in payload["scrape"]


def test_an_unknown_scrape_state_is_not_called_down():
    payload, queries = _golden(_meridian_with_traffic, namespace="meridian")

    assert payload["summary"].endswith("scrape_up=no data")
    assert "note" not in payload["scrape"]
    scrape = [q for q in queries if q.startswith("min(up{")]
    assert len(scrape) == 3
    for query in scrape:
        assert 'namespace="meridian"' in query or "[.]meridian[.]svc" in query, query


def test_an_empty_result_points_at_the_scrape_check():
    assert 'its `up` series reads 0' in prom.NO_DATA_NOTE


def test_more_than_one_series_is_said_in_the_summary():
    def answer(query):
        if query.startswith("histogram_quantile("):
            return _sample(0.2) + _sample(0.4)
        return _meridian_with_traffic(query)

    payload, _ = _golden(answer, namespace="meridian")
    assert "latency_p99_seconds=0.2 (first of 2 series)" in payload["summary"]


def test_range_samples_carry_utc_times_not_epoch_seconds():
    """Dev run of 2026-12-20: the model converted the epochs by hand and filed
    the 04:12:40Z sample under 04:09:20Z, before the fault that caused it."""
    client = MagicMock()
    client.custom_query_range.return_value = [
        {"metric": {}, "values": [[1797739960, "1.06"], [1797739990.5, "NaN"]]}
    ]
    with patch.object(prom, "get_prom_client", return_value=client):
        payload = json.loads(
            asyncio.run(
                prom.get_metric_range(
                    "up", "2026-12-20T04:12:40Z", "2026-12-20T04:13:10Z", "30s"
                )
            )
        )

    assert payload["result"][0]["values"] == [
        ["2026-12-20T04:12:40Z", "1.06"],
        ["2026-12-20T04:13:10Z", "NaN"],
    ]


def test_the_clusters_own_saturation_query_is_read_when_no_usual_metric_exists():
    names = {**SAVED_NAMES, "saturation_query": 'max(busy{unit="$service"})'}
    payload, queries = _golden(
        lambda q: _sample(0.2) if q.startswith("max(busy") else [], names=names
    )
    assert 'max(busy{unit="checkout-service"})' in queries
    assert payload["saturation"]["measured"] is True
    assert "saturation_ratio=0.2" in payload["summary"]


def test_the_probe_can_read_the_latency_query_this_tool_really_returns():
    """The specialist was told to take the latency query from the overview, and
    the overview it was given had none (2026-12-27, incident c7eabbdb). The
    runtime now builds the comparison from the tool's own answer, so the two
    files have to keep agreeing on how that query is written."""
    from sre_agent.runbook_probe import _all_services_latency_query

    client = _client(lambda query: _sample(0.1))
    with (
        patch.object(prom, "get_prom_client", return_value=client),
        patch.object(prom, "get_metrics_config", return_value=dict(SAVED_NAMES)),
    ):
        answer = asyncio.run(
            prom.get_golden_signals("checkout-service", namespace="shop", time="now")
        )

    query, label = _all_services_latency_query(answer)

    assert label == "service"
    assert query == (
        "histogram_quantile(0.99, sum by (le, service) "
        '(rate(http_request_duration_seconds_bucket{service=~".+"}[5m])))'
    )

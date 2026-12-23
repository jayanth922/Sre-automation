"""The console's question box plans from the cluster's own metrics profile.

It used to plan from templates naming the demo application's metrics
(`http_errors_total`, `process_memory_bytes_simulated`, ...), so on any other
cluster a well-formed question produced a query for metrics that cluster does
not have."""

import json

import pytest

from sre_agent import metrics_profile as mp
from sre_agent.nl_query import match_service, plan_for_profile

PROFILE = mp.resolve(
    """{
      "service_label": "app",
      "request_metric": "nginx_requests_total",
      "status_label": "code",
      "error_regex": "5..",
      "latency_histogram": "nginx_request_seconds",
      "cpu_query": "sum(rate(container_cpu_usage_seconds_total[5m])) * 100",
      "mem_query": "sum(container_memory_working_set_bytes)"
    }""",
    namespace="shop",
)
SERVICES = ["cart", "checkout", "checkout-api"]


def test_an_error_rate_uses_this_cluster_s_names_and_scope():
    plan = plan_for_profile("error rate for checkout over the last hour", PROFILE, SERVICES)

    assert plan.valid, plan.reason
    assert plan.promql == (
        '(sum(rate(nginx_requests_total{namespace="shop",app="checkout",code=~"5.."}[1h])) or vector(0))'
        ' / (sum(rate(nginx_requests_total{namespace="shop",app="checkout"}[1h])) > 0) * 100'
    )
    assert plan.unit == "%"
    assert plan.service == "checkout"
    assert "http_errors_total" not in plan.promql


def test_latency_reads_the_profile_histogram_in_milliseconds():
    plan = plan_for_profile("p99 latency", PROFILE, SERVICES)

    assert plan.valid, plan.reason
    assert plan.promql == (
        'histogram_quantile(0.99, sum by (le) '
        '(rate(nginx_request_seconds_bucket{namespace="shop"}[5m]))) * 1000'
    )
    assert plan.unit == "ms"
    assert plan.service is None


def test_the_longest_service_name_wins():
    assert match_service("traffic for checkout-api", SERVICES) == "checkout-api"
    assert match_service("traffic for checkout", SERVICES) == "checkout"
    # A substring of a longer word is not a mention.
    assert match_service("traffic for carton", SERVICES) is None


def test_cpu_runs_the_profile_query_as_saved():
    plan = plan_for_profile("cpu usage for cart", PROFILE, SERVICES)

    assert plan.valid, plan.reason
    assert plan.promql == PROFILE["cpu_query"]
    # The saved query is cluster-wide; the answer must not claim a service.
    assert plan.service is None


@pytest.mark.parametrize("question", ["are payment failures up", "invoice errors", "show me the warehouse latency"])
def test_a_subject_no_service_has_is_refused_not_answered_for_the_whole_cluster(question):
    plan = plan_for_profile(question, PROFILE, SERVICES)

    assert not plan.valid
    assert plan.promql == ""
    assert "error rate" in plan.reason


def test_an_unbounded_window_is_still_refused():
    plan = plan_for_profile("error rate over the last 3 days", PROFILE, SERVICES)

    assert not plan.valid
    assert "window" in plan.reason


def test_a_quote_in_a_service_name_cannot_break_the_selector():
    plan = plan_for_profile('traffic for a"b', PROFILE, ['a"b'])

    assert plan.valid, plan.reason
    assert 'app="a\\"b"' in plan.promql


SHOP = ["api-gateway", "checkout-service", "payment-service"]


@pytest.mark.parametrize("question", [
    "error rate for each service", "which service is slowest", "compare checkout and payment errors",
])
def test_a_question_about_several_services_gets_one_number_each(question):
    plan = plan_for_profile(question, PROFILE, SHOP)

    assert plan.valid, plan.reason
    assert plan.by_service and "sum by (app" in plan.promql
    assert plan.history == ""


@pytest.mark.parametrize("question, service", [
    ("checkout latency", "checkout-service"),
    ("traffic through the gateway", "api-gateway"),
    ("how many payment-service requests failed today", "payment-service"),
])
def test_a_service_can_be_named_the_way_people_say_it(question, service):
    plan = plan_for_profile(question, PROFILE, SHOP)

    assert plan.valid, plan.reason
    assert plan.service == service


def test_an_unknown_service_is_never_answered_for_the_whole_cluster():
    plan = plan_for_profile("latency of cart-service", PROFILE, SHOP)

    assert not plan.valid
    assert "cart-service" in plan.reason and "checkout-service" in plan.reason


@pytest.mark.parametrize("question, window", [
    ("latency in the past 2 hours", "2h"), ("latency for the last hour", "1h"), ("errors in 30 mins", "30m"),
    ("errors today", "24h"), ("throughput", "5m"), ("p95 latency", "5m"),
])
def test_the_period_is_the_one_asked_for(question, window):
    plan = plan_for_profile(question, PROFILE, SHOP)

    assert plan.valid, plan.reason
    assert plan.window == window
    assert f"[{window}]" in plan.promql


@pytest.mark.parametrize("question", [
    "error rate yesterday", "average latency", "why did checkout fail", "errors in the last 48 hours",
    "errors in the last 5 seconds", "database latency",
])
def test_what_it_cannot_answer_as_asked_is_refused(question):
    plan = plan_for_profile(question, PROFILE, SHOP)

    assert not plan.valid
    assert plan.reason and plan.promql == ""


def test_any_percentile_is_the_one_read():
    assert "histogram_quantile(0.9," in plan_for_profile("p90 latency", PROFILE, SHOP).promql
    assert "histogram_quantile(0.5," in plan_for_profile("median latency", PROFILE, SHOP).promql


def test_memory_of_one_service_says_it_is_the_whole_cluster():
    plan = plan_for_profile("memory use of payment-service", PROFILE, SHOP)

    assert plan.valid and plan.service is None
    assert "whole cluster" in plan.note


def test_a_named_service_is_asked_for_as_written_when_the_list_cannot_be_read():
    """No list means the name cannot be checked, not that it is wrong. And
    "payment-service" is a service, not a question about payments."""
    plan = plan_for_profile("p95 latency for payment-service over the last 10 minutes", PROFILE, [])

    assert plan.valid, plan.reason
    assert plan.service == "payment-service"
    assert plan.window == "10m"
    assert '"payment-service"' in plan.promql


@pytest.mark.parametrize("question", [
    "show errors", "what is the error rate", "how many failed requests in the last hour", "p95 latency",
    "is the traffic high", "give me the total requests per second", "are errors up", "how many 5xx errors",
])
def test_plain_wording_is_not_mistaken_for_a_subject(question):
    plan = plan_for_profile(question, PROFILE, SERVICES)

    assert plan.valid, plan.reason


def test_a_cluster_without_cpu_or_memory_queries_still_answers_the_rest():
    cfg = {k: v for k, v in PROFILE.items() if k not in mp.USAGE_KEYS}
    saved = {k: cfg[k] for k in mp.REQUIRED_KEYS}
    assert mp.resolve(json.dumps(saved), namespace="shop") == cfg

    plan = plan_for_profile("cpu usage", cfg, SERVICES)
    assert not plan.valid
    assert "no CPU query saved" in plan.reason
    assert plan_for_profile("traffic", cfg, SERVICES).valid

"""The console's question box plans from the cluster's own metrics profile.

It used to plan from templates naming the demo application's metrics
(`http_errors_total`, `process_memory_bytes_simulated`, ...), so on any other
cluster a well-formed question produced a query for metrics that cluster does
not have."""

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


def test_a_demo_only_question_is_refused_not_guessed():
    plan = plan_for_profile("are payment failures up", PROFILE, SERVICES)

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

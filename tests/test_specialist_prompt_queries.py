"""The queries the logs and metrics specialists are told to make are allowed.

Two readings were missed in the run of 2026-12-27: a logged setting change that
came before the usual log window, and a slowdown in a service beside the one
that alerted. The prompts now ask for each with one exact call. A call that the
runtime then refuses would cost a turn and find nothing, so the text of the
prompt itself goes through the same check a specialist's call does.
"""

import re
from pathlib import Path

import pytest

from sre_agent.execution_context import ExecutionContext
from sre_agent.namespace_scope import InvestigationQueryScopeError, enforce_tool_arguments

PROMPTS = Path(__file__).resolve().parents[1] / "src" / "sre_agent" / "config" / "prompts"
TIMES = {
    "ALERT_TIME-30min": "2026-01-05T09:30:00Z",
    "ALERT_TIME": "2026-01-05T10:00:00Z",
    "<alert-10m>": "2026-01-05T09:50:00Z",
    "<alert+10m>": "2026-01-05T10:10:00Z",
}
CONTEXT = ExecutionContext(
    organization_id="org-1",
    cluster_id="cluster-1",
    mcp_endpoints={},
    namespace="shop",
    allowlist=("shop",),
    environment="testing",
)


def _call(prompt: str, tool: str, query_key: str, holds: str) -> dict:
    """The one call in the prompt whose query holds ``holds``, filled in."""
    text = (PROMPTS / prompt).read_text(encoding="utf-8")
    calls = re.findall(rf"{tool}\({query_key}='([^']*)',(.*?)\)[`\n]", text, re.S)
    [(query, rest)] = [c for c in calls if holds in c[0]]
    for blank, value in {
        "<service label>": "service",
        "<affected service>": "orders",
        "<latency histogram>": "request_seconds",
    }.items():
        query = query.replace(blank, value)
    assert "<" not in query
    times = dict(re.findall(r'(start_time|end_time)="([^"]+)"', rest))
    return {query_key: query, **{k: TIMES[v] for k, v in times.items()}}


def _allowed(tool: str, args: dict) -> dict:
    return enforce_tool_arguments(tool, args, CONTEXT, investigation_scope=True)


def test_the_setting_change_call_is_allowed_and_covers_half_an_hour():
    args = _call("logs_agent_prompt.txt", "query_logs", "logql", "config")
    assert (args["start_time"], args["end_time"]) == (
        TIMES["ALERT_TIME-30min"],
        TIMES["ALERT_TIME"],
    )
    logql = _allowed("query_logs", args)["logql"]
    assert 'namespace="shop"' in logql and 'service="orders"' in logql


@pytest.mark.parametrize(
    "line, found",
    [
        ("Config updated: {'pool_size': 5}", True),
        ("Settings reloaded", True),
        ("feature_flag checkout_v2 enabled", True),
        ("payment declined for order 17", False),
    ],
)
def test_the_setting_change_filter_picks_out_changes(line, found):
    logql = _call("logs_agent_prompt.txt", "query_logs", "logql", "config")["logql"]
    [pattern] = re.findall(r"\|~ `([^`]+)`", logql)
    assert bool(re.search(pattern, line)) is found


def test_the_comparison_of_services_is_allowed_and_names_none_of_them():
    args = _call("metrics_agent_prompt.txt", "get_metric_range", "query", "histogram_quantile")
    assert 'service=~".+"' in args["query"]
    assert 'namespace="shop"' in _allowed("get_metric_range", args)["query"]


def test_a_comparison_without_the_service_selector_would_be_refused():
    args = _call("metrics_agent_prompt.txt", "get_metric_range", "query", "histogram_quantile")
    args["query"] = args["query"].replace('service=~".+"', 'le!=""')
    with pytest.raises(InvestigationQueryScopeError):
        _allowed("get_metric_range", args)


def test_an_address_is_named_only_from_a_reading():
    logs = " ".join((PROMPTS / "logs_agent_prompt.txt").read_text(encoding="utf-8").split())
    assert "An address is not a name." in logs
    assert "a pod_ip in the readings you were given" in logs
    # The lane reports its own readings; it does not speak for another lane.
    assert "specialist" not in logs.lower()

#!/usr/bin/env python3
"""Unit tests for NL→verified-PromQL (project #3, PromptQL-style)."""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "sre_agent" / "nl_query.py"
_spec = importlib.util.spec_from_file_location("nl_query", _MODULE_PATH)
nl = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = nl
_spec.loader.exec_module(nl)


# ── intent parsing ───────────────────────────────────────────────────────────
def test_error_rate_intent():
    i = nl.parse_intent("what is the checkout error rate over the last hour?")
    assert i.metric_kind == "error_rate"
    assert i.service == "checkout-service"
    assert i.window == "1h"


def test_latency_intent_with_quantile_and_window():
    i = nl.parse_intent("show p99 latency for inventory over the last 15 minutes")
    assert i.metric_kind == "latency"
    assert i.service == "inventory-service"
    assert i.window == "15m"
    assert i.quantile == 0.99


def test_traffic_and_saturation_and_payment_intents():
    assert nl.parse_intent("what's the request rate on api gateway").metric_kind == "traffic"
    assert nl.parse_intent("checkout memory usage").metric_kind == "saturation"
    assert nl.parse_intent("how many payment failures in the last 5 minutes").metric_kind == "payment_failures"


def test_unknown_intent_returns_none():
    assert nl.parse_intent("what's the meaning of life") is None


def test_error_count_intent_distinct_from_error_rate():
    i = nl.parse_intent("how many errors did checkout have in the last hour")
    assert i.metric_kind == "error_count"
    assert i.service == "checkout-service"
    assert i.window == "1h"


def test_db_latency_intent_distinct_from_generic_latency():
    i = nl.parse_intent("how slow are database queries for inventory")
    assert i.metric_kind == "db_latency"
    assert i.service == "inventory-service"


def test_db_latency_intent_matches_short_db_token():
    i = nl.parse_intent("db latency for checkout over the last 15 minutes")
    assert i.metric_kind == "db_latency"
    assert i.window == "15m"


def test_dependency_status_intent():
    i = nl.parse_intent("is the payment provider down right now")
    assert i.metric_kind == "dependency_status"


def test_payment_failures_still_wins_over_dependency_status_when_both_present():
    # "payment" + "failure" must still route to payment_failures, not
    # dependency_status, even though both keyword sets are present.
    i = nl.parse_intent("is payment failing right now")
    assert i.metric_kind == "payment_failures"


# ── PromQL generation ────────────────────────────────────────────────────────
def test_build_error_rate_promql():
    i = nl.QueryIntent("error_rate", "checkout-service", "1h")
    q = nl.build_promql(i)
    assert 'http_errors_total{service="checkout-service"}[1h]' in q
    assert "http_requests_total" in q


def test_error_rate_of_a_service_that_never_failed_is_zero_not_empty():
    # The fresh pod a rollback starts has no error series at all.
    q = nl.build_promql(nl.QueryIntent("error_rate", "checkout-service", "5m"))
    errors, requests = q.split(" / ")
    assert errors.endswith("or vector(0))")
    # No traffic, or no scrape, must stay empty rather than read as healthy.
    assert "vector(0)" not in requests and requests.endswith("> 0)")
    assert nl.validate_promql(q)[0]


def test_build_latency_promql():
    q = nl.build_promql(nl.QueryIntent("latency", "inventory-service", "5m", 0.95))
    assert q.startswith("histogram_quantile(0.95,")
    assert "http_request_duration_seconds_bucket" in q


def test_build_error_count_promql():
    q = nl.build_promql(nl.QueryIntent("error_count", "checkout-service", "1h"))
    assert q == 'sum(increase(http_errors_total{service="checkout-service"}[1h]))'


def test_build_db_latency_promql():
    q = nl.build_promql(nl.QueryIntent("db_latency", "inventory-service", "5m", 0.99))
    assert q.startswith("histogram_quantile(0.99,")
    assert "db_query_duration_seconds_bucket" in q


def test_build_dependency_status_promql():
    q = nl.build_promql(nl.QueryIntent("dependency_status", None))
    assert q == "payment_provider_up"


# ── validation (the verify step) ─────────────────────────────────────────────
def test_valid_generated_queries_pass():
    for kind in (
        "error_rate", "error_count", "latency", "db_latency", "traffic",
        "saturation", "payment_failures", "dependency_status",
    ):
        q = nl.build_promql(nl.QueryIntent(kind, "checkout-service", "5m"))
        ok, reason = nl.validate_promql(q)
        assert ok, f"{kind}: {reason} ({q})"


def test_service_label_key_is_not_flagged():
    ok, reason = nl.validate_promql('sum(rate(http_errors_total{service="checkout-service"}[5m]))')
    assert ok, reason


def test_grouping_label_is_not_mistaken_for_a_metric():
    """`sum by (le)` is how you aggregate a histogram before taking a
    quantile. `le` is a label key, exactly like the ones already stripped out
    of `{...}` — but in a grouping clause it is in parentheses, so it survived
    as a bare identifier and every percentile query in the v2 benchmark was
    rejected as referencing an unknown metric."""
    ok, reason = nl.validate_promql(
        "histogram_quantile(0.90, sum by (le) "
        '(rate(db_query_duration_seconds_bucket{job="inventory-service"}[5m])))'
    )
    assert ok, reason
    assert nl.validate_promql(
        "histogram_quantile(0.95, sum without (instance, job) "
        '(rate(http_request_duration_seconds_bucket{service="payment-service"}[5m])))'
    )[0]


def test_clamp_min_is_allowed_so_a_ratio_can_guard_its_denominator():
    ok, reason = nl.validate_promql(
        'sum(rate(http_errors_total{service="checkout-service"}[5m])) '
        '/ clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)'
    )
    assert ok, reason


def test_every_v2_recovery_probe_query_is_runnable_by_the_agent():
    """A runbook that names the verification query is only prescriptive if the
    agent is actually permitted to run it. These are the exact queries the
    recovery oracle uses to decide whether an incident recovered; if the query
    tool rejects one, the agent has to invent a different check and the
    runbook has stopped removing decisions from the model."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "evals" / "benchmarks" / "datasets" / "v2"
    queries = {
        (s.get("recovery_probe") or {}).get("query", "")
        for split in ("train", "dev", "holdout")
        for s in json.loads((root / f"{split}.json").read_text())["scenarios"]
    }
    queries.discard("")
    assert queries, "no recovery probes found — dataset layout changed"
    rejected = {q: nl.validate_promql(q)[1] for q in queries if not nl.validate_promql(q)[0]}
    assert not rejected, f"agent cannot run its own verification queries: {rejected}"


def test_grouping_clause_does_not_smuggle_in_a_metric():
    """Stripping the grouping clause must not become a hole: the stripped span
    is replaced, not deleted, and identifiers outside it are still checked."""
    ok, reason = nl.validate_promql("sum by (le) (rate(secret_admin_metric[5m]))")
    assert not ok and "non-allow-listed" in reason


def test_reject_non_allowlisted_metric():
    ok, reason = nl.validate_promql("rate(secret_admin_metric[5m])")
    assert not ok and "non-allow-listed" in reason


def test_reject_unbounded_window():
    ok, reason = nl.validate_promql("rate(http_errors_total[48h])")
    assert not ok and "window" in reason


def test_reject_injection_and_unbalanced():
    assert nl.validate_promql("rate(http_errors_total[5m]); DROP TABLE")[0] is False
    assert nl.validate_promql("sum(rate(http_errors_total[5m])")[0] is False


# ── plan + run ───────────────────────────────────────────────────────────────
def test_plan_valid_for_known_question():
    plan = nl.plan_and_generate("checkout error rate last hour")
    assert plan.valid and plan.promql
    assert plan.steps[0] == "parse intent"


def test_plan_invalid_for_unknown_question():
    plan = nl.plan_and_generate("tell me a joke")
    assert not plan.valid


def test_plan_valid_for_dependency_status_question():
    plan = nl.plan_and_generate("is the payment provider down")
    assert plan.valid and plan.promql == "payment_provider_up"


def test_plan_valid_for_db_latency_question():
    plan = nl.plan_and_generate("database query latency for checkout")
    assert plan.valid
    assert "db_query_duration_seconds_bucket" in plan.promql


def test_run_executes_valid_query_via_tool_caller():
    calls = {}

    async def fake(tool, args):
        calls["tool"] = tool
        calls["query"] = args["query"]
        return [{"value": [0, "0.03"]}]

    res = asyncio.run(nl.run_nl_query("checkout error rate last hour", tool_caller=fake))
    assert res.executed is True
    assert calls["tool"] == "get_metric"
    assert res.data == [{"value": [0, "0.03"]}]


def test_run_does_not_execute_invalid_query():
    async def fake(tool, args):
        raise AssertionError("should not be called")

    res = asyncio.run(nl.run_nl_query("tell me a joke", tool_caller=fake))
    assert res.executed is False and res.error


def test_run_without_caller_is_not_executed():
    res = asyncio.run(nl.run_nl_query("checkout error rate", tool_caller=None))
    assert res.executed is False


# ── chat routing ─────────────────────────────────────────────────────────────
def test_classify_chat_message_modes():
    assert nl.classify_chat_message("hi")["mode"] == "greeting"
    assert nl.classify_chat_message("what is the checkout error rate")["mode"] == "query"
    assert nl.classify_chat_message("focus on the logs")["mode"] == "steer"
    assert nl.classify_chat_message("please roll it back")["mode"] == "steer"


def test_a_steer_no_longer_hands_back_a_removed_address():
    """The steer branch used to return a POST descriptor nothing dispatched.

    `POST /incidents/{id}/message` is gone. `slack_bot.format_reply` keys off
    `mode` alone, so dropping the descriptor changes nothing an operator sees
    -- it only stops the dispatcher publishing a 404 address.
    """
    out = asyncio.run(nl.handle_chat_message("focus on the logs", incident_id="inc-1"))
    assert out["mode"] == "steer"
    assert "post" not in out
    assert not hasattr(nl, "build_incident_message_payload")


def test_handle_chat_message_greeting():
    out = asyncio.run(nl.handle_chat_message("hi"))
    assert out["mode"] == "greeting"


# ── ad hoc chat (no tracked incident): genuine LLM conversation ─────────────
class _CapturingChatLLM:
    """Records the messages it was invoked with, for asserting history shape."""

    def __init__(self, content: str):
        self._content = content
        self.seen_messages = None

    async def ainvoke(self, messages):
        self.seen_messages = messages

        class _Resp:
            def __init__(self, content):
                self.content = content

        return _Resp(self._content)


def test_generate_chat_reply_llm_returns_none_without_llm():
    assert asyncio.run(nl.generate_chat_reply_llm("hello there")) is None


def test_generate_chat_reply_llm_returns_none_on_failure():
    class _BrokenLLM:
        async def ainvoke(self, messages):
            raise RuntimeError("provider down")

    assert asyncio.run(nl.generate_chat_reply_llm("anything", llm=_BrokenLLM())) is None


def test_generate_chat_reply_llm_returns_reply_and_replays_history():
    llm = _CapturingChatLLM("Sure — here's what I know.")
    history = ["user: what does sentinel do", "assistant: I watch your services."]
    reply = asyncio.run(nl.generate_chat_reply_llm("tell me more", history=history, llm=llm))
    assert reply == "Sure — here's what I know."
    # system + 2 replayed history turns + the new user message
    assert len(llm.seen_messages) == 4
    assert llm.seen_messages[-1].content == "tell me more"


def test_handle_chat_message_no_incident_falls_back_gracefully_without_llm():
    # No incident_id and no LLM configured/injectable: must not crash and must
    # not claim to be steering a nonexistent investigation.
    out = asyncio.run(nl.handle_chat_message("tell me a joke"))
    assert out["mode"] == "chat"
    assert out["llm_used"] is False
    assert "Mention me inside an incident" in out["reply"]


def test_handle_chat_message_no_incident_uses_injected_llm():
    llm = _CapturingChatLLM("Sure, ask away!")
    out = asyncio.run(nl.handle_chat_message("tell me a joke", llm=llm))
    assert out == {"mode": "chat", "reply": "Sure, ask away!", "llm_used": True}


def test_handle_chat_message_with_incident_id_still_steers_not_chats():
    # Regression guard: an incident_id present must keep using the 'steer'
    # path even though the underlying text would otherwise hit the same
    # default classify_chat_message fallback as the no-incident chat case.
    out = asyncio.run(
        nl.handle_chat_message("tell me a joke", incident_id="inc-1", llm=_CapturingChatLLM("x"))
    )
    assert out["mode"] == "steer"
    assert "post" not in out


# ── production-grade augmentation: live catalog, real parser, LLM fallback ──
class _FakeLLM:
    """Minimal stand-in for a langchain chat model's .ainvoke()."""

    def __init__(self, content: str):
        self._content = content

    async def ainvoke(self, messages):
        class _Resp:
            def __init__(self, content):
                self.content = content

        return _Resp(self._content)


def test_fetch_metric_catalog_returns_frozenset_from_tool():
    async def fake(tool, args):
        assert tool == "list_metric_names"
        return {"metric_names": ["http_requests_total", "custom_business_metric"]}

    catalog = asyncio.run(nl.fetch_metric_catalog(fake))
    assert catalog == frozenset({"http_requests_total", "custom_business_metric"})


def test_fetch_metric_catalog_returns_none_on_failure():
    async def fake(tool, args):
        raise RuntimeError("mcp unreachable")

    assert asyncio.run(nl.fetch_metric_catalog(fake)) is None


def test_fetch_metric_catalog_unwraps_mcp_content_block_list():
    # Real MCP tool_callers (langchain_mcp_adapters) return
    # `[{"type": "text", "text": "<json>"}]`, not a bare dict/string — the
    # same shape that silently broke service_topology.py's live catalog
    # fetch until it unwrapped this. Regression guard for nl_query.py.
    import json as _json

    async def fake(tool, args):
        assert tool == "list_metric_names"
        return [{"type": "text", "text": _json.dumps({"metric_names": ["custom_business_metric"]})}]

    catalog = asyncio.run(nl.fetch_metric_catalog(fake))
    assert catalog == frozenset({"custom_business_metric"})


def test_validate_promql_with_live_catalog_allows_new_metric():
    catalog = frozenset({"custom_business_metric"})
    ok, reason = nl.validate_promql("sum(custom_business_metric)", allowed_metrics=catalog)
    assert ok, reason


def test_validate_promql_with_live_catalog_rejects_stale_static_metric():
    # A metric from the static allow-list that the live catalog doesn't have
    # (e.g. removed/renamed) must now be rejected — catalog grounding makes
    # validation stricter, not looser.
    catalog = frozenset({"custom_business_metric"})
    ok, reason = nl.validate_promql("rate(http_errors_total[5m])", allowed_metrics=catalog)
    assert not ok and "non-allow-listed" in reason


def test_validate_promql_syntax_live_ok():
    async def fake(tool, args):
        assert tool == "validate_promql_syntax"
        return {"valid": True}

    ok, reason = asyncio.run(nl.validate_promql_syntax_live("sum(up)", fake))
    assert ok, reason


def test_validate_promql_syntax_live_rejects_parser_error():
    async def fake(tool, args):
        return {"valid": False, "error": "unexpected token"}

    ok, reason = asyncio.run(nl.validate_promql_syntax_live("sum(up", fake))
    assert not ok and "unexpected token" in reason


def test_validate_promql_syntax_live_fails_open_on_tool_error():
    async def fake(tool, args):
        raise RuntimeError("tool unavailable")

    ok, reason = asyncio.run(nl.validate_promql_syntax_live("sum(up)", fake))
    assert ok  # fails open: an unreachable checker must not block otherwise-valid queries


def test_validate_promql_syntax_live_unwraps_mcp_content_block_list():
    import json as _json

    async def fake(tool, args):
        assert tool == "validate_promql_syntax"
        return [{"type": "text", "text": _json.dumps({"valid": False, "error": "unexpected token"})}]

    ok, reason = asyncio.run(nl.validate_promql_syntax_live("sum(up", fake))
    assert not ok and "unexpected token" in reason


def test_generate_promql_llm_returns_single_line_query():
    llm = _FakeLLM("```promql\nsum(rate(http_errors_total[5m]))\n```")
    q = asyncio.run(nl.generate_promql_llm("weird one-off question", llm))
    assert q == "sum(rate(http_errors_total[5m]))"


def test_generate_promql_llm_returns_none_on_failure():
    class _BrokenLLM:
        async def ainvoke(self, messages):
            raise RuntimeError("provider down")

    assert asyncio.run(nl.generate_promql_llm("anything", _BrokenLLM())) is None


def test_plan_and_generate_verified_matches_deterministic_plan_by_default():
    # With every optional arg at default, must match plan_and_generate exactly.
    verified = asyncio.run(nl.plan_and_generate_verified("checkout error rate last hour"))
    deterministic = nl.plan_and_generate("checkout error rate last hour")
    assert verified.promql == deterministic.promql
    assert verified.valid == deterministic.valid
    assert verified.generated_by == "template"


def test_plan_and_generate_verified_falls_back_to_llm_for_unmapped_question():
    llm = _FakeLLM("sum(rate(http_errors_total[5m]))")
    plan = asyncio.run(nl.plan_and_generate_verified("tell me a joke", llm=llm))
    assert plan.valid and plan.generated_by == "llm"
    assert plan.promql == "sum(rate(http_errors_total[5m]))"


def test_plan_and_generate_verified_llm_output_still_gets_validated():
    llm = _FakeLLM("rate(secret_admin_metric[5m])")
    plan = asyncio.run(nl.plan_and_generate_verified("tell me a joke", llm=llm))
    assert not plan.valid and "non-allow-listed" in plan.reason


def test_plan_and_generate_verified_without_llm_stays_invalid_for_unmapped_question():
    plan = asyncio.run(nl.plan_and_generate_verified("tell me a joke"))
    assert not plan.valid


# ── run_nl_query: default-path regression + new opt-in behavior ─────────────
def test_run_nl_query_default_path_unchanged_calls_only_get_metric():
    """Regression guard: passing none of the new kwargs must reproduce the
    exact prior behavior — one get_metric call, nothing else."""
    calls = []

    async def fake(tool, args):
        calls.append(tool)
        return [{"value": [0, "0.03"]}]

    res = asyncio.run(nl.run_nl_query("checkout error rate last hour", tool_caller=fake))
    assert res.executed is True
    assert calls == ["get_metric"]


def test_run_nl_query_invalid_question_still_makes_zero_calls_by_default():
    async def fake(tool, args):
        raise AssertionError("should not be called")

    res = asyncio.run(nl.run_nl_query("tell me a joke", tool_caller=fake))
    assert res.executed is False and res.error


def test_run_nl_query_with_live_catalog_fetches_then_executes():
    calls = []

    async def fake(tool, args):
        calls.append(tool)
        if tool == "list_metric_names":
            return {"metric_names": sorted(nl._ALLOWED_METRICS)}
        return [{"value": [0, "0.03"]}]

    res = asyncio.run(
        nl.run_nl_query("checkout error rate last hour", tool_caller=fake, use_live_catalog=True)
    )
    assert res.executed is True
    assert calls == ["list_metric_names", "get_metric"]


def test_run_nl_query_with_llm_fallback_executes_generated_query():
    calls = []
    llm = _FakeLLM("sum(rate(http_errors_total[5m]))")

    async def fake(tool, args):
        calls.append(tool)
        return [{"value": [0, "0.01"]}]

    res = asyncio.run(nl.run_nl_query("tell me a joke", tool_caller=fake, llm=llm))
    assert res.executed is True
    assert res.plan.generated_by == "llm"
    assert calls == ["get_metric"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_or_vector_zero_is_allowed_but_a_bare_or_is_not():
    """An absent counter returns the empty vector, so the oracle can never
    establish a baseline; `or vector(0)` is the only PromQL that fixes it.
    Only that clause is permitted — a general `or` would let a query union in
    a metric the catalog never vouched for."""
    ok, reason = nl.validate_promql(
        '(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) '
        '/ clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])) '
        "or vector(0), 1)"
    )
    assert ok, reason

    ok, reason = nl.validate_promql(
        'sum(rate(http_errors_total{service="checkout-service"}[5m])) '
        "or sum(rate(secret_admin_metric[5m]))"
    )
    assert not ok
    assert "or" in reason and "secret_admin_metric" in reason


# ── model choice: the router, never the ANTHROPIC_MODEL default ─────────────
# Both paths used to call create_llm_with_fallback() bare, which takes the
# model from ANTHROPIC_MODEL. A deployment that still set it to a retired
# model (claude-3-5-sonnet-latest) failed every Slack chat reply and every
# LLM-written PromQL fallback, silently, behind the canned replies.
def _packaged_nl_query(monkeypatch):
    from sre_agent import llm_utils, model_router
    from sre_agent import nl_query as packaged

    def _unrouted(*args, **kwargs):
        raise AssertionError("nl_query built an LLM outside the model router")

    monkeypatch.setattr(llm_utils, "create_llm_with_fallback", _unrouted)
    monkeypatch.setattr(llm_utils, "create_llm_with_error_handling", _unrouted)
    return packaged, model_router


def test_ad_hoc_chat_takes_its_model_from_the_router(monkeypatch):
    packaged, model_router = _packaged_nl_query(monkeypatch)
    picked = []

    def fake_route_llm(task_type, **kwargs):
        picked.append((task_type, kwargs))
        return _CapturingChatLLM("routed reply")

    monkeypatch.setattr(model_router, "route_llm", fake_route_llm)

    out = asyncio.run(packaged.handle_chat_message("tell me a joke"))

    assert out == {"mode": "chat", "reply": "routed reply", "llm_used": True}
    assert picked == [(model_router.TaskType.NARRATION, {"use_fallback": True})]


def test_metric_question_fallback_takes_its_model_from_the_router(monkeypatch):
    import types

    packaged, model_router = _packaged_nl_query(monkeypatch)
    routed = _FakeLLM("unused")
    picked = []

    def fake_route_llm(task_type, **kwargs):
        picked.append((task_type, kwargs))
        return routed

    async def fake_caller_builder(uri=None):
        return "caller"

    seen = {}

    async def fake_run_nl_query(question, **kwargs):
        seen.update(kwargs)
        return "result"

    executor = types.ModuleType("sre_agent.executor")
    executor.build_metrics_tool_caller = fake_caller_builder
    monkeypatch.setitem(sys.modules, "sre_agent.executor", executor)
    monkeypatch.setattr(model_router, "route_llm", fake_route_llm)
    monkeypatch.setattr(packaged, "run_nl_query", fake_run_nl_query)

    assert asyncio.run(packaged.answer_metric_question("checkout error rate")) == "result"
    assert picked == [(model_router.TaskType.SPECIALIST, {"use_fallback": True})]
    assert seen["llm"] is routed

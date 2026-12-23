#!/usr/bin/env python3
"""
Unit tests for the Model Router (project #6 integration).

These tests exercise the *decision* logic only (``select_model``), which is pure
Python with no LLM dependencies, so they run without the full runtime stack.
"""

import os
from datetime import date

import pytest

# Imported as a package module, not loaded from its file path: the router now
# validates per-tier provider overrides against `provider_config`, which is a
# sibling import. `src/sre_agent/__init__.py` is a docstring and neither module
# pulls in langchain, so this stays as cheap as the old path-loading trick.
from sre_agent import model_catalog, model_router
from sre_agent.provider_config import ProviderConfigError

TaskType = model_router.TaskType
ModelTier = model_router.ModelTier
select_model = model_router.select_model
RequestContext = model_router.RequestContext
ModelRouterBlocked = model_router.ModelRouterBlocked


@pytest.fixture(autouse=True)
def _clean_router_env(monkeypatch):
    """Start each test from a known env: router on, anthropic base, no overrides."""
    for key in list(os.environ):
        if key.startswith("MODEL_ROUTER_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MODEL_ROUTER_ENABLED", "true")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")


def test_high_stakes_tasks_route_to_strong():
    """Reflection and planning are the calls that justify the strong tier."""
    assert select_model(TaskType.REFLECTION).tier is ModelTier.STRONG
    assert select_model(TaskType.PLANNING).tier is ModelTier.STRONG


def test_cheap_tasks_route_to_fast():
    """Routing / narration / greeting are cheap, high-frequency calls."""
    for task in (TaskType.ROUTING, TaskType.NARRATION, TaskType.GREETING):
        assert select_model(task).tier is ModelTier.FAST


def test_specialist_and_aggregation_are_balanced():
    assert select_model(TaskType.SPECIALIST).tier is ModelTier.BALANCED
    assert select_model(TaskType.AGGREGATION).tier is ModelTier.BALANCED


def test_complexity_escalates_one_tier():
    """A 'complex' task bumps up exactly one tier, clamped at STRONG."""
    assert select_model(TaskType.SPECIALIST, complexity="simple").tier is ModelTier.BALANCED
    assert select_model(TaskType.SPECIALIST, complexity="complex").tier is ModelTier.STRONG
    # Already STRONG stays STRONG (clamp).
    assert select_model(TaskType.PLANNING, complexity="complex").tier is ModelTier.STRONG


def test_disabled_router_falls_back_to_balanced_base_provider(monkeypatch):
    """Disabled router reproduces the pre-router single-model behavior."""
    monkeypatch.setenv("MODEL_ROUTER_ENABLED", "false")
    monkeypatch.setenv("LLM_PROVIDER", "other")
    decision = select_model(TaskType.REFLECTION)
    assert decision.tier is ModelTier.BALANCED
    assert decision.provider == "other"
    assert decision.model_id is None


def test_default_provider_from_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "other")
    assert select_model(TaskType.SPECIALIST).provider == "other"


def test_explicit_provider_overrides_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    assert select_model(TaskType.SPECIALIST, provider="other").provider == "other"


def test_per_tier_provider_override_rejects_unsupported_provider(monkeypatch):
    """The tier override obeys the same allow-list as `LLM_PROVIDER`.

    It used to be the one hole in the fail-closed provider contract: startup
    refused `LLM_PROVIDER=groq` with a migration message, while
    `MODEL_ROUTER_STRONG_PROVIDER=groq` sailed past that check and only came
    apart later inside a graph node, on the first call routed to that tier.
    """
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("MODEL_ROUTER_STRONG_PROVIDER", "groq")
    with pytest.raises(ProviderConfigError):
        select_model(TaskType.PLANNING)  # planning → strong


def test_per_tier_provider_override_accepts_the_supported_provider(monkeypatch):
    """A redundant-but-valid override still routes, and other tiers are untouched."""
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("MODEL_ROUTER_STRONG_PROVIDER", "anthropic")
    assert select_model(TaskType.PLANNING).provider == "anthropic"
    assert select_model(TaskType.ROUTING).provider == "anthropic"


def test_per_tier_model_override(monkeypatch):
    monkeypatch.setenv("MODEL_ROUTER_STRONG_MODEL", "some-strong-model")
    assert select_model(TaskType.REFLECTION).model_id == "some-strong-model"


def test_provider_specific_model_override_wins(monkeypatch):
    """A (tier, provider)-specific override beats the generic tier override."""
    monkeypatch.setenv("LLM_PROVIDER", "other")
    monkeypatch.setenv("MODEL_ROUTER_STRONG_MODEL", "generic-strong")
    monkeypatch.setenv("MODEL_ROUTER_STRONG_MODEL_OTHER", "other-strong")
    assert select_model(TaskType.PLANNING).model_id == "other-strong"


def test_string_task_type_is_accepted():
    """Callers may pass the raw string value instead of the enum."""
    assert select_model("reflection").tier is ModelTier.STRONG


def test_temperature_is_low_for_high_stakes_and_warmer_for_narration(monkeypatch):
    # Pinned to models that still accept a temperature (generation < 4.7).
    monkeypatch.setenv("MODEL_ROUTER_STRONG_MODEL", "claude-opus-4-6")
    monkeypatch.setenv("MODEL_ROUTER_FAST_MODEL", "claude-haiku-4-5-20251001")
    assert select_model(TaskType.PLANNING).temperature <= 0.1
    assert select_model(TaskType.NARRATION).temperature > 0.1


def test_no_temperature_is_sent_to_a_model_that_accepts_only_its_default():
    """Claude 4.7+ rejects a non-default temperature; 2026-10-21 rejects any."""
    assert select_model(TaskType.PLANNING).model_id == "claude-opus-5"
    assert select_model(TaskType.PLANNING).temperature is None
    assert select_model(TaskType.SPECIALIST).temperature is None
    # The FAST line's pinned Haiku 4.5 predates the rule and keeps its value.
    assert select_model(TaskType.NARRATION).temperature == 0.3
    disabled = select_model(TaskType.SPECIALIST, router_enabled=False)
    assert disabled.model_id is None and disabled.temperature is None


# ── Budget + policy axes (transcript's precise #6 definition) ────────────────

def test_off_policy_request_is_blocked():
    d = select_model(TaskType.PLANNING, request=RequestContext(off_policy=True))
    assert d.blocked is True and "off-policy" in d.block_reason.lower()


def test_exhausted_budget_is_blocked():
    d = select_model(TaskType.PLANNING, request=RequestContext(remaining_budget=0))
    assert d.blocked is True and "budget" in d.block_reason.lower()


def test_low_budget_downgrades_tier():
    # PLANNING is normally STRONG; a low budget knocks it down a tier.
    normal = select_model(TaskType.PLANNING)
    low = select_model(TaskType.PLANNING, request=RequestContext(remaining_budget=0.5))
    assert normal.tier is ModelTier.STRONG
    assert low.tier is ModelTier.BALANCED
    assert low.blocked is False


def test_healthy_budget_does_not_downgrade():
    d = select_model(TaskType.PLANNING, request=RequestContext(remaining_budget=100.0))
    assert d.tier is ModelTier.STRONG


def test_no_request_context_is_unchanged():
    assert select_model(TaskType.PLANNING).tier is ModelTier.STRONG


def test_route_llm_raises_when_blocked():
    with pytest.raises(ModelRouterBlocked):
        model_router.route_llm(TaskType.PLANNING, request=RequestContext(off_policy=True))


# --- Anchored routing over model lines ----------------------------------------


def _tiers(anchor):
    return {
        tier: model_router._anthropic_tier_model(tier, anchor)
        for tier in (ModelTier.FAST, ModelTier.BALANCED, ModelTier.STRONG)
    }


def test_a_sonnet_anchor_moves_one_line_each_way():
    """FAST used to be the next *version* down: the retired claude-sonnet-4-5."""
    assert _tiers("claude-sonnet-5") == {
        ModelTier.FAST: "claude-haiku-4-5-20251001",
        ModelTier.BALANCED: "claude-sonnet-5",
        ModelTier.STRONG: "claude-opus-5",
    }


def test_the_lines_ends_clamp_to_the_anchor():
    assert _tiers("claude-haiku-5-5")[ModelTier.FAST] == "claude-haiku-5-5"
    assert _tiers("claude-haiku-5-5")[ModelTier.STRONG] == "claude-sonnet-5"
    assert _tiers("claude-opus-4-8")[ModelTier.STRONG] == "claude-opus-4-8"
    # Escalation stops at Opus: Fable runs only as the cluster's own choice.
    assert _tiers("claude-fable-5-2") == {
        ModelTier.FAST: "claude-opus-5",
        ModelTier.BALANCED: "claude-fable-5-2",
        ModelTier.STRONG: "claude-fable-5-2",
    }


def test_an_anchor_off_every_line_keeps_balanced_and_takes_pinned_tiers():
    assert _tiers("claude-mythos-5") == {
        ModelTier.FAST: "claude-haiku-4-5-20251001",
        ModelTier.BALANCED: "claude-mythos-5",
        ModelTier.STRONG: "claude-opus-5",
    }


def test_a_retired_anchor_is_replaced_and_the_reason_says_so():
    decision = select_model(TaskType.SPECIALIST, anchor_model="claude-sonnet-4-5")
    assert decision.model_id == "claude-sonnet-5-5"
    assert "retired claude-sonnet-4-5" in decision.reason
    assert decision.temperature is None


def test_a_retired_override_is_replaced(monkeypatch):
    monkeypatch.setenv("MODEL_ROUTER_FAST_MODEL", "claude-3-5-haiku-20241022")
    decision = select_model(TaskType.ROUTING)
    assert decision.model_id == "claude-haiku-4-5-20251001"
    assert decision.temperature == 0.3


def test_a_retired_provider_default_is_replaced(monkeypatch):
    from sre_agent.constants import SREConstants

    monkeypatch.setattr(SREConstants.model, "anthropic_model", "claude-sonnet-4-5-20250929")
    decision = select_model(TaskType.SPECIALIST, router_enabled=False)
    assert decision.model_id == "claude-sonnet-5-5"


def test_a_disabled_router_runs_every_call_on_the_cluster_model():
    for task_type in TaskType:
        decision = select_model(task_type, router_enabled=False, anchor_model="claude-opus-5")
        assert decision.model_id == "claude-opus-5", task_type


@pytest.mark.parametrize(
    "anchor", [None] + [spec.api_id for spec in model_catalog._SPECS]
)
def test_no_routing_decision_lands_on_a_retired_model(anchor):
    """Every task, complexity and router state, from every catalogued anchor."""
    today = date.today()
    for enabled in (True, False):
        for task_type in TaskType:
            for complexity in ("simple", "complex"):
                decision = select_model(
                    task_type,
                    complexity=complexity,
                    router_enabled=enabled,
                    anchor_model=anchor,
                )
                model = decision.model_id or model_router._provider_default_model("anthropic")
                assert model_catalog.status(model, today) != model_catalog.RETIRED, (
                    anchor, enabled, task_type, complexity, model
                )
                if not model_catalog.accepts_sampling_params(model):
                    assert decision.temperature is None, (anchor, task_type, model)


def test_route_llm_anchors_on_the_bound_cluster_model(monkeypatch):
    """Specialists pass no anchor; the bound one must still reach the router."""
    seen = {}

    def capture(task_type, **kwargs):
        seen.update(kwargs)
        return model_router.RoutingDecision(
            task_type=task_type, tier=ModelTier.FAST, provider="anthropic",
            temperature=None, blocked=True, block_reason="captured",
        )

    monkeypatch.setattr(model_router, "select_model", capture)
    token = model_router.bind_anchor_model("claude-opus-5")
    try:
        with pytest.raises(ModelRouterBlocked):
            model_router.route_llm(TaskType.SPECIALIST)
        assert seen["anchor_model"] == "claude-opus-5"
        with pytest.raises(ModelRouterBlocked):
            model_router.route_llm(TaskType.SPECIALIST, anchor_model="claude-haiku-5-5")
        assert seen["anchor_model"] == "claude-haiku-5-5"
    finally:
        model_router.reset_anchor_model(token)


# --- Prompt caching helpers ---------------------------------------------------


def test_cache_control_marker_default_enabled(monkeypatch):
    """5m, not 1h, and the difference is money: a 1h write costs 2x the base
    input rate against 1.25x for 5m, and nothing here lives an hour."""
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_TTL", raising=False)
    marker = model_router.cache_control_marker()
    assert marker == {"type": "ephemeral", "ttl": "5m"}


def test_cache_control_marker_disabled(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE_ENABLED", "false")
    assert model_router.cache_control_marker() is None


def test_cache_control_marker_custom_ttl(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE_TTL", "5m")
    assert model_router.cache_control_marker() == {"type": "ephemeral", "ttl": "5m"}


def test_cache_control_marker_invalid_ttl_falls_back(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE_TTL", "bogus")
    assert model_router.cache_control_marker() == {"type": "ephemeral", "ttl": "5m"}


def test_cached_system_message_tags_content(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    msg = model_router.cached_system_message("static system prompt")
    assert isinstance(msg.content, list)
    assert msg.content[0]["cache_control"] == model_router.cache_control_marker()
    assert msg.content[0]["text"] == "static system prompt"


def test_cached_system_message_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE_ENABLED", "false")
    msg = model_router.cached_system_message("static system prompt")
    assert msg.content == "static system prompt"


def test_cached_system_message_skips_a_prefix_no_call_resends(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    msg = model_router.cached_system_message("static system prompt", resent=False)
    assert msg.content == "static system prompt"


def test_cached_system_message_noop_on_empty_content(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    msg = model_router.cached_system_message("")
    assert msg.content == ""


def test_cached_tools_tags_last_tool(monkeypatch):
    from langchain_core.tools import tool

    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)

    @tool
    def tool_a(x: str) -> str:
        """A tool."""
        return x

    @tool
    def tool_b(x: str) -> str:
        """B tool."""
        return x

    tagged = model_router.cached_tools([tool_a, tool_b])
    assert (tagged[0].extras or {}).get("cache_control") is None
    assert tagged[1].extras.get("cache_control") == model_router.cache_control_marker()
    # Original list/tools are untouched (new list, copied last tool).
    assert (tool_b.extras or {}).get("cache_control") is None


def test_cached_tools_noop_when_disabled(monkeypatch):
    from langchain_core.tools import tool

    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE_ENABLED", "false")

    @tool
    def tool_a(x: str) -> str:
        """A tool."""
        return x

    tagged = model_router.cached_tools([tool_a])
    assert tagged == [tool_a]
    assert (tagged[0].extras or {}).get("cache_control") is None


def test_cached_tools_noop_on_empty_list(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    assert model_router.cached_tools([]) == []


# --- Conversation-prefix caching ---------------------------------------------


def _react_transcript():
    """A ReAct loop mid-flight: the newest message is always a tool result."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    return [
        model_router.cached_system_message("static system prompt"),
        HumanMessage(content="investigate the checkout 5xx spike"),
        AIMessage(
            content="",
            tool_calls=[{"name": "get_logs", "args": {}, "id": "call-1"}],
        ),
        ToolMessage(content="...50k of logs...", tool_call_id="call-1"),
    ]


def test_conversation_prefix_is_tagged_at_the_newest_tool_result(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    tagged = model_router.cache_conversation_prefix(_react_transcript())

    last = tagged[-1].content
    assert last == [
        {
            "type": "text",
            "text": "...50k of logs...",
            "cache_control": model_router.cache_control_marker(),
        }
    ]


def test_tagging_walks_past_a_tool_calling_message_with_no_prose(monkeypatch):
    """Anthropic rejects an empty text block, so an AIMessage whose content is
    ``""`` cannot hold the marker — it has to land further back."""
    from langchain_core.messages import AIMessage, HumanMessage

    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    messages = [
        HumanMessage(content="investigate"),
        AIMessage(
            content="", tool_calls=[{"name": "get_logs", "args": {}, "id": "c1"}]
        ),
    ]
    tagged = model_router.cache_conversation_prefix(messages)

    assert tagged[1].content == ""
    assert tagged[0].content[0]["cache_control"] == model_router.cache_control_marker()


def test_tagging_does_not_mutate_the_caller_transcript(monkeypatch):
    """The tagger rewrites only the model request; graph state must stay clean, or
    the next turn's prefix would carry a stale marker and never hit cache."""
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    messages = _react_transcript()
    original = messages[-1].content

    tagged = model_router.cache_conversation_prefix(messages)

    assert messages[-1].content == original
    assert tagged is not messages


def test_only_one_conversation_breakpoint_is_added(monkeypatch):
    """Anthropic allows four breakpoints and the system prompt and tool catalog
    already hold two."""
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    tagged = model_router.cache_conversation_prefix(_react_transcript())

    marked = [
        message
        for message in tagged
        if isinstance(message.content, list)
        and any(block.get("cache_control") for block in message.content)
    ]
    # The static system message plus exactly one conversation breakpoint.
    assert len(marked) == 2


def test_tagging_stops_at_an_existing_marker(monkeypatch):
    """A transcript of nothing but the already-tagged system message has no
    room for a second marker behind the first."""
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    messages = [model_router.cached_system_message("static system prompt")]

    assert model_router.cache_conversation_prefix(messages) is messages


def test_tagging_preserves_tool_message_status(monkeypatch):
    """``tool_failures`` detection keys off ``ToolMessage.status``; a copy that
    dropped it would silently stop reporting downed MCP servers."""
    from langchain_core.messages import ToolMessage

    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    messages = [ToolMessage(content="boom", tool_call_id="c1", status="error")]

    tagged = model_router.cache_conversation_prefix(messages)

    assert tagged[0].status == "error"
    assert tagged[0].tool_call_id == "c1"


def test_conversation_prefix_noop_when_caching_disabled(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE_ENABLED", "false")
    messages = _react_transcript()

    assert model_router.cache_conversation_prefix(messages) is messages


def test_conversation_prefix_noop_on_empty_transcript(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PROMPT_CACHE_ENABLED", raising=False)
    assert model_router.cache_conversation_prefix([]) == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_no_model_is_built_without_the_clusters_own_key(monkeypatch):
    """A key in the server's environment belongs to no cluster."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-in-the-environment")
    for backend in ("direct", "litellm"):
        monkeypatch.setenv("MODEL_ROUTER_BACKEND", backend)
        with pytest.raises(Exception, match="No model API key is saved for this cluster"):
            model_router.route_llm(model_router.TaskType.ROUTING)

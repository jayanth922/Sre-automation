"""The dated price overlay for served models the pinned LiteLLM table predates.

A row exists only while it fills a gap. Its rates follow Anthropic's published
cache multipliers. LiteLLM's own cost function, handed the same row, bills
every call exactly as accounting derives it.
"""

from __future__ import annotations

import re

import pytest

from sre_agent import model_accounting as accounting
from sre_agent import model_catalog as mc
from sre_agent import model_prices, spend_guard

litellm = pytest.importorskip("litellm")

ROWS = sorted(model_prices.OVERLAY)
_TIER_SUFFIX = re.compile(r"_above_\d+k?_tokens$")


@pytest.mark.parametrize("model", ROWS)
def test_a_row_is_for_a_served_model(model):
    spec = mc.lookup(model)
    assert spec is not None and spec.api_id == model, f"{model} is not catalogued"
    assert spec.status(mc.CATALOG_AS_OF) != mc.RETIRED, f"{model} is retired"


@pytest.mark.parametrize("model", ROWS)
def test_a_row_exists_only_while_the_pinned_table_lacks_the_model(model):
    """Fails once a litellm upgrade prices the model: delete the overlay row,
    after checking LiteLLM's rates against it."""
    for name in (model, f"anthropic/{model}"):
        entry = litellm.model_cost.get(name)
        assert not (isinstance(entry, dict) and entry.get("input_cost_per_token")), (
            f"LiteLLM now prices {name}; delete its row from model_prices.OVERLAY"
        )
    assert accounting._price_table_entry(model)[accounting.PRICE_TABLE_KEY] == (
        model_prices.TABLE
    )


@pytest.mark.parametrize("model", ROWS)
def test_a_row_uses_litellms_keys(model):
    row = model_prices.OVERLAY[model]
    for key in row:
        assert _TIER_SUFFIX.sub("", key) in accounting._RATE_KEYS, key
    tags = {match.group(0) for key in row if (match := _TIER_SUFFIX.search(key))}
    tiers = accounting.price_tiers(row)
    assert len(tiers) == 1 + len(tags)
    # A tier spells out every rate rather than inheriting one by accident.
    assert len(row) == len(accounting._RATE_KEYS) * len(tiers)


@pytest.mark.parametrize("model", ROWS)
def test_a_rows_cache_rates_follow_anthropics_multipliers(model):
    """5m writes are 1.25x base input and 1h writes 2x everywhere. Reads are
    0.1x, except 0.05x (Opus and Sonnet 5.5) and 0.025x (Fable 5.1, 5.2)."""
    for _, rates in accounting.price_tiers(model_prices.OVERLAY[model]):
        base = rates["input_cost_per_token"]
        assert rates["cache_creation_input_token_cost"] == pytest.approx(1.25 * base)
        assert rates["cache_creation_input_token_cost_above_1hr"] == pytest.approx(2 * base)
        read = rates["cache_read_input_token_cost"] / base
        assert any(read == pytest.approx(m) for m in (0.1, 0.05, 0.025)), read
        assert rates["output_cost_per_token"] == pytest.approx(5 * base)


# (fresh, cache read, 5m writes, 1h writes, output). The prompt is the sum of
# the first four; the last two cases straddle Haiku 5.5's 100K threshold.
USAGES = [
    (1_200, 0, 0, 0, 300),
    (1_000, 2_000, 300, 400, 50),
    (90_000, 9_000, 500, 500, 50),
    (90_000, 9_000, 500, 501, 50),
]


def _litellm_usage(fresh, read, five_minute, one_hour, output):
    from litellm.types.utils import (
        CacheCreationTokenDetails,
        PromptTokensDetailsWrapper,
        Usage,
    )

    prompt = fresh + read + five_minute + one_hour
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=output,
        total_tokens=prompt + output,
        prompt_tokens_details=PromptTokensDetailsWrapper(
            cached_tokens=read,
            cache_creation_tokens=five_minute + one_hour,
            cache_creation_token_details=CacheCreationTokenDetails(
                ephemeral_5m_input_tokens=five_minute,
                ephemeral_1h_input_tokens=one_hour,
            ),
        ),
        cache_read_input_tokens=read,
        cache_creation_input_tokens=five_minute + one_hour,
    )


@pytest.mark.parametrize("usage", USAGES, ids=lambda u: f"prompt{sum(u[:4])}")
@pytest.mark.parametrize("model", ROWS)
def test_accounting_bills_a_row_as_litellm_would(model, usage, monkeypatch):
    """Differential check: the same row through LiteLLM's own cost function,
    so the day LiteLLM ships it, nothing about the bill changes."""
    from litellm.litellm_core_utils.llm_cost_calc.utils import generic_cost_per_token

    fresh, read, five_minute, one_hour, output = usage
    prompt = fresh + read + five_minute + one_hour
    ours, rates, basis = accounting._derived_cost(
        model, prompt, output, read, {"5m": five_minute, "1h": one_hour}
    )
    monkeypatch.setitem(
        litellm.model_cost,
        model,
        {**model_prices.OVERLAY[model], "litellm_provider": "anthropic", "mode": "chat"},
    )
    prompt_cost, completion_cost = generic_cost_per_token(
        model=model,
        usage=_litellm_usage(*usage),
        custom_llm_provider="anthropic",
    )
    assert ours == pytest.approx(prompt_cost + completion_cost, rel=1e-12)
    assert basis["price_table"] == model_prices.TABLE
    tiered = model == "claude-haiku-5-5" and prompt > 100_000
    assert basis["tier_above_tokens"] == (100_000 if tiered else None)
    if tiered:
        # Every token in the call moves to the higher tier, cache reads too.
        assert rates["input_cost_per_token"] == pytest.approx(0.50e-6)
        assert rates["cache_read_input_token_cost"] == pytest.approx(0.05e-6)


def test_a_reservation_near_a_long_context_threshold_assumes_the_tier_above():
    """The estimate is a local count, so it can fall short of the billed
    length. Within half of Haiku 5.5's 100K threshold, the call is reserved
    at the dearer tier: a 5x step there is not a rounding error."""
    model = "claude-haiku-5-5"
    far, far_pricing = spend_guard.worst_case_micros(model, 30_000, 1_000)
    near, near_pricing = spend_guard.worst_case_micros(model, 40_000, 1_000)
    assert far_pricing["input_tokens"] * spend_guard.TIER_REACH <= 100_000
    assert near_pricing["input_tokens"] * spend_guard.TIER_REACH > 100_000
    assert (far_pricing["tier_above_tokens"], near_pricing["tier_above_tokens"]) == (
        None,
        100_000,
    )
    # The dearest way an input token is billed in each: a 1h cache write.
    assert far_pricing["input_rate"] == pytest.approx(0.20e-6)
    assert near_pricing["input_rate"] == pytest.approx(1.00e-6)
    assert near_pricing["output_rate"] == pytest.approx(2.50e-6)
    assert far_pricing["priced_by"] == near_pricing["priced_by"] == "price_table"


@pytest.mark.parametrize("prompt", [5_000, 60_000, 99_999, 100_001, 400_000])
def test_a_reservation_covers_the_bill_on_both_sides_of_a_threshold(prompt):
    """With an exact token estimate, no split of the prompt across fresh
    input, cache reads and writes costs more than the reservation."""
    model = "claude-haiku-5-5"
    counted = int(prompt / mc.input_token_ratio(model))
    micros, pricing = spend_guard.worst_case_micros(model, counted, 2_000)
    billed = pricing["input_tokens"]
    for writes in ({"5m": 0, "1h": billed}, {"5m": billed, "1h": 0}, {}):
        cost, _, _ = accounting._derived_cost(model, billed, 2_000, 0, writes)
        assert cost * 1e6 <= micros, (prompt, writes)

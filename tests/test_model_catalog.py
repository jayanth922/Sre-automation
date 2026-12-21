"""The model catalog: lifecycle, routing lines, sampling and tokenizer rules.

Most tests pin ``today`` to ``CATALOG_AS_OF`` so they say what the snapshot
says. The canaries use the real date on purpose: their job is to go red while
there is still time to act.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from sre_agent import model_catalog as mc
from test_provider_surface import shipped_anthropic_models

AS_OF = mc.CATALOG_AS_OF
SERVED = [spec for spec in mc._SPECS if spec.status(AS_OF) != mc.RETIRED]


# ── Lifecycle ────────────────────────────────────────────────────────────────


def test_every_replacement_resolves_to_a_served_model_on_the_same_line():
    for spec in mc._SPECS:
        if spec.replacement is None:
            continue
        target = mc.lookup(mc.resolve(spec.replacement, AS_OF).model_id)
        assert target is not None, f"{spec.api_id}'s replacement is not catalogued"
        assert target.status(AS_OF) != mc.RETIRED, spec.api_id
        assert target.line == spec.line, spec.api_id


def test_only_a_dated_model_has_a_replacement():
    for spec in mc._SPECS:
        assert (spec.retires_on is None) == (spec.replacement is None), spec.api_id


def test_routed_models_are_active_and_on_their_own_line():
    for line, model in mc.ROUTED_MODELS.items():
        spec = mc.lookup(model)
        assert spec is not None and spec.line == line, model
        assert spec.status(AS_OF) == mc.ACTIVE, model
    assert mc.ESCALATION_CEILING in mc.ROUTED_MODELS


def test_catalog_snapshot_is_fresh():
    """The canary below only knows the dates the snapshot recorded."""
    age = (date.today() - AS_OF).days
    assert age <= mc.CATALOG_MAX_AGE_DAYS, (
        f"model_catalog is {age} days old. Re-read the deprecations and models "
        "pages it cites, update _SPECS and CATALOG_AS_OF."
    )


def test_lifecycle_canary_nothing_shipped_is_near_retirement():
    """Red ``LIFECYCLE_WARNING_DAYS`` before a model we ship stops being served.

    To fix: move the setting to the model's replacement, or move the line in
    ROUTED_MODELS after an eval.
    """
    horizon = date.today() + timedelta(days=mc.LIFECYCLE_WARNING_DAYS)
    shipped = [(f"ROUTED_MODELS[{line!r}]", m) for line, m in mc.ROUTED_MODELS.items()]
    shipped += [(path.name, model) for path, model in shipped_anthropic_models()]
    for where, model in shipped:
        spec = mc.lookup(model)
        assert spec is not None, f"{where}: {model} is not catalogued"
        assert spec.retires_on is None or spec.retires_on > horizon, (
            f"{where}: {model} retires {spec.retires_on}; move to {spec.replacement}"
        )


@pytest.mark.parametrize("spec", SERVED, ids=lambda spec: spec.api_id)
def test_every_served_model_is_priced(spec):
    """The spend guard prices from LiteLLM's pinned table or the dated
    overlay (``model_prices``); a gap means guessed rates."""
    pytest.importorskip("litellm")
    from sre_agent.model_accounting import _price_table_entry

    assert _price_table_entry(spec.api_id) is not None
    assert _price_table_entry(f"anthropic/{spec.api_id}") is not None


# ── Resolution ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "given, expected",
    [
        ("claude-sonnet-4-5", "claude-sonnet-5-5"),
        ("claude-sonnet-4-5-20250929", "claude-sonnet-5-5"),
        ("claude-sonnet-4-5-latest", "claude-sonnet-5-5"),
        ("anthropic/claude-sonnet-4-5", "anthropic/claude-sonnet-5-5"),
        ("claude-3-5-sonnet-20240620", "claude-sonnet-5-5"),
        ("claude-3-haiku-20240307", "claude-haiku-4-5-20251001"),
        ("claude-opus-4-1-20250805", "claude-opus-4-8"),
    ],
)
def test_a_retired_id_resolves_to_its_replacement(given, expected):
    assert mc.resolve(given, AS_OF) == mc.Resolution(expected, replaced=given)


@pytest.mark.parametrize(
    "model",
    ["claude-sonnet-5", "claude-opus-4-5-20251101", "claude-sonnet-6", "gpt-4o"],
)
def test_a_served_or_unknown_id_passes_through(model):
    assert mc.resolve(model, AS_OF) == mc.Resolution(model)


def test_retirement_takes_effect_on_its_date():
    spec = mc.lookup("claude-opus-4-5-20251101")
    assert mc.status(spec.api_id, AS_OF) == mc.DEPRECATED
    the_day_before = spec.retires_on - timedelta(days=1)
    assert mc.resolve(spec.api_id, the_day_before).replaced is None
    assert mc.resolve(spec.api_id, spec.retires_on).model_id == "claude-opus-5-5"


@pytest.mark.parametrize(
    "model, line",
    [
        ("claude-haiku-4-5-20251001", "haiku"),
        ("anthropic/claude-opus-5", "opus"),
        ("claude-fable-5-2", "fable"),
        ("claude-sonnet-6", "sonnet"),  # newer than the snapshot: read from the id
        ("claude-mythos-5", None),  # limited access, no routed line
        ("gpt-4o", None),
    ],
)
def test_line_of(model, line):
    assert mc.line_of(model) == line


# ── Request shape ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model, accepts, ratio",
    [
        ("claude-haiku-4-5-20251001", True, 1.0),
        ("claude-sonnet-4-6", True, 1.0),
        ("claude-opus-4-6", True, 1.0),
        ("claude-opus-4-7", False, mc.CURRENT_TOKENIZER_RATIO),
        ("claude-sonnet-5", False, mc.CURRENT_TOKENIZER_RATIO),
        ("anthropic/claude-haiku-5-5", False, mc.CURRENT_TOKENIZER_RATIO),
        # Newer than the snapshot: the newest rules, which can only refuse a
        # parameter that would have worked or over-reserve, never the reverse.
        ("claude-sonnet-6", False, mc.CURRENT_TOKENIZER_RATIO),
        # Not Claude: not this catalog's call.
        ("gpt-4o", True, 1.0),
    ],
)
def test_sampling_and_tokenizer_rules_follow_the_generation(model, accepts, ratio):
    assert mc.accepts_sampling_params(model) is accepts
    assert mc.input_token_ratio(model) == ratio


def test_an_unnamed_model_is_reserved_at_the_current_tokenizer():
    assert mc.input_token_ratio(None) == mc.CURRENT_TOKENIZER_RATIO


def test_the_dearest_tokenizer_covers_every_model_a_tier_can_reach():
    """Context budgets are drawn before the router picks, so they assume this."""
    dearest = mc.dearest_input_token_ratio()
    assert all(spec.input_token_ratio <= dearest for spec in mc._SPECS)
    assert dearest == mc.CURRENT_TOKENIZER_RATIO


# ── Both transports apply it ─────────────────────────────────────────────────


def _fake_client_module(monkeypatch, module_name, class_name):
    import sys
    import types

    built = {}
    fake = types.ModuleType(module_name)
    setattr(fake, class_name, lambda **kwargs: built.update(kwargs) or kwargs)
    monkeypatch.setitem(sys.modules, module_name, fake)
    return built


def test_the_litellm_transport_sends_neither_a_retired_id_nor_a_rejected_temperature(
    monkeypatch,
):
    """An explicit MODEL_ROUTER_<TIER>_LITELLM_MODEL never passes the router."""
    pytest.importorskip("litellm")
    from sre_agent.litellm_backend import build_litellm_llm

    built = _fake_client_module(monkeypatch, "langchain_litellm", "ChatLiteLLM")
    build_litellm_llm("anthropic/claude-sonnet-4-5", temperature=0.1, max_tokens=64)
    assert built["model"] == "anthropic/claude-sonnet-5-5"
    assert "temperature" not in built

    built.clear()
    build_litellm_llm("anthropic/claude-haiku-4-5-20251001", temperature=0.3)
    assert built["temperature"] == 0.3


def test_the_anthropic_transport_sends_neither_a_retired_id_nor_a_rejected_temperature(
    monkeypatch,
):
    """It used to drop temperature always, so the two transports disagreed."""
    from sre_agent.llm_utils import _create_anthropic_llm

    built = _fake_client_module(monkeypatch, "langchain_anthropic", "ChatAnthropic")
    _create_anthropic_llm(
        {"model_id": "claude-sonnet-4-5", "api_key": "k", "temperature": 0.1}
    )
    assert built["model"] == "claude-sonnet-5-5"
    assert "temperature" not in built

    built.clear()
    _create_anthropic_llm(
        {"model_id": "claude-haiku-4-5-20251001", "api_key": "k", "temperature": 0.3}
    )
    assert built["temperature"] == 0.3

"""Which Claude models this project may call, and on what terms.

A pinned, dated snapshot of two Anthropic pages, read on ``CATALOG_AS_OF``:

- https://platform.claude.com/docs/en/about-claude/model-deprecations
- https://platform.claude.com/docs/en/about-claude/models/overview

A snapshot rather than a live lookup because routing and CI must be
deterministic and offline. It answers three questions the router and the
spend guard cannot answer from a model id alone:

- **Is the model still served?** A retired model answers every request with a
  404. ``claude-sonnet-4-5`` retired on 2026-11-30 while it was still a rung of
  the router's ladder. ``resolve`` swaps a retired id for Anthropic's
  recommended replacement before any client is built, and
  ``tests/test_model_catalog.py`` fails CI while a shipped default is retired or
  within ``LIFECYCLE_WARNING_DAYS`` of an announced retirement.
- **Which sampling parameters does it accept?** Claude 4.7 and later accept only
  the default ``temperature``, ``top_p`` and ``top_k``; under API version
  2026-10-21 any value at all is a 400. Nothing the model would refuse is sent.
- **How many tokens will its input cost?** Claude 4.7 introduced a tokenizer
  that fits about 555k words in 1M tokens, against 750k before, so the same
  text costs about 1.35x the tokens. Local counts use ``cl100k_base``, which
  tracks the older tokenizer, so the spend guard scales its worst case by
  ``input_token_ratio``.

Prices are deliberately absent. ``model_accounting`` reads them from LiteLLM's
pinned price table, or from ``model_prices``' dated overlay for a served model
that table predates. The tests check that every served model is priced, so the
spend guard never falls back to its guessed rates for a model we may call.

To refresh: re-read both pages, update ``CATALOG_AS_OF`` and ``_SPECS``, and run
``tests/test_model_catalog.py``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

CATALOG_AS_OF = date(2026, 12, 18)

# Anthropic announces a retirement at least 60 days ahead. A snapshot no older
# than this, checked against a canary that fires ``LIFECYCLE_WARNING_DAYS``
# ahead, sees every announcement with a month left to act on it. The
# catalog's tests fail once the snapshot is older.
CATALOG_MAX_AGE_DAYS = 30

# Model lines, cheapest and least capable first. Read from the id because the
# catalog is offline; the Models API's ``line`` field is the live equivalent.
LINES: Tuple[str, ...] = ("haiku", "sonnet", "opus", "fable")

# The model each line routes to when the router picks the line itself: a tier
# with no anchor, or one line away from the anchor. Pinned on purpose. Moving a
# line to a newer model changes what the agent concludes and does, so it moves
# with an eval, not because a newer model exists; the lifecycle canary forces a
# move only when a model is about to stop being served.
ROUTED_MODELS: Dict[str, str] = {
    "haiku": "claude-haiku-4-5-20251001",
    "sonnet": "claude-sonnet-5",
    "opus": "claude-opus-5",
}

# Escalation stops at this line. Fable costs twice Opus per token, so it runs
# only when a cluster chooses it as its own model.
ESCALATION_CEILING = "opus"

LIFECYCLE_WARNING_DAYS = 30

# The first generation with the current tokenizer and defaults-only sampling.
_CURRENT_GENERATION = (4, 7)
# 750k / 555k words per 1M tokens, from the models overview.
CURRENT_TOKENIZER_RATIO = 1.35

ACTIVE = "active"
DEPRECATED = "deprecated"
RETIRED = "retired"


@dataclass(frozen=True)
class ModelSpec:
    """One model as Anthropic's lifecycle table states it."""

    api_id: str
    line: str
    generation: Tuple[int, int]
    # Retirement on Anthropic-operated platforms, once announced. A model with
    # a date that has not yet passed is deprecated: served, but on notice.
    retires_on: Optional[date] = None
    replacement: Optional[str] = None

    def status(self, today: date) -> str:
        if self.retires_on is None:
            return ACTIVE
        return RETIRED if today >= self.retires_on else DEPRECATED

    @property
    def accepts_sampling_params(self) -> bool:
        return self.generation < _CURRENT_GENERATION

    @property
    def input_token_ratio(self) -> float:
        return 1.0 if self.generation < _CURRENT_GENERATION else CURRENT_TOKENIZER_RATIO


_SPECS: Tuple[ModelSpec, ...] = (
    # Active.
    ModelSpec("claude-haiku-5-5", "haiku", (5, 5)),
    ModelSpec("claude-haiku-4-5-20251001", "haiku", (4, 5)),
    ModelSpec("claude-sonnet-5-5", "sonnet", (5, 5)),
    ModelSpec("claude-sonnet-5", "sonnet", (5, 0)),
    ModelSpec("claude-sonnet-4-6", "sonnet", (4, 6)),
    ModelSpec("claude-opus-5-5", "opus", (5, 5)),
    ModelSpec("claude-opus-5", "opus", (5, 0)),
    ModelSpec("claude-opus-4-8", "opus", (4, 8)),
    ModelSpec("claude-opus-4-7", "opus", (4, 7)),
    ModelSpec("claude-opus-4-6", "opus", (4, 6)),
    ModelSpec("claude-fable-5-2", "fable", (5, 2)),
    ModelSpec("claude-fable-5-1", "fable", (5, 1)),
    ModelSpec("claude-fable-5", "fable", (5, 0)),
    # Deprecated: served until the date.
    ModelSpec("claude-opus-4-5-20251101", "opus", (4, 5), date(2027, 1, 22), "claude-opus-5-5"),
    # Retired. Kept so a stale setting resolves to its replacement instead of
    # failing on the first call of an incident.
    ModelSpec("claude-sonnet-4-5-20250929", "sonnet", (4, 5), date(2026, 11, 30), "claude-sonnet-5-5"),
    ModelSpec("claude-opus-4-1-20250805", "opus", (4, 1), date(2026, 8, 5), "claude-opus-4-8"),
    ModelSpec("claude-opus-4-20250514", "opus", (4, 0), date(2026, 6, 15), "claude-opus-4-8"),
    ModelSpec("claude-sonnet-4-20250514", "sonnet", (4, 0), date(2026, 6, 15), "claude-sonnet-5-5"),
    ModelSpec("claude-3-haiku-20240307", "haiku", (3, 0), date(2026, 4, 20), "claude-haiku-4-5-20251001"),
    ModelSpec("claude-3-7-sonnet-20250219", "sonnet", (3, 7), date(2026, 2, 19), "claude-sonnet-5-5"),
    ModelSpec("claude-3-5-haiku-20241022", "haiku", (3, 5), date(2026, 2, 19), "claude-haiku-4-5-20251001"),
    ModelSpec("claude-3-opus-20240229", "opus", (3, 0), date(2026, 1, 5), "claude-opus-4-8"),
    ModelSpec("claude-3-5-sonnet-20241022", "sonnet", (3, 5), date(2025, 10, 28), "claude-sonnet-5-5"),
)


def normalize(model_id: str) -> str:
    """The id without a provider prefix, a trailing date stamp or ``-latest``.

    ``anthropic/claude-sonnet-4-5-20250929``, ``claude-sonnet-4-5`` and
    ``claude-sonnet-4-5-latest`` name one model, so they share one entry.
    """
    bare = model_id.strip().rsplit("/", 1)[-1]
    parts = bare.split("-")
    if parts and parts[-1] == "latest":
        parts = parts[:-1]
    if parts and parts[-1].isdigit() and len(parts[-1]) >= 6:
        parts = parts[:-1]
    return "-".join(parts)


_BY_KEY: Dict[str, ModelSpec] = {normalize(spec.api_id): spec for spec in _SPECS}


def lookup(model_id: Optional[str]) -> Optional[ModelSpec]:
    if not model_id:
        return None
    return _BY_KEY.get(normalize(model_id))


def _is_claude(model_id: str) -> bool:
    return normalize(model_id).startswith("claude-")


def line_of(model_id: Optional[str]) -> Optional[str]:
    """The model's line, from the catalog or, for a newer id, from its name."""
    if not model_id:
        return None
    spec = lookup(model_id)
    if spec is not None:
        return spec.line
    if not _is_claude(model_id):
        return None
    return next((line for line in LINES if f"-{line}" in normalize(model_id)), None)


def status(model_id: Optional[str], today: Optional[date] = None) -> Optional[str]:
    """``active``, ``deprecated`` or ``retired``; ``None`` when the catalog has no entry."""
    spec = lookup(model_id)
    return spec.status(today or date.today()) if spec else None


@dataclass(frozen=True)
class Resolution:
    """The model to call, and the retired id it replaced, if it replaced one."""

    model_id: str
    replaced: Optional[str] = None


_warned: set = set()


def resolve(model_id: str, today: Optional[date] = None) -> Resolution:
    """Swap a retired model for Anthropic's recommended replacement.

    The replacement keeps the caller's provider prefix, so a LiteLLM model
    string stays a LiteLLM model string. An id the catalog does not know
    passes through unchanged: it is newer than the snapshot, or not Claude.
    """
    today = today or date.today()
    prefix = model_id[: model_id.rfind("/") + 1] if "/" in model_id else ""
    current = model_id
    for _ in range(len(_SPECS)):
        spec = lookup(current)
        if spec is None or spec.status(today) != RETIRED or not spec.replacement:
            break
        current = prefix + spec.replacement
    if current == model_id:
        return Resolution(model_id)
    if model_id not in _warned:
        _warned.add(model_id)
        logger.warning(
            "Model %s is retired; calling its replacement %s. Update the "
            "setting that names it.",
            model_id,
            current,
        )
    return Resolution(current, replaced=model_id)


def accepts_sampling_params(model_id: Optional[str]) -> bool:
    """Whether a non-default temperature, top_p or top_k may be sent.

    An unknown Claude id is newer than the catalog, so it gets the newest
    rule. A non-Claude id is not this catalog's to judge.
    """
    if not model_id:
        return True
    spec = lookup(model_id)
    if spec is not None:
        return spec.accepts_sampling_params
    return not _is_claude(model_id)


def input_token_ratio(model_id: Optional[str]) -> float:
    """Tokens this model spends on text that ``cl100k_base`` counts as one."""
    if not model_id:
        return CURRENT_TOKENIZER_RATIO
    spec = lookup(model_id)
    if spec is not None:
        return spec.input_token_ratio
    return CURRENT_TOKENIZER_RATIO if _is_claude(model_id) else 1.0


def dearest_input_token_ratio() -> float:
    """The most tokens any catalogued model spends per ``cl100k_base`` token.

    What a budget drawn before the router picks the model has to assume: an
    anchor can put any catalogued model behind any tier.
    """
    return max(spec.input_token_ratio for spec in _SPECS)


def routed_model(line: str) -> str:
    """The pinned model for a line, clamped to the routed lines."""
    if line in ROUTED_MODELS:
        return ROUTED_MODELS[line]
    routed = [name for name in LINES if name in ROUTED_MODELS]
    return ROUTED_MODELS[routed[-1] if LINES.index(line) > LINES.index(routed[-1]) else routed[0]]

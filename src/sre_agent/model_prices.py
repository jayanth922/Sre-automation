"""Prices for served Claude models that the pinned LiteLLM table predates.

Accounting and spend reservations price every call from LiteLLM's bundled
price table, pinned so cost never depends on a file fetched at import (see
``sre_agent/__init__``). A pinned table lags new models: litellm 1.99.0 has no
row for the Claude 5.5 line or Fable 5.1 and 5.2, so without this overlay a
call to any of them, including ``claude-sonnet-5-5``, which the catalog
substitutes for the retired ``claude-sonnet-4-5``, is reserved at guessed
fallback rates and its cost goes unrecorded.

Rows come from Anthropic's pricing page as read on ``PRICES_AS_OF``, written in
USD per million tokens and stored in LiteLLM's own keys and per-token units, so
``model_accounting`` reads a row exactly as it reads LiteLLM's and a row can be
checked against LiteLLM's cost function. ``model_accounting`` consults a row
only when LiteLLM has none. ``tests/test_model_prices.py`` fails once the pinned
table prices an overlaid model, which is the signal to delete the row.

Two details a uniform rule would get wrong:

- Cache reads are 0.1x base input for most models but 0.05x on Opus 5.5 and
  Sonnet 5.5, and 0.025x on Fable 5.1 and 5.2.
- Haiku 5.5 is priced by prompt length. A prompt over 100,000 tokens, counting
  cache reads and writes, pays the higher rates for every token in the
  request. LiteLLM spells that ``<rate>_above_100k_tokens``.

To refresh: re-read the page, update ``PRICES_AS_OF`` and the rows, and delete
any row LiteLLM now carries.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, Optional

PRICES_AS_OF = date(2026, 12, 18)
SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"


def _rates(
    *,
    input: float,
    write_5m: float,
    write_1h: float,
    read: float,
    output: float,
    above: Optional[str] = None,
) -> Dict[str, float]:
    """One rate tier in LiteLLM's keys, from USD per million tokens."""
    suffix = f"_above_{above}_tokens" if above else ""
    usd_per_mtok = {
        "input_cost_per_token": input,
        "cache_creation_input_token_cost": write_5m,
        "cache_creation_input_token_cost_above_1hr": write_1h,
        "cache_read_input_token_cost": read,
        "output_cost_per_token": output,
    }
    return {key + suffix: value / 1e6 for key, value in usd_per_mtok.items()}


OVERLAY: Dict[str, Dict[str, float]] = {
    "claude-fable-5-2": _rates(input=8, write_5m=10, write_1h=16, read=0.20, output=40),
    "claude-fable-5-1": _rates(input=10, write_5m=12.50, write_1h=20, read=0.25, output=50),
    "claude-opus-5-5": _rates(input=4, write_5m=5, write_1h=8, read=0.20, output=20),
    "claude-sonnet-5-5": _rates(input=2, write_5m=2.50, write_1h=4, read=0.10, output=10),
    "claude-haiku-5-5": {
        **_rates(input=0.10, write_5m=0.125, write_1h=0.20, read=0.01, output=0.50),
        **_rates(
            input=0.50, write_5m=0.625, write_1h=1, read=0.05, output=2.50, above="100k"
        ),
    },
}

TABLE = f"overlay@{PRICES_AS_OF.isoformat()}"


def overlay_entry(model: str) -> Optional[Dict[str, float]]:
    """The overlay's row for a bare model id, or ``None``."""
    return OVERLAY.get(model)

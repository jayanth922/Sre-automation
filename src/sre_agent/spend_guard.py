#!/usr/bin/env python3
"""Spend rails: every model call is metered, capped and stoppable.

Before this, the only way to stop spend was to stop the API. Two paid Act 1
rehearsals each opened a second paid investigation off a cascade alert after
the trial had ended, and nothing in ``src/sre_agent`` could have refused it.

Every routed model call passes through ``model_accounting.instrument_llm``,
which attaches ``SpendGuardCallback`` ahead of every other handler. Before the
request is sent the guard *reserves* that call's worst-case cost against two
ledgers, the incident's and the UTC day's, and refuses the call if either
would cross its cap. When the call returns the reservation *settles* to the
cost the accounting record shows.

A USD gate was rejected once (DECISIONS.md, "turn bounds"): cost is known only
after the call, usage can be missing, and a refused call can be retried into
paying anyway. The design answers each:

- **Worst case first.** The reservation is the call's input (counted with the
  context budget's tokenizer and safety ratio) priced as if every token were
  written to the 1h prompt cache, plus ``max_tokens`` of output. A call can
  cost less than its reservation, never more, so the cap holds before the
  bill is known.
- **Missing usage keeps the reservation.** A call that returns no usage is
  settled at its worst case; so is one that timed out or was cancelled, since
  the provider may have finished it. Only an error response, which is not
  billed, settles at zero.
- **A refusal is terminal.** The graph runner stops the investigation, the
  incident escalates with the spend, and the durable job fails without a
  retry: a retry would only be refused again.

Ledgers live in Redis, shared by every process. When Redis cannot be read, no
call can be metered, so none is allowed: the guard fails closed, like the
mutation gateway.

The kill switch is a Redis key, operated from inside the container:

    uv run python -m sre_agent.spend_guard halt --reason "runaway cascade"
    uv run python -m sre_agent.spend_guard status
    uv run python -m sre_agent.spend_guard resume

While halted, every model call is refused, so a running investigation stops
at its next model call. The job worker stops claiming queued investigations,
which wait and run after ``resume``. The API stays up: alerts are still
received, recorded and queued.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

try:  # Keep the module importable in dependency-light evaluator environments.
    from langchain_core.callbacks import BaseCallbackHandler
except ImportError:  # pragma: no cover - exercised only without LangChain
    class BaseCallbackHandler:  # type: ignore[no-redef]
        pass

logger = logging.getLogger(__name__)

MICROS_PER_USD = 1_000_000

CAP_INCIDENT_ENV = "SPEND_CAP_INCIDENT_USD"
CAP_DAILY_ENV = "SPEND_CAP_DAILY_USD"
# An investigation cost $0.6–1.2 in the Act 1 rehearsals, so $3 is headroom for
# one hard incident, not a target. $20 a day is about twenty incidents.
DEFAULT_INCIDENT_CAP_USD = 3.00
DEFAULT_DAILY_CAP_USD = 20.00
CAP_OFF = "off"

# Rates for a model the pinned price table does not know, in USD per million
# tokens. Deliberately the most expensive Claude tier (Opus 4.1: $15 input,
# so $30 for a 1h cache write, and $75 output): an unpriced model is reserved
# for as if it were the dearest, not refused, and the record says so.
FALLBACK_INPUT_ENV = "SPEND_FALLBACK_INPUT_USD_PER_MTOK"
FALLBACK_OUTPUT_ENV = "SPEND_FALLBACK_OUTPUT_USD_PER_MTOK"
DEFAULT_FALLBACK_INPUT_USD_PER_MTOK = 30.0
DEFAULT_FALLBACK_OUTPUT_USD_PER_MTOK = 75.0

_KEY_PREFIX = "sentinel:spend:v1"
HALT_KEY = f"{_KEY_PREFIX}:halt"
# Long enough for a month of `status` history; the incident ledger has to
# outlive any re-investigation of the incident, so it gets the same.
_LEDGER_TTL_SECONDS = 35 * 24 * 3600

# Refusal reasons.
INCIDENT_CAP = "incident_cap"
DAILY_CAP = "daily_cap"
HALTED = "halted"
LEDGER_UNAVAILABLE = "ledger_unavailable"


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _usd_to_micros(usd: float) -> int:
    # Rounded before the ceiling so float noise ($0.0135 -> 13500.000000000002)
    # never adds a micro-dollar that was not spent.
    return int(math.ceil(round(usd * MICROS_PER_USD, 6)))


def _usd(micros: Optional[int]) -> Optional[float]:
    return None if micros is None else round(micros / MICROS_PER_USD, 6)


def _cap_micros(name: str, default_usd: float) -> Optional[int]:
    """A cap in micro-USD, or None when it is explicitly ``off``.

    An unreadable value falls back to the default rather than to no cap: a
    typo must never be what turns the rail off.
    """
    raw = os.getenv(name, "").strip()
    if not raw:
        return _usd_to_micros(default_usd)
    if raw.lower() == CAP_OFF:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        logger.warning(
            "%s=%r is not a dollar amount or %r; using the default $%.2f",
            name,
            raw,
            CAP_OFF,
            default_usd,
        )
        return _usd_to_micros(default_usd)
    return _usd_to_micros(value)


@dataclass(frozen=True)
class SpendCaps:
    incident_micros: Optional[int]
    daily_micros: Optional[int]

    def as_dict(self) -> Dict[str, Optional[float]]:
        return {
            "incident_cap_usd": _usd(self.incident_micros),
            "daily_cap_usd": _usd(self.daily_micros),
        }


def spend_caps() -> SpendCaps:
    return SpendCaps(
        incident_micros=_cap_micros(CAP_INCIDENT_ENV, DEFAULT_INCIDENT_CAP_USD),
        daily_micros=_cap_micros(CAP_DAILY_ENV, DEFAULT_DAILY_CAP_USD),
    )


def utc_day(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()


# How far below a long-context threshold a reservation's token estimate may
# sit and still be reserved at that tier. The estimate is a local count scaled
# by the tokenizer ratio, a ~30% correction. The margin of 2 is a deliberate
# overestimate of how far that estimate can fall short of the billed length.
TIER_REACH = 2.0


def _rate_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


# --------------------------------------------------------------------------
# The worst case
# --------------------------------------------------------------------------


def worst_case_micros(
    model: Optional[str], input_tokens: int, max_output_tokens: int
) -> tuple[int, Dict[str, Any]]:
    """The most this call can cost, in micro-USD, and how that was priced.

    Input is priced at the dearest way an input token can be billed: the base
    rate or a cache write, whichever is higher (a 1h write is 2x base). Output
    is ``max_output_tokens``, the ceiling the request itself sets.

    A model priced by prompt length (Haiku 5.5 costs 5x over 100K tokens) bills
    the whole call at the tier its prompt reaches. Near a threshold, an
    undercount would under-reserve by that multiple, not by a few tokens. So a
    tier is assumed once the estimate reaches ``1 / TIER_REACH`` of its
    threshold.

    ``input_tokens`` is a local ``cl100k_base`` count, which tracks Claude's
    older tokenizer. Claude 4.7 and later spend about 1.35x the tokens on the
    same text, so the count is scaled by ``model_catalog.input_token_ratio``.
    Without it, a call to Sonnet 5 or Opus 5 could cost more than its
    reservation, the one thing a reservation must never allow.
    """
    try:
        from . import model_catalog
        from .model_accounting import _price_table_entry, price_tiers
    except ImportError:
        from sre_agent import model_catalog
        from sre_agent.model_accounting import _price_table_entry, price_tiers

    counted_input_tokens = max(0, int(input_tokens))
    tokenizer_ratio = model_catalog.input_token_ratio(model)
    input_tokens = math.ceil(counted_input_tokens * tokenizer_ratio)
    max_output_tokens = max(0, int(max_output_tokens))
    tiers = [
        (above, rates)
        for above, rates in price_tiers(_price_table_entry(model))
        if above is None or input_tokens * TIER_REACH > above
    ]
    input_rate = output_rate = tier_above_tokens = None
    if tiers:
        input_rate = max(
            max(
                rates["input_cost_per_token"],
                rates["cache_creation_input_token_cost"],
                rates["cache_creation_input_token_cost_above_1hr"],
            )
            for _, rates in tiers
        )
        output_rate = max(rates["output_cost_per_token"] for _, rates in tiers)
        tier_above_tokens = tiers[-1][0]
    priced_by = "price_table"
    if input_rate is None or output_rate is None:
        priced_by = "fallback"
        input_rate = _rate_env(FALLBACK_INPUT_ENV, DEFAULT_FALLBACK_INPUT_USD_PER_MTOK) / 1e6
        output_rate = _rate_env(FALLBACK_OUTPUT_ENV, DEFAULT_FALLBACK_OUTPUT_USD_PER_MTOK) / 1e6
    cost = input_tokens * input_rate + max_output_tokens * output_rate
    micros = max(1, _usd_to_micros(cost))
    return micros, {
        "model": model,
        "input_tokens": input_tokens,
        "counted_input_tokens": counted_input_tokens,
        "tokenizer_ratio": tokenizer_ratio,
        "max_output_tokens": max_output_tokens,
        "input_rate": input_rate,
        "output_rate": output_rate,
        "tier_above_tokens": tier_above_tokens,
        "priced_by": priced_by,
    }


# --------------------------------------------------------------------------
# Refusal
# --------------------------------------------------------------------------


class SpendRefused(RuntimeError):
    """A model call refused before it was sent. Terminal for the investigation."""

    def __init__(
        self,
        reason: str,
        *,
        incident_id: Optional[str],
        day: str,
        requested_micros: int,
        incident_micros: int,
        incident_calls: int,
        day_micros: int,
        caps: SpendCaps,
        model: Optional[str] = None,
        halt: Optional[Dict[str, Any]] = None,
        detail: Optional[str] = None,
    ) -> None:
        self.reason = reason
        self.incident_id = incident_id
        self.day = day
        self.requested_micros = requested_micros
        self.incident_micros = incident_micros
        self.incident_calls = incident_calls
        self.day_micros = day_micros
        self.caps = caps
        self.model = model
        self.halt = halt
        self.detail = detail
        super().__init__(self.headline())

    def headline(self) -> str:
        if self.reason == INCIDENT_CAP:
            return (
                f"spend cap: this incident has metered ${self.incident_micros / MICROS_PER_USD:.2f} "
                f"of its ${(self.caps.incident_micros or 0) / MICROS_PER_USD:.2f} cap; the next "
                f"model call could cost up to ${self.requested_micros / MICROS_PER_USD:.2f}"
            )
        if self.reason == DAILY_CAP:
            return (
                f"daily spend cap: {self.day} has metered ${self.day_micros / MICROS_PER_USD:.2f} "
                f"of its ${(self.caps.daily_micros or 0) / MICROS_PER_USD:.2f} cap; the next "
                f"model call could cost up to ${self.requested_micros / MICROS_PER_USD:.2f}"
            )
        if self.reason == HALTED:
            why = (self.halt or {}).get("reason") or "no reason given"
            return f"model spend is halted by an operator ({why})"
        return f"the spend ledger could not be read ({self.detail or 'unavailable'})"

    def summary(self) -> Dict[str, Any]:
        """The spend facts, for the timeline, the job row and the run record."""
        return {
            "reason": self.reason,
            "incident_id": self.incident_id,
            "day": self.day,
            "requested_usd": _usd(self.requested_micros),
            "incident_spent_usd": _usd(self.incident_micros),
            "incident_calls": self.incident_calls,
            "day_spent_usd": _usd(self.day_micros),
            **self.caps.as_dict(),
            "model": self.model,
            "halt": self.halt,
            "detail": self.detail,
        }


def escalation_text(refusal: SpendRefused) -> str:
    """The Slack notice for an investigation stopped by the spend rails."""
    caps = refusal.caps
    incident_line = (
        f"Spent on this incident: *${refusal.incident_micros / MICROS_PER_USD:.2f}* "
        f"over {refusal.incident_calls} model call(s)"
        + (
            f", cap ${caps.incident_micros / MICROS_PER_USD:.2f}."
            if caps.incident_micros is not None
            else " (no per-incident cap)."
        )
    )
    day_line = (
        f"Spent today ({refusal.day} UTC): *${refusal.day_micros / MICROS_PER_USD:.2f}*"
        + (
            f" of the ${caps.daily_micros / MICROS_PER_USD:.2f} daily cap."
            if caps.daily_micros is not None
            else " (no daily cap)."
        )
    )
    if refusal.reason == INCIDENT_CAP:
        title = ":money_with_wings: *Investigation stopped at this incident's spend cap*"
        why = (
            f"The next model call could have cost up to "
            f"${refusal.requested_micros / MICROS_PER_USD:.2f}, which would take this "
            "incident past its cap, so it was refused before it was sent."
        )
        way_out = (
            "Sentinel will not retry this investigation or spend more on this "
            "incident. Take it from here by hand, or reply `mark resolved`: the "
            "next firing alert then opens a fresh incident with its own budget."
        )
    elif refusal.reason == DAILY_CAP:
        title = ":money_with_wings: *Investigation stopped at the daily spend cap*"
        why = (
            f"The next model call could have cost up to "
            f"${refusal.requested_micros / MICROS_PER_USD:.2f}, which would take today "
            "past the daily cap, so it was refused before it was sent."
        )
        way_out = (
            "No investigation will spend more until 00:00 UTC, unless an operator "
            "raises `SPEND_CAP_DAILY_USD`. Sentinel will not retry this one; take "
            "it from here by hand."
        )
    elif refusal.reason == HALTED:
        title = ":octagonal_sign: *Investigation stopped: model spend is halted*"
        why = (
            "An operator halted all model spend"
            f" ({(refusal.halt or {}).get('reason') or 'no reason given'}), so the "
            "next model call was refused before it was sent."
        )
        way_out = (
            "Sentinel will not retry this investigation. Queued investigations "
            "wait until the halt is lifted (`python -m sre_agent.spend_guard resume`)."
        )
    else:
        title = ":octagonal_sign: *Investigation stopped: spend could not be metered*"
        why = (
            "The spend ledger (Redis) could not be read, so no model call can be "
            "metered against its caps, and none is allowed."
        )
        way_out = "Sentinel will not retry this investigation; take it from here by hand."
    return "\n".join((title, why, incident_line, day_line, way_out))


# Refusals by run, so the graph runner sees one even if a node caught it.
# Keyed by root trace id (one per investigation run), else by incident id.
_REFUSALS: "OrderedDict[str, SpendRefused]" = OrderedDict()
_REFUSALS_LOCK = threading.Lock()
_MAX_REMEMBERED_REFUSALS = 256


def _refusal_key(root_trace_id: Any, incident_id: Any) -> Optional[str]:
    if root_trace_id:
        return f"trace:{root_trace_id}"
    if incident_id:
        return f"incident:{incident_id}"
    return None


def _remember_refusal(metadata: Dict[str, Any], refusal: SpendRefused) -> None:
    key = _refusal_key(metadata.get("root_trace_id"), metadata.get("incident_id"))
    if key is None:
        return
    with _REFUSALS_LOCK:
        _REFUSALS.setdefault(key, refusal)
        while len(_REFUSALS) > _MAX_REMEMBERED_REFUSALS:
            _REFUSALS.popitem(last=False)


def take_refusal(
    *, root_trace_id: Any = None, incident_id: Any = None
) -> Optional[SpendRefused]:
    """The first spend refusal this run hit, removed so it is handled once."""
    with _REFUSALS_LOCK:
        for key in (
            _refusal_key(root_trace_id, None),
            _refusal_key(None, incident_id),
        ):
            if key and key in _REFUSALS:
                return _REFUSALS.pop(key)
    return None


# --------------------------------------------------------------------------
# Ledgers
# --------------------------------------------------------------------------


class LedgerUnavailable(RuntimeError):
    pass


def _day_key(day: str, field_name: str) -> str:
    return f"{_KEY_PREFIX}:day:{day}:{field_name}"


def _incident_key(incident_id: str, field_name: str) -> str:
    return f"{_KEY_PREFIX}:incident:{incident_id}:{field_name}"


@dataclass
class Reservation:
    call_id: str
    micros: int
    day: str
    incident_id: Optional[str]
    model: Optional[str] = None
    pricing: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReserveOutcome:
    """What a reservation found. Totals are before this call, never including it."""

    refused: Optional[str]
    day_micros: int
    incident_micros: int
    incident_calls: int
    halt: Optional[Dict[str, Any]] = None


class SpendLedger:
    """Shared reservation logic over three primitive operations.

    ``_incr`` must apply every delta atomically and return the new values. The
    reservation is increment-then-verify: both totals are raised by the worst
    case in one step, and if either now exceeds its cap the increment is undone
    and the call refused. Two racing calls can both be refused when only one
    needed to be — never both admitted past the cap.
    """

    def _incr(self, deltas: Dict[str, int]) -> Dict[str, int]:
        raise NotImplementedError

    def _get(self, key: str) -> Optional[str]:
        raise NotImplementedError

    def _set(self, key: str, value: Optional[str]) -> None:
        raise NotImplementedError

    def halted(self) -> Optional[Dict[str, Any]]:
        raw = self._get(HALT_KEY)
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            value = {"reason": str(raw)}
        return value if isinstance(value, dict) else {"reason": str(value)}

    def halt(self, *, reason: str, actor: str) -> Dict[str, Any]:
        record = {
            "reason": reason or "no reason given",
            "actor": actor,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        self._set(HALT_KEY, json.dumps(record, sort_keys=True))
        return record

    def resume(self) -> None:
        self._set(HALT_KEY, None)

    def reserve(
        self, *, micros: int, day: str, incident_id: Optional[str], caps: SpendCaps
    ) -> ReserveOutcome:
        halt = self.halted()
        if halt is not None:
            totals = self.reading(day=day, incident_id=incident_id)
            return ReserveOutcome(
                refused=HALTED,
                day_micros=totals["day_micros"],
                incident_micros=totals["incident_micros"],
                incident_calls=totals["incident_calls"],
                halt=halt,
            )
        deltas = {_day_key(day, "micros"): micros, _day_key(day, "calls"): 1}
        if incident_id:
            deltas[_incident_key(incident_id, "micros")] = micros
            deltas[_incident_key(incident_id, "calls")] = 1
        after = self._incr(deltas)
        day_after = after[_day_key(day, "micros")]
        incident_after = after[_incident_key(incident_id, "micros")] if incident_id else micros
        calls_after = after[_incident_key(incident_id, "calls")] if incident_id else 1
        refused = None
        if caps.daily_micros is not None and day_after > caps.daily_micros:
            refused = DAILY_CAP
        elif (
            incident_id
            and caps.incident_micros is not None
            and incident_after > caps.incident_micros
        ):
            refused = INCIDENT_CAP
        if refused is not None:
            undo = {key: -delta for key, delta in deltas.items()}
            undo[_day_key(day, "refused")] = 1
            self._incr(undo)
        return ReserveOutcome(
            refused=refused,
            day_micros=day_after - micros,
            incident_micros=incident_after - micros,
            incident_calls=calls_after - 1,
        )

    def settle(self, reservation: Reservation, actual_micros: int) -> None:
        delta = int(actual_micros) - reservation.micros
        if delta == 0:
            return
        deltas = {_day_key(reservation.day, "micros"): delta}
        if reservation.incident_id:
            deltas[_incident_key(reservation.incident_id, "micros")] = delta
        self._incr(deltas)

    def reading(self, *, day: str, incident_id: Optional[str] = None) -> Dict[str, int]:
        def number(key: str) -> int:
            try:
                return int(self._get(key) or 0)
            except ValueError:
                return 0

        return {
            "day_micros": number(_day_key(day, "micros")),
            "day_calls": number(_day_key(day, "calls")),
            "day_refused": number(_day_key(day, "refused")),
            "incident_micros": number(_incident_key(incident_id, "micros")) if incident_id else 0,
            "incident_calls": number(_incident_key(incident_id, "calls")) if incident_id else 0,
        }


class InMemorySpendLedger(SpendLedger):
    """One process's ledger. For tests and single-process tools, never the API."""

    def __init__(self) -> None:
        self._values: Dict[str, str] = {}
        self._lock = threading.Lock()

    def _incr(self, deltas: Dict[str, int]) -> Dict[str, int]:
        with self._lock:
            after = {}
            for key, delta in deltas.items():
                value = int(self._values.get(key, "0")) + int(delta)
                self._values[key] = str(value)
                after[key] = value
            return after

    def _get(self, key: str) -> Optional[str]:
        with self._lock:
            return self._values.get(key)

    def _set(self, key: str, value: Optional[str]) -> None:
        with self._lock:
            if value is None:
                self._values.pop(key, None)
            else:
                self._values[key] = value


class RedisSpendLedger(SpendLedger):
    """The shared ledger. Every failure is ``LedgerUnavailable``: callers fail closed."""

    def __init__(self, client: Any = None) -> None:
        self._client = client

    def _redis(self) -> Any:
        client = self._client
        if client is None:
            try:
                from .redis_state_store import get_state_store
            except ImportError:
                from sre_agent.redis_state_store import get_state_store
            client = getattr(get_state_store(), "redis_client", None)
        if client is None:
            raise LedgerUnavailable("Redis is not connected")
        return client

    def _incr(self, deltas: Dict[str, int]) -> Dict[str, int]:
        try:
            pipe = self._redis().pipeline(transaction=True)
            keys = list(deltas)
            for key in keys:
                pipe.incrby(key, int(deltas[key]))
                pipe.expire(key, _LEDGER_TTL_SECONDS)
            results = pipe.execute()
        except LedgerUnavailable:
            raise
        except Exception as exc:
            raise LedgerUnavailable(f"{type(exc).__name__}: {exc}") from exc
        return {key: int(results[index * 2]) for index, key in enumerate(keys)}

    def _get(self, key: str) -> Optional[str]:
        try:
            value = self._redis().get(key)
        except LedgerUnavailable:
            raise
        except Exception as exc:
            raise LedgerUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if isinstance(value, bytes):  # a client without decode_responses
            value = value.decode("utf-8", "replace")
        return None if value is None else str(value)

    def _set(self, key: str, value: Optional[str]) -> None:
        try:
            if value is None:
                self._redis().delete(key)
            else:
                self._redis().set(key, value)
        except LedgerUnavailable:
            raise
        except Exception as exc:
            raise LedgerUnavailable(f"{type(exc).__name__}: {exc}") from exc


_LEDGER_OVERRIDE: Optional[SpendLedger] = None


def use_ledger(ledger: Optional[SpendLedger]) -> Optional[SpendLedger]:
    """Install ``ledger`` in place of Redis (tests); returns the previous one."""
    global _LEDGER_OVERRIDE
    previous, _LEDGER_OVERRIDE = _LEDGER_OVERRIDE, ledger
    return previous


def get_spend_ledger() -> SpendLedger:
    return _LEDGER_OVERRIDE if _LEDGER_OVERRIDE is not None else RedisSpendLedger()


def investigations_halted() -> Optional[Dict[str, Any]]:
    """Why new investigations must not start, or None when they may.

    An unreadable ledger counts as halted: every model call would be refused,
    so starting an investigation would only burn its attempt.
    """
    try:
        return get_spend_ledger().halted()
    except Exception as exc:
        return {"reason": f"spend ledger unavailable: {exc}", "ledger_unavailable": True}


# --------------------------------------------------------------------------
# The guard
# --------------------------------------------------------------------------


def _clean(value: Any) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    return text or None


def _input_tokens(messages: Iterable[Any], invocation: Dict[str, Any]) -> int:
    try:
        from .context_compaction import count_tokens, messages_tokens
    except ImportError:
        from sre_agent.context_compaction import count_tokens, messages_tokens

    # In cl100k_base units: `worst_case_micros` scales by the called model's own
    # tokenizer ratio, so counting in the dearest one here would apply it twice.
    cl100k = 1.0
    total = 0
    for batch in messages or []:
        # A chat call sends lists of messages; a completion call, prompt strings.
        total += (
            count_tokens(batch, tokenizer_ratio=cl100k)
            if isinstance(batch, str)
            else messages_tokens(list(batch), tokenizer_ratio=cl100k)
        )
    # Bound tool schemas are sent with every request and billed as input.
    for key in ("tools", "functions"):
        if invocation.get(key):
            schema = json.dumps(invocation[key], sort_keys=True, default=str)
            total += count_tokens(schema, tokenizer_ratio=cl100k)
    return total


def _max_output_tokens(invocation: Dict[str, Any], metadata: Dict[str, Any]) -> int:
    for value in (
        invocation.get("max_tokens"),
        invocation.get("max_output_tokens"),
        metadata.get("ls_max_tokens"),
    ):
        try:
            if value is not None and int(value) > 0:
                return int(value)
        except (TypeError, ValueError):
            continue
    try:
        from .context_compaction import reserved_output_tokens
    except ImportError:
        from sre_agent.context_compaction import reserved_output_tokens
    return int(reserved_output_tokens())


# Error types after which the provider may still have finished, and billed,
# the request: the client gave up, not the server.
_MAYBE_BILLED_ERROR_MARKERS = ("timeout", "cancelled", "connection")


def _maybe_billed(error: BaseException) -> bool:
    names = [cls.__name__.lower() for cls in type(error).__mro__]
    return any(marker in name for name in names for marker in _MAYBE_BILLED_ERROR_MARKERS)


class SpendGuardCallback(BaseCallbackHandler):
    """Reserve before the call, refuse over a cap, settle after.

    ``raise_error`` makes LangChain propagate the refusal instead of logging
    it; ``run_inline`` runs this ahead of every non-inline handler, so a
    refused call reaches neither the provider nor the accounting record.
    """

    raise_error = True
    run_inline = True

    def __init__(self, *, model: Optional[str] = None) -> None:
        super().__init__()
        self.model = model
        self._reserved: Dict[str, Reservation] = {}
        self._lock = threading.Lock()

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[Any]],
        *,
        run_id: Any,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        del serialized
        invocation = dict(kwargs.get("invocation_params") or {})
        self._reserve(run_id, dict(metadata or {}), invocation, _input_tokens(messages, invocation))

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        *,
        run_id: Any,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        del serialized
        invocation = dict(kwargs.get("invocation_params") or {})
        self._reserve(run_id, dict(metadata or {}), invocation, _input_tokens(prompts, invocation))

    def _reserve(
        self,
        run_id: Any,
        metadata: Dict[str, Any],
        invocation: Dict[str, Any],
        input_tokens: int,
    ) -> None:
        incident_id = _clean(metadata.get("incident_id"))
        model = (
            _clean(invocation.get("model"))
            or _clean(invocation.get("model_name"))
            or _clean(metadata.get("ls_model_name"))
            or self.model
        )
        micros, pricing = worst_case_micros(
            model, input_tokens, _max_output_tokens(invocation, metadata)
        )
        day = utc_day()
        caps = spend_caps()
        try:
            outcome = get_spend_ledger().reserve(
                micros=micros, day=day, incident_id=incident_id, caps=caps
            )
        except Exception as exc:
            refusal = SpendRefused(
                LEDGER_UNAVAILABLE,
                incident_id=incident_id,
                day=day,
                requested_micros=micros,
                incident_micros=0,
                incident_calls=0,
                day_micros=0,
                caps=caps,
                model=model,
                detail=f"{type(exc).__name__}: {exc}",
            )
        else:
            if outcome.refused is None:
                with self._lock:
                    self._reserved[str(run_id)] = Reservation(
                        call_id=str(run_id),
                        micros=micros,
                        day=day,
                        incident_id=incident_id,
                        model=model,
                        pricing=pricing,
                    )
                return
            refusal = SpendRefused(
                outcome.refused,
                incident_id=incident_id,
                day=day,
                requested_micros=micros,
                incident_micros=outcome.incident_micros,
                incident_calls=outcome.incident_calls,
                day_micros=outcome.day_micros,
                caps=caps,
                model=model,
                halt=outcome.halt,
            )
        _remember_refusal(metadata, refusal)
        logger.warning(
            "Model call refused for incident %s: %s", incident_id or "-", refusal.headline()
        )
        raise refusal

    def _pop(self, run_id: Any) -> Optional[Reservation]:
        with self._lock:
            return self._reserved.pop(str(run_id), None)

    def _settle(self, reservation: Reservation, actual_micros: int, how: str) -> None:
        # Never raises: this runs after a call that has already been paid for,
        # and `raise_error` would hand the exception to the caller as if the
        # call itself had failed.
        try:
            get_spend_ledger().settle(reservation, actual_micros)
        except Exception as exc:
            logger.error(
                "Spend settle failed for call %s (%s); its $%.4f reservation stays "
                "counted: %s",
                reservation.call_id,
                how,
                reservation.micros / MICROS_PER_USD,
                exc,
            )

    def on_llm_end(self, response: Any, *, run_id: Any, **kwargs: Any) -> None:
        del kwargs
        reservation = self._pop(run_id)
        if reservation is None:
            return
        try:
            try:
                from .model_accounting import _actual_route, call_cost
            except ImportError:
                from sre_agent.model_accounting import _actual_route, call_cost

            _, model = _actual_route(response, None, reservation.model)
            cost_usd = call_cost(response, model)[0]
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Spend settle could not price call %s: %s", reservation.call_id, exc)
            cost_usd = None
        if cost_usd is None:
            # No usage, no price: the worst case is the only honest number.
            self._settle(reservation, reservation.micros, "usage unavailable")
            return
        self._settle(reservation, _usd_to_micros(max(0.0, float(cost_usd))), "settled")

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        del kwargs
        reservation = self._pop(run_id)
        if reservation is None:
            return
        if _maybe_billed(error):
            self._settle(reservation, reservation.micros, type(error).__name__)
        else:
            self._settle(reservation, 0, type(error).__name__)


# --------------------------------------------------------------------------
# Operator CLI
# --------------------------------------------------------------------------


def status(*, incident_id: Optional[str] = None, day: Optional[str] = None) -> Dict[str, Any]:
    day = day or utc_day()
    ledger = get_spend_ledger()
    reading = ledger.reading(day=day, incident_id=incident_id)
    report: Dict[str, Any] = {
        "day": day,
        "day_spent_usd": _usd(reading["day_micros"]),
        "day_calls": reading["day_calls"],
        "day_refused": reading["day_refused"],
        **spend_caps().as_dict(),
        "halted": ledger.halted(),
    }
    if incident_id:
        report.update(
            incident_id=incident_id,
            incident_spent_usd=_usd(reading["incident_micros"]),
            incident_calls=reading["incident_calls"],
        )
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sre_agent.spend_guard",
        description="Spend rails: read the ledger, or halt and resume model spend.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("status", help="today's spend, the caps and the halt")
    show.add_argument("--incident", help="also show one incident's spend")
    show.add_argument("--day", help="UTC day, YYYY-MM-DD (default today)")
    stop = commands.add_parser("halt", help="refuse every model call and stop claiming jobs")
    stop.add_argument("--reason", required=True)
    stop.add_argument("--actor", default=os.getenv("USER") or "operator")
    commands.add_parser("resume", help="lift the halt")
    args = parser.parse_args(argv)

    try:
        if args.command == "halt":
            record = get_spend_ledger().halt(reason=args.reason, actor=args.actor)
            print(json.dumps({"halted": record}, indent=2, sort_keys=True))
        elif args.command == "resume":
            get_spend_ledger().resume()
            print(json.dumps({"halted": None}, indent=2))
        else:
            print(json.dumps(status(incident_id=args.incident, day=args.day), indent=2, sort_keys=True))
    except LedgerUnavailable as exc:
        print(f"spend ledger unavailable: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())

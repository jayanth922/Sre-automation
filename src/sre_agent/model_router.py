#!/usr/bin/env python3
"""
Model Router — task-aware model tier selection for the SRE multi-agent system.

Scope, stated plainly
---------------------
What is live: every production LLM call routes by :class:`TaskType` to a model
tier, resolved one model line (haiku < sonnet < opus) up or down from the
cluster's own anchor model. Every decision then passes through
``model_catalog``: a retired model is replaced by its successor, and a model
that accepts only default sampling gets no temperature.

What is not: this is **not** adaptive or data-driven routing, and it is not
cross-provider. ``SUPPORTED_PROVIDERS`` is ``("anthropic",)``; the per-tier
provider override is validated against it. ``complexity`` and
:class:`RequestContext` (budget, off-policy) are implemented and tested, but no
production caller passes either — every live call site uses the defaults. Until
a caller measures and supplies them, the honest claim is "static task tiers",
not "adaptive routing", and there is no evidence here that routing saves money.
Proving that needs a per-task cost/quality frontier and a router-vs-fixed-model
experiment, neither of which exists yet.

Motivation
----------
The runtime already abstracts providers behind ``create_llm_with_error_handling``
(see ``llm_utils.py``), but every call in the OODA loop uses the *same* global
``LLM_PROVIDER`` and model. The workload, however, is heterogeneous:

- Supervisor **routing** and **narration** are cheap, high-frequency calls where
  a small/fast model is fine.
- The Reflector's **hypothesis** and the Planner's **remediation plan** are the
  high-stakes reasoning calls that justify a stronger (and pricier) model.

The *hypothesis* is that routing each task to an appropriate model tier cuts
cost and latency without sacrificing quality on the calls that matter. It is
plausible and it is unmeasured — see "Scope, stated plainly" above. This
router makes the decision explicit, deterministic, testable, and configurable
via environment variables; it does not make the hypothesis true, and no
document in this repository should assert the saving as a result. It is a
strict superset of the previous behaviour: when disabled
(``MODEL_ROUTER_ENABLED=false``) it falls back to the existing single-provider
path, so nothing breaks.

Design
------
``select_model()`` is pure logic (no LLM imports) so it is trivially unit-tested.
``route_llm()`` performs the same selection and then lazily delegates to the
existing provider constructors. Provider/model identity is explicit; Sentinel
does not silently cross a tenant's configured provider boundary.
"""

from __future__ import annotations

import logging
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from . import model_catalog

logger = logging.getLogger(__name__)

# Per-cluster decrypted LLM API key, bound for the duration of one graph
# execution (see agent_runtime.py). Task-local via contextvars rather than
# threaded as a plain argument/kwarg: route_llm() is called from deep inside
# LangGraph node closures that only carry AgentState (which the checkpointer
# persists to Postgres/Redis) — a real API key must never end up in that
# state, so it travels out-of-band instead.
_current_api_key: ContextVar[Optional[str]] = ContextVar(
    "_current_api_key", default=None
)


def bind_api_key(api_key: Optional[str]):
    """Bind the current task's LLM API key; returns a token for reset_api_key()."""
    return _current_api_key.set(api_key)


def reset_api_key(token) -> None:
    _current_api_key.reset(token)


# The cluster's own chosen model, bound for one graph execution next to its
# key. Reflection and planning pass ``anchor_model`` explicitly; specialists
# and narration build their LLMs from closures that never see the cluster, so
# without this a cluster set to Opus with routing off ran its specialists on
# the ``ANTHROPIC_MODEL`` default.
_current_anchor_model: ContextVar[Optional[str]] = ContextVar(
    "_current_anchor_model", default=None
)


def bind_anchor_model(model: Optional[str]):
    """Bind the current task's anchor model; returns a token for reset_anchor_model()."""
    return _current_anchor_model.set(model)


def reset_anchor_model(token) -> None:
    _current_anchor_model.reset(token)


# The cluster's own model endpoint, bound with its key. Without it a cluster
# that saved a gateway or self-hosted URL still called api.anthropic.com.
_current_base_url: ContextVar[Optional[str]] = ContextVar(
    "_current_base_url", default=None
)


def bind_base_url(base_url: Optional[str]):
    """Bind the current task's model endpoint; returns a token for reset_base_url()."""
    return _current_base_url.set(base_url)


def reset_base_url(token) -> None:
    _current_base_url.reset(token)


# ── Task types (the "what am I about to do?" dimension) ─────────────────────────
class TaskType(str, Enum):
    """The kind of work a given LLM call performs in the OODA loop."""

    ROUTING = "routing"          # supervisor picks the next specialist
    NARRATION = "narration"      # conversational handoff / greeting text
    GREETING = "greeting"        # casual follow-up acknowledgement
    SPECIALIST = "specialist"    # a specialist agent gathering evidence
    AGGREGATION = "aggregation"  # merging specialist findings into a summary
    REFLECTION = "reflection"    # ReflectorNode hypothesis formation (high stakes)
    PLANNING = "planning"        # PlannerNode remediation plan (high stakes)


# ── Model tiers (the "how much horsepower?" dimension) ──────────────────────────
class ModelTier(str, Enum):
    """Cost/capability tier a task is routed to."""

    FAST = "fast"          # cheap, low-latency, high-frequency calls
    BALANCED = "balanced"  # default working tier
    STRONG = "strong"      # highest-capability, high-stakes reasoning


# Default policy: which tier each task type wants. Deliberately conservative —
# only the two genuinely high-stakes reasoning steps escalate to STRONG.
_DEFAULT_POLICY: Dict[TaskType, ModelTier] = {
    TaskType.ROUTING: ModelTier.FAST,
    TaskType.NARRATION: ModelTier.FAST,
    TaskType.GREETING: ModelTier.FAST,
    TaskType.SPECIALIST: ModelTier.BALANCED,
    TaskType.AGGREGATION: ModelTier.BALANCED,
    TaskType.REFLECTION: ModelTier.STRONG,
    TaskType.PLANNING: ModelTier.STRONG,
}

# Ordering used when complexity bumps a task up a tier (and budget bumps down).
_TIER_ORDER: List[ModelTier] = [ModelTier.FAST, ModelTier.BALANCED, ModelTier.STRONG]

# Budget below which the router downgrades to the cheapest tier to conserve spend.
_LOW_BUDGET_THRESHOLD = float(os.getenv("MODEL_ROUTER_LOW_BUDGET_THRESHOLD", "1.0"))

# Suggested per-tier temperatures. Low temps for structured/high-stakes work,
# a touch more warmth for conversational narration.
_TIER_TEMPERATURE: Dict[ModelTier, float] = {
    ModelTier.FAST: 0.3,
    ModelTier.BALANCED: 0.1,
    ModelTier.STRONG: 0.1,
}


class ModelRouterBlocked(Exception):
    """Raised when the router refuses a request (off-policy or budget-exhausted)."""


@dataclass
class RequestContext:
    """Per-request signals the router can use beyond task type.

    Available to callers, exercised by tests, and supplied by **no production
    call site** — `route_llm` is always invoked without it, so budget downgrade
    and off-policy blocking never fire in a live run. Kept rather than deleted
    because the blocking semantics are the right shape for a budget owner to
    wire up; do not describe them as active until one does.
    """

    remaining_budget: Optional[float] = None  # remaining credits/USD; None = unmetered
    off_policy: bool = False                   # caller-classified: disallowed request
    user_id: Optional[str] = None


@dataclass
class RoutingDecision:
    """The outcome of a routing decision — everything a caller needs to build an LLM."""

    task_type: TaskType
    tier: ModelTier
    provider: str
    # None means "send no temperature": the model accepts only its default
    # (Claude 4.7 and later; see ``model_catalog``).
    temperature: Optional[float]
    # ``model_id`` may be None, meaning "use the provider's default from
    # constants.py". It is set when the tier resolves to a model, when an
    # explicit per-tier override exists, or when a retired default is replaced.
    model_id: Optional[str] = None
    reason: str = ""
    blocked: bool = False
    block_reason: str = ""
    llm_kwargs: Dict = field(default_factory=dict)


def _router_enabled(override: Optional[bool] = None) -> bool:
    if override is not None:
        return override
    return os.getenv("MODEL_ROUTER_ENABLED", "true").lower() in ("true", "1", "yes")


# The line each tier routes to when the router picks the line itself.
_TIER_LINE: Dict[ModelTier, str] = {
    ModelTier.FAST: "haiku",
    ModelTier.BALANCED: "sonnet",
    ModelTier.STRONG: "opus",
}


def _anthropic_tier_model(tier: ModelTier, anchor_model: Optional[str]) -> Optional[str]:
    """Resolve a tier to a model, relative to the cluster's own chosen model.

    The ladder is model *lines* (haiku < sonnet < opus < fable), not versions.
    BALANCED returns the anchor verbatim: the cluster's own pick is never
    swapped, except for retirement, which ``_finalize`` handles. FAST and
    STRONG move one line down or up and take that line's pinned model from
    ``model_catalog.ROUTED_MODELS``.

    Versions used to be rungs. ``claude-sonnet-4-5`` sat between Haiku and
    Sonnet 5, so after 2026-11-30 a Sonnet 5 anchor's FAST tier was a retired
    model. A move between lines lands only on a model the catalog pins, and
    the catalog's tests keep every pinned model served.

    Clamping: a Haiku anchor is its own FAST tier, and an anchor at or above
    ``ESCALATION_CEILING`` is its own STRONG tier, so escalation never reaches
    Fable unless the cluster chose it. With no anchor, or one the catalog
    can't place on a line, each tier takes its line's pinned model.
    """
    if not anchor_model:
        return model_catalog.routed_model(_TIER_LINE[tier])
    if tier == ModelTier.BALANCED:
        return anchor_model

    line = model_catalog.line_of(anchor_model)
    if line is None:
        return model_catalog.routed_model(_TIER_LINE[tier])

    lines = model_catalog.LINES
    i = lines.index(line)
    if tier == ModelTier.STRONG:
        if i >= lines.index(model_catalog.ESCALATION_CEILING):
            return anchor_model
        return model_catalog.routed_model(lines[i + 1])
    if i == 0:
        return anchor_model
    return model_catalog.routed_model(lines[i - 1])


def _provider_default_model(provider: str) -> Optional[str]:
    """The model a provider builds when a decision names none."""
    if provider != "anthropic":
        return None
    from .constants import SREConstants

    return SREConstants.model.anthropic_model


def _finalize(decision: RoutingDecision) -> RoutingDecision:
    """Apply the model catalog to a decision before anything is built from it.

    A tier choice can't see two facts about the model it lands on. Is it
    still served? A retired model, whether the decision names it or it is the
    provider default the decision falls back to, is swapped for Anthropic's
    recommended replacement, and ``reason`` says so. Does it accept sampling
    parameters? From Claude 4.7 on, only the default temperature is accepted,
    and API version 2026-10-21 rejects the parameter outright, so the decision
    carries ``temperature=None`` and no backend sends one.
    """
    model = decision.model_id or _provider_default_model(decision.provider)
    if not model:
        return decision
    resolution = model_catalog.resolve(model)
    if resolution.replaced:
        decision.model_id = resolution.model_id
        decision.reason += f" (retired {resolution.replaced} → {resolution.model_id})"
    if decision.temperature is not None and not model_catalog.accepts_sampling_params(
        resolution.model_id
    ):
        decision.temperature = None
    return decision


def _default_provider() -> str:
    return os.getenv("LLM_PROVIDER", "anthropic")


def _escalate(tier: ModelTier, steps: int = 1) -> ModelTier:
    """Bump a tier up by ``steps`` positions, clamped at STRONG."""
    idx = min(_TIER_ORDER.index(tier) + steps, len(_TIER_ORDER) - 1)
    return _TIER_ORDER[idx]


def _downgrade(tier: ModelTier, steps: int = 1) -> ModelTier:
    """Bump a tier down by ``steps`` positions, clamped at FAST."""
    idx = max(_TIER_ORDER.index(tier) - steps, 0)
    return _TIER_ORDER[idx]


def _tier_provider(tier: ModelTier, default_provider: str) -> str:
    """Provider for a tier, validated against the providers the runtime has.

    The per-tier override exists so a tier can be pinned somewhere other than
    ``LLM_PROVIDER``, but it is checked against ``SUPPORTED_PROVIDERS`` — which
    is ``("anthropic",)`` — instead of being trusted.

    Before this check the override was a hole in the fail-closed provider
    contract: ``provider_config`` refuses ``LLM_PROVIDER=groq`` at startup with
    a migration message, while ``MODEL_ROUTER_STRONG_PROVIDER=groq`` sailed past
    it and only came apart later, inside a graph node, on the one call that
    happened to route to the strong tier. Same rejection, same message, at the
    routing boundary now.
    """
    override = os.getenv(f"MODEL_ROUTER_{tier.value.upper()}_PROVIDER", "").strip()
    if not override:
        return default_provider

    from .provider_config import require_supported_provider

    return require_supported_provider(override)


def _tier_model_override(
    tier: ModelTier, provider: str, anchor_model: Optional[str] = None
) -> Optional[str]:
    """Explicit model id for a (tier, provider), if configured.

    Checked most-specific first so you can pin a model per provider *and* tier::

        MODEL_ROUTER_STRONG_MODEL_NVIDIA=meta/llama-3.3-70b-instruct
        MODEL_ROUTER_FAST_MODEL=llama-3.1-8b-instant

    An explicit env override always wins (operator opt-in). Absent that, for
    Anthropic the tier is resolved relative to ``anchor_model`` (the cluster's
    own chosen model) via ``_anthropic_tier_model`` — see that function for
    why this doesn't just jump to the strongest model available.
    """
    specific = os.getenv(f"MODEL_ROUTER_{tier.value.upper()}_MODEL_{provider.upper()}")
    if specific:
        return specific
    generic = os.getenv(f"MODEL_ROUTER_{tier.value.upper()}_MODEL")
    if generic:
        return generic
    if provider == "anthropic":
        return _anthropic_tier_model(tier, anchor_model)
    return None


def select_model(
    task_type: TaskType,
    complexity: str = "simple",
    provider: Optional[str] = None,
    policy: Optional[Dict[TaskType, ModelTier]] = None,
    request: Optional[RequestContext] = None,
    router_enabled: Optional[bool] = None,
    anchor_model: Optional[str] = None,
) -> RoutingDecision:
    """Decide which model tier / provider / model a task should use.

    Pure function — no LLM libraries imported — so it is cheap and easy to test.

    Three axes are implemented; only the first is fed by production callers:
    1. **Task complexity** — task type + simple/complex escalate the tier.
       Live callers pass the task type and leave ``complexity`` at "simple".
    2. **Budget** — a low remaining budget downgrades the tier (cheaper model);
       an exhausted budget blocks the request. No live caller passes ``request``.
    3. **Policy** — an off-policy request is blocked outright. Same: unused live.

    Args:
        task_type: What the LLM call is for (see :class:`TaskType`).
        complexity: "simple" or "complex". "complex" bumps the task up one tier.
        provider: Base provider override; defaults to ``LLM_PROVIDER`` env.
        policy: Optional task→tier policy override (defaults to the built-in one).
        request: Optional per-request budget/policy signals (see :class:`RequestContext`).
        router_enabled: Per-cluster override for whether routing is active;
            defaults to the ``MODEL_ROUTER_ENABLED`` env var when ``None``.
        anchor_model: The cluster's own chosen model (e.g. from Settings). When
            given, FAST/STRONG tiers resolve to the pinned model one line
            below/above this model's line instead of a fixed absolute model —
            see ``_anthropic_tier_model``. With the router disabled, every call
            uses it.

    Returns:
        A :class:`RoutingDecision` (check ``.blocked`` before using).
    """
    if isinstance(task_type, str):
        task_type = TaskType(task_type)

    base_provider = provider or _default_provider()
    active_policy = policy or _DEFAULT_POLICY

    # Off-policy requests are refused regardless of router state.
    if request and request.off_policy:
        return RoutingDecision(
            task_type=task_type, tier=ModelTier.FAST, provider=base_provider,
            temperature=_TIER_TEMPERATURE[ModelTier.FAST],
            blocked=True, block_reason="Request is off-policy and was blocked.",
            reason="blocked: off-policy",
        )

    # Exhausted budget is refused too.
    if request and request.remaining_budget is not None and request.remaining_budget <= 0:
        return RoutingDecision(
            task_type=task_type, tier=ModelTier.FAST, provider=base_provider,
            temperature=_TIER_TEMPERATURE[ModelTier.FAST],
            blocked=True, block_reason="Budget exhausted; request blocked.",
            reason="blocked: budget exhausted",
        )

    # Router off → everything on the BALANCED tier with the base provider: one
    # model for every call. That model is the cluster's own choice when it has
    # one, and the provider default otherwise.
    if not _router_enabled(router_enabled):
        return _finalize(RoutingDecision(
            task_type=task_type,
            tier=ModelTier.BALANCED,
            provider=base_provider,
            temperature=_TIER_TEMPERATURE[ModelTier.BALANCED],
            model_id=anchor_model or None,
            reason=(
                f"Model router disabled; every call uses the cluster model {anchor_model}."
                if anchor_model
                else "Model router disabled (MODEL_ROUTER_ENABLED=false); using base provider default."
            ),
        ))

    tier = active_policy.get(task_type, ModelTier.BALANCED)

    escalated = False
    if str(complexity).lower() == "complex":
        bumped = _escalate(tier, 1)
        if bumped != tier:
            escalated = True
        tier = bumped

    # Budget-constrained downgrade: conserve spend when running low.
    budget_downgraded = False
    if request and request.remaining_budget is not None and request.remaining_budget < _LOW_BUDGET_THRESHOLD:
        bumped_down = _downgrade(tier, 1)
        if bumped_down != tier:
            budget_downgraded = True
        tier = bumped_down

    tier_provider = _tier_provider(tier, base_provider)
    model_override = _tier_model_override(tier, tier_provider, anchor_model)

    reason = f"{task_type.value} → {tier.value} tier on '{tier_provider}'"
    if escalated:
        reason += " (escalated: complex task)"
    if budget_downgraded:
        reason += f" (downgraded: low budget < {_LOW_BUDGET_THRESHOLD})"
    if model_override:
        reason += f" (model={model_override})"

    return _finalize(RoutingDecision(
        task_type=task_type,
        tier=tier,
        provider=tier_provider,
        temperature=_TIER_TEMPERATURE[tier],
        model_id=model_override,
        reason=reason,
    ))


def route_llm(
    task_type: TaskType,
    complexity: str = "simple",
    provider: Optional[str] = None,
    use_fallback: bool = True,
    request: Optional[RequestContext] = None,
    router_enabled: Optional[bool] = None,
    anchor_model: Optional[str] = None,
    **kwargs,
):
    """Select a model for ``task_type`` and build the LLM instance.

    Delegates construction to the existing ``llm_utils`` helpers (imported lazily
    so importing this module has no heavy dependencies). ``use_fallback`` is a
    backward-compatible constructor selector; neither path silently changes the
    configured provider, so accounting records fallback as disallowed.

    Raises:
        ModelRouterBlocked: if the request is off-policy or the budget is exhausted.

    Returns:
        An LLM instance, exactly as ``create_llm_with_error_handling`` would.
    """
    if anchor_model is None:
        anchor_model = _current_anchor_model.get()
    decision = select_model(
        task_type,
        complexity=complexity,
        provider=provider,
        request=request,
        router_enabled=router_enabled,
        anchor_model=anchor_model,
    )
    if decision.blocked:
        logger.warning(f"ModelRouter BLOCKED: {decision.block_reason}")
        raise ModelRouterBlocked(decision.block_reason)
    logger.info(f"ModelRouter: {decision.reason}")

    # Settled once, before either transport: a key and the endpoint it goes to
    # belong together, and a refusal must not fall through to the other path.
    from .cluster_context import model_endpoint

    api_key = kwargs.get("api_key") or _current_api_key.get()
    if not api_key or not str(api_key).strip():
        # Checked here because LiteLLM and the SDKs would otherwise read a key
        # from the environment, and the run would be paid for by nobody's choice.
        from .llm_utils import LLMAuthenticationError

        raise LLMAuthenticationError(
            "No model API key is saved for this cluster. Save one in its Settings."
        )
    base_url = model_endpoint(
        kwargs.get("base_url") or _current_base_url.get(), api_key
    )

    def account(llm):
        from .model_accounting import instrument_llm

        return instrument_llm(
            llm,
            task_type=decision.task_type.value,
            tier=decision.tier.value,
            requested_provider=decision.provider,
            requested_model=decision.model_id,
            fallback_allowed=False,
        )

    # LiteLLM backend (optional): our tier decides one explicit model and
    # LiteLLM provides the compatible transport. Falls through to the provider
    # path if not enabled, no tier model is configured, or LiteLLM is unavailable.
    from .litellm_backend import build_litellm_llm, litellm_enabled, tier_litellm_model

    if litellm_enabled():
        model = tier_litellm_model(
            decision.tier.value, provider=decision.provider, model_id=decision.model_id
        )
        if model:
            # The provider path below applies SREConstants' default_max_tokens
            # through get_model_config. This branch forwarded the caller's
            # kwargs unchanged, so on the live LiteLLM transport -- the one
            # every graded run actually uses -- a call with no explicit
            # max_tokens had no output ceiling at all. Keep the two paths in
            # agreement rather than documenting a default only one honours.
            from .constants import SREConstants

            max_tokens = (
                kwargs.get("max_tokens") or SREConstants.model.default_max_tokens
            )
            try:
                return account(
                    build_litellm_llm(
                        model,
                        temperature=decision.temperature,
                        max_tokens=max_tokens,
                        api_key=api_key,
                        base_url=base_url,
                    )
                )
            except Exception as e:
                logger.warning(f"LiteLLM backend unavailable ({e}); using provider path")

    # Lazy import: keeps ``select_model`` (and this module) importable without
    # langchain installed, which is what makes the unit tests dependency-free.
    from .llm_utils import create_llm_with_error_handling, create_llm_with_fallback

    llm_kwargs = dict(kwargs)
    # Set even when None, so get_model_config's default doesn't fill it in.
    llm_kwargs.setdefault("temperature", decision.temperature)
    if decision.model_id:
        llm_kwargs["model_id"] = decision.model_id
    if api_key:
        llm_kwargs["api_key"] = api_key
    llm_kwargs["base_url"] = base_url

    if use_fallback:
        return account(
            create_llm_with_fallback(
                primary_provider=decision.provider, **llm_kwargs
            )
        )
    return account(create_llm_with_error_handling(decision.provider, **llm_kwargs))


# --- Anthropic prompt caching -------------------------------------------------
#
# ``langchain_anthropic`` ships an official ``AnthropicPromptCachingMiddleware``
# for ``langchain.agents.create_agent``. The specialists run on create_agent,
# but the supervisor, reflector and planner make plain ``.ainvoke()`` calls
# that take no middleware, and whether a prefix is worth a write depends on
# whether a later call re-sends it (``cached_system_message``). One hand-written
# tagger therefore serves every call, using the same rule as the middleware: tag the
# last content block of a static system prompt, and the last tool in a tool
# list, with Anthropic's ``cache_control`` marker. Anthropic caches everything
# up to and including a tagged block, so a single trailing marker is enough to
# cover an entire (unchanging) system prompt or tool catalog. Sub-minimum
# prompts silently skip caching (no error, no extra cost), so it's always safe
# to tag a block whether or not it will actually reach the cacheable minimum.
#
# Those two spans are static. The third — the conversation — is not, and is
# the one that dominates a ReAct loop's bill; `cache_conversation_prefix`
# below moves a marker to the tail of the transcript before each call.


def _prompt_cache_enabled() -> bool:
    return os.getenv("ANTHROPIC_PROMPT_CACHE_ENABLED", "true").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def prompt_cache_ttl() -> str:
    """The cache lifetime the router asks Anthropic for.

    Defaults to 5m, and the default is load-bearing. Anthropic charges 1.25x
    the base input rate to write a 5m entry and 2x for a 1h one, while a read
    costs the same either way (0.1x, less on the 5.5 models and Fable), so a
    longer TTL buys nothing but a more expensive
    write unless entries actually survive to be read an hour later. Nothing
    here does: a ReAct loop rewrites its prefix every few seconds.

    Measured on three turns of a specialist loop (see DECISIONS.md): 1h cost
    $0.167 against $0.134 for the same calls with no caching at all, while 5m
    cost $0.115. The long TTL was a net loss.

    Public because it is also a *pricing* input — ``model_accounting`` has to
    know which TTL was requested to price a cache write correctly.
    """
    ttl = os.getenv("ANTHROPIC_PROMPT_CACHE_TTL", "5m").strip().lower()
    return ttl if ttl in ("5m", "1h") else "5m"


def cache_control_marker() -> Optional[Dict[str, str]]:
    """The ``cache_control`` value to tag a static block with, or ``None`` when
    prompt caching is disabled (``ANTHROPIC_PROMPT_CACHE_ENABLED=false``)."""
    if not _prompt_cache_enabled():
        return None
    return {"type": "ephemeral", "ttl": prompt_cache_ttl()}


def cached_system_message(content: str, *, resent: bool = True):
    """Build a ``SystemMessage`` whose content is tagged for Anthropic prompt
    caching. Only worth calling with prompt text that is identical across
    calls (a static instruction block) — dynamic, per-incident content should
    stay out of the tagged block or the cache will never hit.

    ``resent`` says whether a call with this prefix can follow within the TTL.
    A write costs 1.25x the input rate and a read 0.1x, so a breakpoint pays
    only when it is read in more than about one call in four. A prefix no call
    re-sends only adds the write premium: in the 2026-12-18 dry run, Opus's
    one-shot structured calls wrote 6329, 1181 and 1220 tokens and read none.
    """
    from langchain_core.messages import SystemMessage

    marker = cache_control_marker() if resent else None
    if not marker or not content:
        return SystemMessage(content=content)
    return SystemMessage(content=[{"type": "text", "text": content, "cache_control": marker}])


def cached_tools(tools: List) -> List:
    """Return ``tools`` with the last entry tagged for Anthropic prompt
    caching, so the whole tool-definition block (sent as one contiguous
    span) is cached alongside the system prompt. No-op if caching is
    disabled, the list is empty, or the last entry isn't a ``BaseTool``."""
    marker = cache_control_marker()
    if not marker or not tools:
        return tools
    from langchain_core.tools import BaseTool

    last = tools[-1]
    if not isinstance(last, BaseTool):
        return tools
    new_extras = {**(getattr(last, "extras", None) or {}), "cache_control": marker}
    return [*tools[:-1], last.model_copy(update={"extras": new_extras})]


def _has_cache_marker(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("cache_control") for block in content
    )


def _content_with_marker(content: Any, marker: Dict[str, str]) -> Optional[List[Any]]:
    """``content`` with its last non-empty text block tagged, or ``None`` when
    it holds nothing cacheable.

    Anthropic rejects an empty text block, so a tool-calling ``AIMessage`` with
    no prose (content ``""``, everything in ``tool_calls``) is not a place a
    marker can go — the caller walks past it to an earlier message.
    """
    if isinstance(content, str):
        if not content.strip():
            return None
        return [{"type": "text", "text": content, "cache_control": marker}]
    if isinstance(content, list):
        for index in range(len(content) - 1, -1, -1):
            block = content[index]
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and str(block.get("text") or "").strip()
            ):
                tagged = {**block, "cache_control": marker}
                return [*content[:index], tagged, *content[index + 1 :]]
    return None


def cache_conversation_prefix(messages: List[Any]) -> List[Any]:
    """Return ``messages`` with a cache breakpoint at the end of the transcript.

    ``cached_system_message`` and ``cached_tools`` cover the two *static* spans
    of a request. Neither covers the conversation, and in a ReAct loop that is
    where the tokens actually are: every iteration re-sends the whole
    transcript, so an N-turn investigation pays for its own history N times at
    the full input rate — quadratic growth in turn count.

    Anthropic caches everything up to and including a tagged block and matches
    the longest cached prefix of an incoming request, so moving one marker to
    the tail before each call turns the previous turns into a cache read (10%
    of the input rate) and leaves only the newest increment at full price.

    Caching changes billing and latency, never sampling: the model is sent
    byte-identical tokens either way.

    Tagging exactly one block keeps a request to three breakpoints (system
    prompt, tool catalog, transcript), inside Anthropic's limit of four.
    """
    marker = cache_control_marker()
    if not marker or not messages:
        return messages
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        content = getattr(message, "content", None)
        if _has_cache_marker(content):
            # A marker already covers this prefix — the static system message,
            # most likely. Adding a second one behind it would buy nothing and
            # spend a breakpoint.
            return messages
        tagged = _content_with_marker(content, marker)
        if tagged is None:
            continue
        try:
            updated = message.model_copy(update={"content": tagged})
        except Exception:  # pragma: no cover - defensive
            logger.debug("prompt-cache tagging skipped", exc_info=True)
            return messages
        return [*messages[:index], updated, *messages[index + 1 :]]
    return messages

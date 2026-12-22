"""Resolve a cluster's effective runtime context — the single source of truth
for per-cluster overrides.

Only auth/org is platform-wide; everything a client brings (LLM brain, scope,
integration credentials) resolves per-cluster here. A bound cluster that
hasn't set an override gets ``None``, not a silently-substituted platform
default — ``authorize_llm``/``resolve_authorized_llm`` then fail closed with a
clear error. The ``LLM_PROVIDER``/``LLM_MODEL``/``LLM_BASE_URL``/``LLM_API_KEY``
env vars only apply when there is no cluster at all (local development /
self-hosted single-tenant mode, i.e. ``cluster is None``).
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, Optional, Tuple

from .tenant_url import UnsafeTenantURLError, check_tenant_url

SUPPORTED_LLM_PROVIDERS = frozenset({"anthropic"})


class UnauthorizedLLMConfigError(ValueError):
    """Raised when a cluster LLM setting is outside the operator allowlist."""


def _attr(cluster: Any, name: str) -> Optional[str]:
    val = getattr(cluster, name, None) if cluster is not None else None
    return val if (val is not None and str(val).strip() != "") else None


def allowed_llm_providers() -> frozenset[str]:
    """Operator allowlist; empty env keeps the built-in supported set."""
    raw = os.getenv("ALLOWED_LLM_PROVIDERS", "").strip()
    if not raw:
        return SUPPORTED_LLM_PROVIDERS
    allowed = frozenset(part.strip().lower() for part in raw.split(",") if part.strip())
    return allowed or SUPPORTED_LLM_PROVIDERS


def allowed_llm_models() -> Optional[frozenset[str]]:
    """Operator model allowlist; empty env means no model restriction."""
    raw = os.getenv("ALLOWED_LLM_MODELS", "").strip()
    if not raw:
        return None
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def llm_run_budget() -> Optional[float]:
    """Optional remaining USD/credits budget for LLM construction.

    When set to ``0`` or negative, authorization fails closed. Unset means
    unmetered at the cluster-resolution boundary (per-call budgets still apply
    via the model router ``RequestContext``).
    """
    raw = os.getenv("LLM_RUN_BUDGET", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise UnauthorizedLLMConfigError(
            f"LLM_RUN_BUDGET must be numeric, got {raw!r}"
        ) from exc


def model_endpoint(base_url: Optional[str], api_key: Optional[str]) -> Optional[str]:
    """The API root model calls go to, or None for Anthropic's own.

    Refuses an address Sentinel will not call, and an endpoint without a key of
    its own: every client falls back to ``ANTHROPIC_API_KEY`` when given none,
    which would send the deployment's key to a host the tenant chose. A
    trailing ``/v1`` is dropped because the clients add it themselves.
    """
    if not base_url or not str(base_url).strip():
        return None
    try:
        checked = check_tenant_url(str(base_url), "LLM base URL")
    except UnsafeTenantURLError as exc:
        raise UnauthorizedLLMConfigError(str(exc)) from exc
    if not api_key or not str(api_key).strip():
        raise UnauthorizedLLMConfigError(
            "This LLM base URL has no API key of its own. Save the key for that "
            "address: Sentinel does not send this server's key to it."
        )
    return checked.removesuffix("/v1").rstrip("/")


def resolve_llm(cluster: Any) -> Dict[str, Optional[str]]:
    """Per-cluster LLM brain.

    Every field prefers the cluster override; all four only fall back to the
    platform env when there is no cluster bound at all (``cluster is None`` —
    local development / self-hosted single-tenant mode). A real cluster that
    hasn't set ``llm_provider`` gets ``provider=None`` here, not a silently
    substituted default — callers must fail closed on that instead.

    A cluster with dynamic routing on has no static model: the router picks
    one per task. A model left in the row (saved before routing was switched
    on) is ignored rather than passed on, because the router would otherwise
    take it as the anchor for every tier.
    """
    use_env_fallbacks = cluster is None
    routed = getattr(cluster, "llm_router_enabled", False) is True
    provider = _attr(cluster, "llm_provider") or (
        os.getenv("LLM_PROVIDER", "anthropic") if use_env_fallbacks else None
    )
    return {
        "provider": provider.strip().lower() if provider else None,
        "model": None
        if routed
        else (
            _attr(cluster, "llm_model")
            or (os.getenv("LLM_MODEL") if use_env_fallbacks else None)
        ),
        "base_url": _attr(cluster, "llm_base_url")
        or (os.getenv("LLM_BASE_URL") if use_env_fallbacks else None),
        "api_key": _attr(cluster, "llm_api_key")
        or (os.getenv("LLM_API_KEY") if use_env_fallbacks else None),
    }


def authorize_llm(
    provider: Optional[str],
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """Fail closed when provider/model/budget are outside operator policy."""
    resolved_provider = (provider or "").strip().lower()
    if not resolved_provider:
        raise UnauthorizedLLMConfigError(
            "No LLM provider configured for this cluster. Set one explicitly "
            "in cluster Settings (or LLM_PROVIDER for local/self-hosted mode "
            "with no bound cluster) — there is no silent platform default."
        )
    if resolved_provider not in SUPPORTED_LLM_PROVIDERS:
        raise UnauthorizedLLMConfigError(
            f"Unsupported LLM provider {resolved_provider!r}; "
            f"supported: {sorted(SUPPORTED_LLM_PROVIDERS)}"
        )
    allowed_providers = allowed_llm_providers()
    if resolved_provider not in allowed_providers:
        raise UnauthorizedLLMConfigError(
            f"LLM provider {resolved_provider!r} is not in ALLOWED_LLM_PROVIDERS"
        )

    resolved_model = model.strip() if model and str(model).strip() else None
    model_allowlist = allowed_llm_models()
    if (
        resolved_model
        and model_allowlist is not None
        and resolved_model not in model_allowlist
    ):
        raise UnauthorizedLLMConfigError(
            f"LLM model {resolved_model!r} is not in ALLOWED_LLM_MODELS"
        )

    budget = llm_run_budget()
    if budget is not None and budget <= 0:
        raise UnauthorizedLLMConfigError(
            "LLM_RUN_BUDGET exhausted; refusing LLM configuration"
        )

    model_endpoint(base_url, api_key)

    return {
        "provider": resolved_provider,
        "model": resolved_model,
        "base_url": base_url.strip() if base_url and str(base_url).strip() else None,
        "api_key": api_key.strip() if api_key and str(api_key).strip() else None,
    }


def resolve_authorized_llm(cluster: Any) -> Dict[str, Optional[str]]:
    """Resolve then authorize the effective LLM brain for a cluster."""
    resolved = resolve_llm(cluster)
    return authorize_llm(
        resolved["provider"],
        model=resolved["model"],
        base_url=resolved["base_url"],
        api_key=resolved["api_key"],
    )


def bind_cluster_llm(source: Any) -> Tuple[Any, Any, Any]:
    """Route this task's model calls with a cluster's saved key, model and URL.

    ``source`` is a cluster row or an ``ExecutionContext``. The values travel
    in context variables (never in the checkpointed state), so an entry point
    that does not bind them silently uses the deployment's own key, default
    model and endpoint instead. Bind all three together: a key bound without
    its URL would be sent to the wrong host. Returns tokens for
    ``reset_cluster_llm``.
    """
    from .model_router import bind_anchor_model, bind_api_key, bind_base_url

    credentials = getattr(source, "credentials", None)
    if credentials is not None:
        api_key, model = credentials.get("llm_api_key"), source.llm_model
        base_url = source.llm_base_url
    else:
        resolved = resolve_llm(source)
        api_key, model = resolved["api_key"], resolved["model"]
        base_url = resolved["base_url"]
    return bind_api_key(api_key), bind_anchor_model(model), bind_base_url(base_url)


def reset_cluster_llm(tokens: Tuple[Any, Any, Any]) -> None:
    from .model_router import reset_anchor_model, reset_api_key, reset_base_url

    key_token, model_token, url_token = tokens
    reset_base_url(url_token)
    reset_anchor_model(model_token)
    reset_api_key(key_token)


@contextmanager
def cluster_llm(source: Any) -> Iterator[None]:
    """``bind_cluster_llm`` for the length of a block."""
    tokens = bind_cluster_llm(source)
    try:
        yield
    finally:
        reset_cluster_llm(tokens)


def llm_manifest(values: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    """Trace/UI-facing LLM fields with no secrets."""
    provider = values.get("provider") or values.get("llm_provider")
    model = values.get("model") or values.get("llm_model") or values.get("model_id")
    base_url = values.get("base_url") or values.get("llm_base_url")
    return {
        "provider": str(provider).strip().lower() if provider else None,
        "model": str(model).strip() if model else None,
        "base_url": str(base_url).strip() if base_url else None,
    }


def resolve_namespace(cluster: Any) -> Optional[str]:
    """The cluster's namespace scope, or None for whole-cluster (infra) scope."""
    return _attr(cluster, "namespace")

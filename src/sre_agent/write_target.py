"""Refuse a write whose real target is not the one saved on the cluster.

The executor and github-exec servers write with the deployment's own
credentials: one Kubernetes API server and one repository per deployment. The
read tools follow the cluster's saved ones. When the two differ, Sentinel would
investigate one system and change another, so the write is refused.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional, Tuple
from urllib.parse import urlsplit

from .execution_context import ExecutionContext
from .executor import EXECUTOR_TOOL_MAP, GITHUB_EXEC_TOOL_MAP

# The API server the deployment's executor writes to, as the operator names it.
K8S_WRITE_TARGET_ENV = "EXECUTOR_K8S_API_SERVER"
# The repository github-exec writes to; the edge stack reads the same variable.
GITHUB_WRITE_TARGET_ENV = "GITHUB_REPO"

_GITHUB_ACTIONS = frozenset(GITHUB_EXEC_TOOL_MAP) | {"code_fix"}


def _server(value: str) -> Any:
    """An API server address as (scheme, host, port), or its text if unusable."""
    text = value.strip()
    try:
        url = urlsplit(text if "://" in text else f"https://{text}")
        default = 80 if url.scheme == "http" else 443
        return url.scheme, url.hostname, url.port or default
    except ValueError:
        return text


def _repo(value: str) -> str:
    return value.strip().casefold()


def write_target_mismatch(
    action_type: str, context: Optional[ExecutionContext]
) -> Optional[str]:
    """Why this kind of write would land somewhere else, or None.

    Nothing saved means the cluster uses the deployment's target for reads as
    well. A saved target the deployment has not named is refused: it cannot be
    shown to be the same one.
    """
    kind = str(action_type or "").lower()
    if kind in EXECUTOR_TOOL_MAP:
        field, env, label, normal = (
            "k8s_api_server", K8S_WRITE_TARGET_ENV, "Kubernetes API server", _server,
        )
    elif kind in _GITHUB_ACTIONS:
        field, env, label, normal = (
            "github_repo", GITHUB_WRITE_TARGET_ENV, "GitHub repository", _repo,
        )
    else:
        return None
    credentials = getattr(context, "credentials", None) or {}
    saved = str(credentials.get(field) or "").strip()
    if not saved:
        return None
    deployed = os.getenv(env, "").strip()
    if deployed and normal(saved) == normal(deployed):
        return None
    return (
        f"this cluster's saved {label} is '{saved}', but this deployment writes to "
        f"'{deployed or 'an unnamed target'}' ({env})"
    )


def saved_target_policy(
    context: Optional[ExecutionContext],
) -> Callable[[Any, str, float], Tuple[bool, str]]:
    """The plan-time policy: the person reading the plan sees such a write blocked."""

    def evaluate(action: Any, environment: str, risk_score: float) -> Tuple[bool, str]:
        from .policy_engine import evaluate_action

        mismatch = write_target_mismatch(getattr(action, "action_type", ""), context)
        if mismatch:
            return False, mismatch
        return evaluate_action(action, environment, risk_score)

    return evaluate

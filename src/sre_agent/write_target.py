"""Refuse a write the cluster has not saved the credentials for.

Reads and writes both use what is saved on the cluster, so they act on the same
system. A cluster missing its write credentials is told what to save, before
anyone is asked to approve a plan that could not run.

A plan is also bound to the server or repository it was made for: saving a
different one afterwards must not redirect a write someone already approved.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Tuple

from .execution_context import ExecutionContext
from .executor import EXECUTOR_TOOL_MAP, GITHUB_EXEC_TOOL_MAP

_GITHUB_ACTIONS = frozenset(GITHUB_EXEC_TOOL_MAP) | {"code_fix"}

_KUBERNETES = {
    "k8s_api_server": "Kubernetes API server address",
    "k8s_token": "Kubernetes token",
}
_GITHUB = {"github_repo": "GitHub repository", "github_token": "GitHub token"}


def missing_write_credentials(
    action_type: str, context: Optional[ExecutionContext]
) -> Optional[str]:
    """Why this kind of write cannot run on this cluster, or None."""
    kind = str(action_type or "").lower()
    if kind in EXECUTOR_TOOL_MAP:
        needed = _KUBERNETES
    elif kind in _GITHUB_ACTIONS:
        needed = _GITHUB
    else:
        return None
    credentials = getattr(context, "credentials", None) or {}
    missing = [
        label
        for name, label in needed.items()
        if not str(credentials.get(name) or "").strip()
    ]
    if not missing:
        return None
    return (
        f"No {' or '.join(missing)} is saved for this cluster. "
        "Save it in the cluster's settings."
    )


def saved_write_target(
    action_type: str, context: Optional[ExecutionContext]
) -> Optional[str]:
    """The Kubernetes server or GitHub repository this kind of write goes to."""
    kind = str(action_type or "").lower()
    if kind in EXECUTOR_TOOL_MAP:
        name = "k8s_api_server"
    elif kind in _GITHUB_ACTIONS:
        name = "github_repo"
    else:
        return None
    credentials = getattr(context, "credentials", None) or {}
    return str(credentials.get(name) or "").strip().rstrip("/") or None


def bind_write_targets(report: Any, context: Optional[ExecutionContext]) -> None:
    """Record on each planned action where it would write.

    The approval hash covers the action reports, so it covers this too.
    """
    for action in report.action_reports:
        target = saved_write_target(action.get("action_type", ""), context)
        if target:
            action["write_target"] = target


def changed_write_target(
    planned: Any, action_type: str, context: Optional[ExecutionContext]
) -> Optional[str]:
    """Why a plan made for ``planned`` must not be written now, or None."""
    planned = str(planned or "").strip().rstrip("/")
    current = saved_write_target(action_type, context)
    if not planned or planned == current:
        return None
    return (
        f"This was planned for {planned}, but the cluster now has "
        f"{current or 'nothing'} saved. Nothing was written."
    )


def saved_target_policy(
    context: Optional[ExecutionContext],
) -> Callable[[Any, str, float], Tuple[bool, str]]:
    """The plan-time policy: the person reading the plan sees such a write blocked."""

    def evaluate(action: Any, environment: str, risk_score: float) -> Tuple[bool, str]:
        from .policy_engine import evaluate_action

        missing = missing_write_credentials(getattr(action, "action_type", ""), context)
        if missing:
            return False, missing
        return evaluate_action(action, environment, risk_score)

    return evaluate

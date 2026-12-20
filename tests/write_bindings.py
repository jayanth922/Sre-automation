"""Plans as the graph hands them to the act phase: every write bound.

`write_preconditions.bind_preconditions` runs between planning and approval,
so in production the act phase, the gateway and the executor never see an
unbound restart, scale, config patch or pod recreation. Tests of those layers
that are about something else (policy, idempotency, routing) build their
writes bound, through here; tests of binding itself drive the real binder
(tests/test_write_preconditions.py).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from sre_agent.executor import executor_tool_for_action, live_resource_name, write_target
from sre_agent.rollback_binding import _get, _replace
from sre_agent.write_preconditions import (
    _KIND_BY_TOOL,
    POD,
    PRECONDITION_KEY,
    REPLICAS,
    TEMPLATE,
    bound_precondition,
)

TEMPLATE_HASH = "5d8f7c9b4"
POD_UID = "7c9e6679-7425-40de-944b-e07fc1f90ae7"


class _View:
    def __init__(self, action_type: str, parameters: Dict[str, Any]):
        self.action_type = action_type
        self.parameters = parameters


def bound(
    action_type: str,
    target: str,
    parameters: Optional[Dict[str, Any]] = None,
    *,
    namespace: str = "demo-app",
    service: str = "",
    expected_replicas: int = 2,
) -> Dict[str, Any]:
    """``parameters`` with the precondition the binder would record.

    ``service`` is the alert's service label, which prose targets fall back
    to (``executor.write_target``). Unchanged when the write binds
    nothing (a read, a notification, a config change with no surface a tool
    can change) or is already bound.
    """
    params = dict(parameters or {})
    tool = executor_tool_for_action(_View(action_type, params))
    kind = _KIND_BY_TOOL.get(str(tool))
    if kind is None or bound_precondition(tool, params) is not None:
        return params
    params["namespace"] = str(params.get("namespace") or namespace)
    # A pod recreation keeps the pod it names (`addresses_pod`).
    name = live_resource_name(target) if kind == POD else write_target(target, service)
    if kind == TEMPLATE:
        binding: Dict[str, Any] = {
            "deployment": name,
            "namespace": params["namespace"],
            "expected_template_hash": TEMPLATE_HASH,
            "expected_revision": 3,
            "expected_images": {name: f"registry.example/{name}:1.4.2"},
        }
    elif kind == REPLICAS:
        binding = {
            "deployment": name,
            "namespace": params["namespace"],
            "expected_replicas": expected_replicas,
        }
    else:
        assert kind == POD
        binding = {
            "pod": name,
            "namespace": params["namespace"],
            "expected_uid": POD_UID,
            "owner": {
                "kind": "ReplicaSet",
                "name": f"{live_resource_name(service or target)}-{TEMPLATE_HASH}",
            },
        }
    params[PRECONDITION_KEY] = binding
    return params


def bind_action(action: Any, **kwargs: Any) -> Any:
    """A copy of ``action`` (dataclass, pydantic model or dict) bound."""
    params = bound(
        str(_get(action, "action_type", "")).lower(),
        str(_get(action, "target", "")),
        _get(action, "parameters", None),
        **kwargs,
    )
    return _replace(action, parameters=params)


def bind_plan(plan: Any, **kwargs: Any) -> Any:
    """A copy of ``plan`` with every write bound, as `bind_preconditions` leaves it."""
    if plan is None:
        return None
    actions = [bind_action(a, **kwargs) for a in _get(plan, "actions", []) or []]
    return _replace(plan, actions=actions)

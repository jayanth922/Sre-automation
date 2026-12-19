#!/usr/bin/env python3
"""Bind every planned cluster write to the state its approver saw.

A rollback names the template it restores and the one it replaces
(``rollback_binding``). The executor's other writes used to run
unconditionally, against whatever the cluster had become by the time an
approver said yes:

- a restart approved against one template restarted whatever had been
  deployed since;
- a scale approved from 3 replicas overrode the 5 an autoscaler had set;
- an env or limit change landed on a template nobody had reviewed;
- a pod recreation deleted whichever pod held the name, including a
  StatefulSet's newer incarnation.

So after planning, this reads from the executor what each write would change
and records it in the action's parameters (``parameters.precondition``): the
pod-template-hash for a template write (restart, resource limits, env vars),
the replica count a scale starts from, and the UID of the pod to recreate. The
approval request shows it and the approval hash covers it. At execution the
executor re-reads and writes only while it still holds, with a compare-and-swap
(``executor_real/preconditions.py``). Otherwise it writes nothing and reports
state drift, which escalates.

A write this cannot bind is left unbound, with the reason, and the act report
blocks it as a missing capability, as for an unbound rollback.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .rollback_binding import (
    TEMPLATE_HASH_RE,
    UNBOUND_REASON_KEY,
    _get,
    _replace,
)

logger = logging.getLogger(__name__)

PRECONDITION_KEY = "precondition"

# What each executor tool is bound to. A rollback is not here: it carries two
# templates and binds in `rollback_binding`.
TEMPLATE = "template"
REPLICAS = "replicas"
POD = "pod"
_KIND_BY_TOOL = {
    "restart_deployment": TEMPLATE,
    "patch_resource_limits": TEMPLATE,
    "patch_deployment_env": TEMPLATE,
    "scale_deployment": REPLICAS,
    "recreate_pod": POD,
}

# Writes that change a deployment's pod template. One earlier in the same plan
# moves the deployment off the template a later one is bound to.
_TEMPLATE_WRITES = frozenset({"restart", "rollback", "patch", "config_change"})

# The apiserver assigns every object an RFC 4122 UID (mirrors the guardrail).
UID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def binds(tool_name: Optional[str]) -> bool:
    """Whether a write through this executor tool needs a precondition."""
    return tool_name in _KIND_BY_TOOL


def addresses_pod(action: Any) -> bool:
    """A pod recreation is dispatched against the pod it names; every other
    write against the alert's service, whatever text the planner wrote."""
    from .executor import executor_tool_for_action

    return _KIND_BY_TOOL.get(str(executor_tool_for_action(action) or "")) == POD


def _owned_by(owner: Dict[str, Any], pod_template_hash: Any, service: str) -> bool:
    # A Deployment's pods belong to its ReplicaSet `<deployment>-<pod-template-hash>`;
    # a StatefulSet's or DaemonSet's to it directly. Exact names, never a prefix:
    # "checkout-" also starts "checkout-db".
    name = str(owner.get("name") or "")
    if owner.get("kind") == "ReplicaSet":
        return bool(pod_template_hash) and name == f"{service}-{pod_template_hash}"
    return name == service


def _text(binding: Dict[str, Any], key: str) -> bool:
    return isinstance(binding.get(key), str) and bool(binding[key].strip())


def bound_precondition(tool_name: Optional[str], parameters: Any) -> Optional[Dict[str, Any]]:
    """The action's precondition, or None when it has none it can run on."""
    kind = _KIND_BY_TOOL.get(str(tool_name or ""))
    if kind is None or not isinstance(parameters, dict):
        return None
    binding = parameters.get(PRECONDITION_KEY)
    if not isinstance(binding, dict) or not _text(binding, "namespace"):
        return None
    if kind == TEMPLATE:
        expected = binding.get("expected_template_hash")
        ok = _text(binding, "deployment") and isinstance(expected, str) and bool(
            TEMPLATE_HASH_RE.match(expected)
        )
    elif kind == REPLICAS:
        expected = binding.get("expected_replicas")
        ok = (
            _text(binding, "deployment")
            and isinstance(expected, int)
            and not isinstance(expected, bool)
            and expected >= 0
        )
    else:
        uid = binding.get("expected_uid")
        ok = _text(binding, "pod") and isinstance(uid, str) and bool(UID_RE.match(uid))
    return binding if ok else None


def unbound_reason(parameters: Any) -> str:
    """Why this write has no precondition, as recorded when binding was tried."""
    binding = parameters.get(PRECONDITION_KEY) if isinstance(parameters, dict) else None
    reason = binding.get(UNBOUND_REASON_KEY) if isinstance(binding, dict) else None
    return str(reason or "it was never bound to the state it would change")


def precondition_args(tool_name: Optional[str], parameters: Any) -> Dict[str, Any]:
    """The executor tool arguments that carry the precondition."""
    binding = bound_precondition(tool_name, parameters)
    if binding is None:
        return {}
    kind = _KIND_BY_TOOL[str(tool_name)]
    if kind == TEMPLATE:
        return {"expected_template_hash": binding["expected_template_hash"]}
    if kind == REPLICAS:
        return {"expected_replicas": binding["expected_replicas"]}
    return {"expected_uid": binding["expected_uid"]}


def scope_mismatch(action: Any) -> str:
    """Why a bound write would act on an object other than the one it was bound
    to, or "" when it would not. The binding names an object; the dispatch
    addresses ``target`` in ``parameters.namespace``; they must agree."""
    from .executor import executor_tool_for_action, live_resource_name

    tool = executor_tool_for_action(action)
    params = _get(action, "parameters", {}) or {}
    binding = bound_precondition(tool, params)
    if binding is None:
        return ""
    kind = _KIND_BY_TOOL[str(tool)]
    noun = "pod" if kind == POD else "deployment"
    bound_name = binding["pod"] if kind == POD else binding["deployment"]
    name = live_resource_name(_get(action, "target", ""))
    namespace = str(params.get("namespace") or "").strip()
    if bound_name == name and binding["namespace"] == namespace:
        return ""
    return (
        f"The {_get(action, 'action_type', 'write')} was bound to {noun}/{bound_name} in "
        f"'{binding['namespace']}', not {noun}/{name} in '{namespace}'"
    )


def _payload(response: Any) -> Optional[Dict[str, Any]]:
    from .executor import _structured_payload

    return _structured_payload(response)


async def _read(
    tool_caller: Callable[[str, Dict[str, Any]], Any],
    tool: str,
    name: str,
    namespace: str,
) -> Tuple[Optional[Dict[str, Any]], str]:
    try:
        response = await tool_caller(tool, {"name": name, "namespace": namespace})
    except Exception as exc:
        return None, f"the executor's {tool} read failed: {exc}"
    payload = _payload(response)
    if not payload or str(payload.get("status") or "").upper() != "OK":
        detail = json.dumps(payload, sort_keys=True, default=str) if payload else str(response)
        return None, f"the executor's {tool} read did not succeed: {detail[:300]}"
    return payload, ""


def _container(config: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    return next(
        (
            c
            for c in config.get("containers") or []
            if isinstance(c, dict) and c.get("container") == name
        ),
        None,
    )


async def bind_preconditions(
    state: Any,
    context: Any = None,
    *,
    tool_caller: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
) -> Dict[str, Any]:
    """Bind every executor write in the plan, or record why it could not be.

    Returns the graph update: a new ``remediation_plan`` whose writes carry
    ``parameters.precondition``, and ``metadata.write_preconditions`` with the
    read each one was bound from. Any precondition the planner wrote itself is
    replaced: the expected state comes from the cluster, never from the model.
    """
    from .executor import (
        _find_env_map,
        _find_resource_field,
        build_executor_tool_caller,
        executor_tool_for_action,
        live_resource_name,
    )

    plan = _get(state, "remediation_plan")
    actions = list(_get(plan, "actions", []) or [])
    tools = [executor_tool_for_action(a) for a in actions]
    if not any(binds(tool) for tool in tools):
        return {}

    metadata = dict(_get(state, "metadata", {}) or {})
    # The act phase dispatches every cluster write against the alert's service
    # label, not the planner's display text: bind the object it will address.
    labels = _get(_get(state, "alert_context"), "labels", {}) or {}
    canonical = str(_get(labels, "service") or _get(labels, "app") or "").strip()

    def resource(action: Any) -> str:
        if addresses_pod(action):
            return live_resource_name(_get(action, "target", ""))
        return live_resource_name(canonical or _get(action, "target", ""))

    def namespace_of(action: Any) -> str:
        params = _get(action, "parameters", {}) or {}
        return str(
            (params.get("namespace") if isinstance(params, dict) else None)
            or metadata.get("cluster_namespace")
            or getattr(context, "namespace", None)
            or ""
        ).strip()

    def action_type(action: Any) -> str:
        return str(_get(action, "action_type", "")).lower()

    def identity(action: Any) -> str:
        # The mutation as the act phase dedups it once bound: an exact repeat
        # binds identically below and is dropped there, not refused here.
        params = dict(_get(action, "parameters", {}) or {})
        params.pop(PRECONDITION_KEY, None)
        params["namespace"] = namespace_of(action)
        return json.dumps(
            [action_type(action), resource(action), params], sort_keys=True, default=str
        )

    caller_error = ""
    if tool_caller is None:
        try:
            tool_caller = await build_executor_tool_caller(context)
        except Exception as exc:
            caller_error = f"the executor could not be reached to read the cluster: {exc}"

    reads: Dict[Tuple[str, str, str], Tuple[Optional[Dict[str, Any]], str]] = {}
    read_at: Dict[Tuple[str, str], str] = {}

    async def read(tool: str, name: str, namespace: str) -> Tuple[Optional[Dict[str, Any]], str]:
        # One plan may hold several writes to one object; read it once, so
        # every write bound from that read records the same observation.
        key = (tool, name, namespace)
        if key not in reads:
            read_at.setdefault((name, namespace), datetime.now(timezone.utc).isoformat())
            reads[key] = await _read(tool_caller, tool, name, namespace)
        return reads[key]

    evidence: List[Dict[str, Any]] = []
    new_actions: List[Any] = []
    for index, (action, tool) in enumerate(zip(actions, tools)):
        if not binds(tool):
            new_actions.append(action)
            continue
        kind = _KIND_BY_TOOL[str(tool)]
        params = dict(_get(action, "parameters", {}) or {})
        params.pop(PRECONDITION_KEY, None)
        name = resource(action)
        namespace = namespace_of(action)
        record: Dict[str, Any] = {
            "action_index": index,
            "tool": tool,
            "pod" if kind == POD else "deployment": name,
            "namespace": namespace,
        }
        binding: Optional[Dict[str, Any]] = None
        why = ""

        def changes_first(a: Any, t: Optional[str]) -> bool:
            if t is None or resource(a) != name or identity(a) == identity(action):
                return False
            if kind == TEMPLATE:
                return action_type(a) in _TEMPLATE_WRITES
            return kind == REPLICAS and t == "scale_deployment"

        earlier = next(
            (
                action_type(a)
                for a, t in zip(actions[:index], tools[:index])
                if changes_first(a, t)
            ),
            None,
        )

        if not name:
            why = f"the {action_type(action)} names no {'pod' if kind == POD else 'deployment'}"
        elif not namespace:
            why = "no namespace is known for it"
        elif earlier:
            changes = "template" if kind == TEMPLATE else "replica count"
            why = (
                f"an earlier action in this plan ({earlier}) changes deployment/{name}'s "
                f"{changes} first, so the state this {action_type(action)} would be "
                "bound to will be gone when it runs; plan it on its own"
            )
        elif caller_error:
            why = caller_error
        elif kind == TEMPLATE:
            rollout, why = await read("get_rollout_state", name, namespace)
            config: Optional[Dict[str, Any]] = None
            if rollout is not None and tool != "restart_deployment":
                config, why = await read("get_deployment_config", name, namespace)
            if rollout is not None and not why:
                record["rollout_state"] = rollout
                current_hash = rollout.get("current_template_hash")
                if rollout.get("paused"):
                    why = "the deployment's rollout is paused; a template change would not roll out"
                elif not (isinstance(current_hash, str) and TEMPLATE_HASH_RE.match(current_hash)):
                    why = (
                        "the deployment's template matches no ReplicaSet yet (a rollout "
                        "is still being created), so there is no settled template to bind to"
                    )
                else:
                    binding = {
                        "deployment": name,
                        "namespace": namespace,
                        "expected_template_hash": current_hash,
                        "expected_revision": rollout.get("current_revision"),
                        "expected_images": dict(rollout.get("current_images") or {}),
                        "observed_at": read_at.get((name, namespace)),
                    }
            if binding is not None and config is not None:
                container_name = str(params.get("container") or name)
                container = _container(config, container_name)
                if container is None:
                    binding, why = None, (
                        f"deployment/{name} has no container '{container_name}' "
                        f"(it runs {[c.get('container') for c in config.get('containers') or []]})"
                    )
                elif tool == "patch_resource_limits":
                    limits = dict(container.get("limits") or {})
                    binding["container"] = container_name
                    binding["prior_limits"] = {
                        key: limits.get(key)
                        for key in ("memory", "cpu")
                        if _find_resource_field(params, key)
                    }
                else:
                    desired = _find_env_map(params)
                    indirected = sorted(set(container.get("indirected_env") or []) & set(desired))
                    if indirected:
                        # The executor refuses these too; say so before approval.
                        binding, why = None, (
                            f"{indirected} in container '{container_name}' come from a "
                            "ConfigMap or Secret, and a literal must not replace the reference"
                        )
                    else:
                        current_env = dict(container.get("env") or {})
                        binding["container"] = container_name
                        binding["prior_env"] = {key: current_env.get(key) for key in desired}
        elif kind == REPLICAS:
            config, why = await read("get_deployment_config", name, namespace)
            if config is not None:
                replicas = config.get("replicas")
                record["replicas"] = replicas
                if isinstance(replicas, int) and not isinstance(replicas, bool) and replicas >= 0:
                    binding = {
                        "deployment": name,
                        "namespace": namespace,
                        "expected_replicas": replicas,
                        "observed_at": read_at.get((name, namespace)),
                    }
                else:
                    why = f"deployment/{name} reported no replica count ({replicas!r})"
        else:
            pod, why = await read("get_pod_state", name, namespace)
            if pod is not None:
                record["pod_state"] = pod
                owner = pod.get("owner") if isinstance(pod.get("owner"), dict) else None
                uid = pod.get("uid")
                if not (isinstance(uid, str) and UID_RE.match(uid)):
                    why = f"pod/{name} reported no UID ({uid!r})"
                elif owner is None:
                    # Deleting a pod nothing owns does not recreate it: it is gone.
                    why = (
                        f"pod/{name} has no controller to recreate it, so deleting it "
                        "would remove it, not recreate it"
                    )
                elif canonical and not _owned_by(
                    owner, pod.get("pod_template_hash"), live_resource_name(canonical)
                ):
                    # The pod name is the planner's; the alert scopes the write.
                    why = (
                        f"pod/{name} belongs to {owner.get('kind')}/{owner.get('name')}, "
                        f"not to the alerted service '{live_resource_name(canonical)}'"
                    )
                else:
                    binding = {
                        "pod": name,
                        "namespace": namespace,
                        "expected_uid": uid,
                        "owner": {"kind": owner.get("kind"), "name": owner.get("name")},
                        "phase": pod.get("phase"),
                        "node": pod.get("node"),
                        "observed_at": read_at.get((name, namespace)),
                    }

        if binding is not None:
            params[PRECONDITION_KEY] = binding
            # The binding names a namespace, and the gateway holds the action
            # to it; pin it here so the two cannot disagree later.
            params["namespace"] = namespace
            record["bound"] = True
            logger.info("Write %d (%s) bound: %s", index, tool, binding)
        else:
            params[PRECONDITION_KEY] = {UNBOUND_REASON_KEY: why}
            record.update(bound=False, reason=why)
            logger.warning("Write %d (%s) left unbound: %s", index, tool, why)
        evidence.append(record)
        new_actions.append(_replace(action, parameters=params))

    metadata["write_preconditions"] = evidence
    return {"remediation_plan": _replace(plan, actions=new_actions), "metadata": metadata}

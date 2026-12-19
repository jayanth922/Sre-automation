"""Preconditions for the executor's other writes, without a Kubernetes client.

A rollback was the first write bound to the state its approver saw
(``rollout.py``). The others used to write unconditionally: a restart approved
against one template restarted whatever had been deployed since, a scale
approved at 3 replicas overrode the autoscaler's 5, and an env or limit change
landed on a template nobody had reviewed. Each now carries what the agent read
before approval, and writes only while that still holds:

- A template write (restart, resource limits, env) names the deployment's
  pod-template-hash. It is refused once the template has changed, and its JSON
  patch tests ``resourceVersion``, so nothing can slip in between the read and
  the write.
- A scale names the replica count it scales from. Its patch tests
  ``/spec/replicas`` itself, so status churn never forces a retry.
- A pod recreation names the pod's UID, sent as the delete's own precondition
  (in ``server.py``; nothing here).

A write whose end state already holds needs no write, and says so. This module
decides, from the apiserver's raw JSON, whether to apply, report "already
there" or refuse as drift, and builds the patch. ``server.py`` does the I/O.
"""

import copy
from typing import Any, Dict, List, Optional, Tuple

import rollout

ALREADY_AT_TARGET = rollout.ALREADY_AT_TARGET
APPLY = rollout.APPLY
DRIFT = rollout.DRIFT
PAUSED = rollout.PAUSED


def _spec(obj: Dict[str, Any]) -> Dict[str, Any]:
    return (obj or {}).get("spec") or {}


def _pointer(token: str) -> str:
    """One RFC 6901 path segment: an annotation key contains '/'."""
    return token.replace("~", "~0").replace("/", "~1")


def _resource_version_test(deployment: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "op": "test",
        "path": "/metadata/resourceVersion",
        "value": rollout._meta(deployment).get("resourceVersion"),
    }


def current_template_hash(
    deployment: Dict[str, Any], replica_sets: List[Dict[str, Any]]
) -> Optional[str]:
    live = rollout.current_replica_set(deployment, replica_sets)
    return rollout._template_hash(live) if live else None


def classify_template_write(
    deployment: Dict[str, Any],
    replica_sets: List[Dict[str, Any]],
    expected_template_hash: str,
) -> Tuple[str, str]:
    """May a write that changes the pod template run on the deployment as it is?

    Only on the template it was approved against. A paused rollout is refused
    too: the template would change and nothing would roll out.
    """
    if _spec(deployment).get("paused"):
        return PAUSED, "the deployment's rollout is paused; a template change would not roll out"
    live_hash = current_template_hash(deployment, replica_sets)
    if live_hash == expected_template_hash:
        return APPLY, f"on the expected template {expected_template_hash}"
    seen = f"template {live_hash}" if live_hash else "a template no ReplicaSet matches yet"
    return DRIFT, f"expected template {expected_template_hash} but the deployment is on {seen}"


def restart_patch(deployment: Dict[str, Any], restarted_at: str) -> List[Dict[str, Any]]:
    """What ``kubectl rollout restart`` writes, as a compare-and-swap."""
    metadata = rollout._template(deployment).get("metadata") or {}
    if isinstance(metadata.get("annotations"), dict):
        write = {
            "op": "add",
            "path": "/spec/template/metadata/annotations/"
            + _pointer(rollout.RESTARTED_AT_ANNOTATION),
            "value": restarted_at,
        }
    else:
        write = {
            "op": "add",
            "path": "/spec/template/metadata/annotations",
            "value": {rollout.RESTARTED_AT_ANNOTATION: restarted_at},
        }
    return [_resource_version_test(deployment), write]


def container_index(deployment: Dict[str, Any], container: str) -> Optional[int]:
    containers = _spec(rollout._template(deployment)).get("containers") or []
    for index, spec in enumerate(containers):
        if spec.get("name") == container:
            return index
    return None


def _container(deployment: Dict[str, Any], index: int) -> Dict[str, Any]:
    return _spec(rollout._template(deployment))["containers"][index]


def current_limits(deployment: Dict[str, Any], index: int) -> Dict[str, str]:
    resources = _container(deployment, index).get("resources") or {}
    return {str(k): str(v) for k, v in (resources.get("limits") or {}).items()}


def limits_at_target(deployment: Dict[str, Any], index: int, limits: Dict[str, str]) -> bool:
    live = current_limits(deployment, index)
    return all(live.get(key) == str(value) for key, value in limits.items())


def limits_patch(
    deployment: Dict[str, Any], index: int, limits: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Set the named limits, keep every other resource field, as a CAS."""
    resources = copy.deepcopy(_container(deployment, index).get("resources") or {})
    resources["limits"] = {**(resources.get("limits") or {}), **limits}
    return [
        _resource_version_test(deployment),
        {
            "op": "add",
            "path": f"/spec/template/spec/containers/{index}/resources",
            "value": resources,
        },
    ]


def container_config(spec: Dict[str, Any]) -> Dict[str, Any]:
    """One container's runtime configuration, as ``get_deployment_config`` reports it.

    An env entry sourced from a ConfigMap or Secret has no literal value: it is
    null in ``env`` and named in ``indirected_env``, so "not set" and "set by
    reference" stay distinct for whoever binds a write to this read.
    """
    resources = spec.get("resources") or {}
    env = [entry for entry in spec.get("env") or [] if isinstance(entry, dict)]
    return {
        "container": spec.get("name"),
        "image": spec.get("image"),
        "env": {str(entry.get("name")): entry.get("value") for entry in env},
        "indirected_env": sorted(str(entry.get("name")) for entry in env if "valueFrom" in entry),
        "limits": {str(k): str(v) for k, v in (resources.get("limits") or {}).items()},
        "requests": {str(k): str(v) for k, v in (resources.get("requests") or {}).items()},
    }


def containers(deployment: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        spec
        for spec in _spec(rollout._template(deployment)).get("containers") or []
        if isinstance(spec, dict)
    ]


def env_by_name(deployment: Dict[str, Any], index: int) -> Dict[str, Dict[str, Any]]:
    return {
        str(entry.get("name")): entry
        for entry in _container(deployment, index).get("env") or []
        if isinstance(entry, dict)
    }


def indirected_env(
    deployment: Dict[str, Any], index: int, desired: Dict[str, Optional[str]]
) -> List[str]:
    """Keys sourced from a ConfigMap or Secret, which a literal must not replace."""
    current = env_by_name(deployment, index)
    return sorted(k for k in desired if k in current and "valueFrom" in current[k])


def prior_env(
    deployment: Dict[str, Any], index: int, desired: Dict[str, Optional[str]]
) -> Dict[str, Optional[str]]:
    """The exact values being overwritten; an absent key is null, not ""."""
    current = env_by_name(deployment, index)
    return {k: (current[k].get("value") if k in current else None) for k in desired}


def env_at_target(
    deployment: Dict[str, Any], index: int, desired: Dict[str, Optional[str]]
) -> bool:
    current = env_by_name(deployment, index)
    return all(
        key in current
        and "valueFrom" not in current[key]
        and current[key].get("value") == value
        for key, value in desired.items()
    )


def env_patch(
    deployment: Dict[str, Any], index: int, desired: Dict[str, Optional[str]]
) -> List[Dict[str, Any]]:
    """Upsert into the container's env list, as a CAS.

    A strategic-merge patch on ``env`` replaces the whole list, so patching one
    variable would delete the rest. This writes the full list back, with every
    other entry (``valueFrom`` ones included) copied verbatim from the read.
    """
    merged = copy.deepcopy(_container(deployment, index).get("env") or [])
    position = {str(entry.get("name")): i for i, entry in enumerate(merged)}
    for key, value in desired.items():
        entry = {"name": key, "value": value}
        if key in position:
            merged[position[key]] = entry
        else:
            merged.append(entry)
    return [
        _resource_version_test(deployment),
        {"op": "add", "path": f"/spec/template/spec/containers/{index}/env", "value": merged},
    ]


def desired_replicas(deployment: Dict[str, Any]) -> int:
    # The apiserver defaults an omitted replicas to 1 before storing it.
    value = _spec(deployment).get("replicas")
    return 1 if value is None else int(value)


def classify_scale(
    deployment: Dict[str, Any], expected_replicas: int, replicas: int
) -> Tuple[str, str]:
    current = desired_replicas(deployment)
    if current == replicas:
        return ALREADY_AT_TARGET, f"already at {replicas} replicas"
    if current == expected_replicas:
        return APPLY, f"at the expected {expected_replicas} replicas"
    return DRIFT, f"expected {expected_replicas} replicas but the deployment asks for {current}"


def scale_patch(expected_replicas: int, replicas: int) -> List[Dict[str, Any]]:
    """Scale only from the approved count: the ``test`` is on the field itself."""
    return [
        {"op": "test", "path": "/spec/replicas", "value": int(expected_replicas)},
        {"op": "replace", "path": "/spec/replicas", "value": int(replicas)},
    ]


def pod_state(pod: Dict[str, Any]) -> Dict[str, Any]:
    """The identity a recreation is bound to, and what an approver needs to see."""
    meta = rollout._meta(pod)
    status = (pod or {}).get("status") or {}
    owner = next(
        (ref for ref in meta.get("ownerReferences") or [] if ref.get("controller")), None
    )
    statuses = status.get("containerStatuses") or []
    return {
        "pod": meta.get("name"),
        "namespace": meta.get("namespace"),
        "uid": meta.get("uid"),
        "phase": status.get("phase"),
        "node": _spec(pod).get("nodeName"),
        "owner": {"kind": owner.get("kind"), "name": owner.get("name")} if owner else None,
        # With the owner, ties a Deployment's pod to it: the owning ReplicaSet
        # is named `<deployment>-<pod-template-hash>`.
        "pod_template_hash": (meta.get("labels") or {}).get(rollout.POD_TEMPLATE_HASH_LABEL),
        "deleting": bool(meta.get("deletionTimestamp")),
        "ready": bool(statuses) and all(s.get("ready") for s in statuses),
        "restarts": sum(int(s.get("restartCount") or 0) for s in statuses),
    }

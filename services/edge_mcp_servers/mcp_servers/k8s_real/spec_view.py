#!/usr/bin/env python3
"""Rendering a container's declared configuration for an investigating agent.

Split out of ``server.py`` (and dependency-free, like the Executor server's
``guardrails.py``) because this is the point where cluster configuration
becomes LLM prompt text and, from there, a Slack message. What it redacts is a
security boundary, so it is unit-tested directly rather than only through a
live cluster.
"""

import re
from typing import Any, Dict, List, Optional

# Env var names whose *value* must never leave the cluster. The investigating
# agent sends whatever a tool returns to an LLM and, from there, into the Slack
# war room — so a deployment read is a data-exfiltration path unless the values
# a workload keeps inline (an API key someone pasted into the Deployment rather
# than referencing a Secret) are stripped here, at the source.
SECRETISH_ENV_NAME = re.compile(
    r"SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|APIKEY|API_KEY|ACCESS_KEY|"
    r"SESSION_KEY|SALT|SIGNING|_DSN$|_AUTH$|_KEY$",
    re.IGNORECASE,
)

REDACTED = "<redacted>"


def value_source(var: Any) -> Optional[str]:
    """Where an env var without a literal value comes from, as a short label.

    Reported rather than resolved: naming the Secret is diagnostic ("this is
    wired to the wrong secret"), reading it would not be.
    """
    value_from = getattr(var, "value_from", None)
    if not value_from:
        return None
    secret_ref = getattr(value_from, "secret_key_ref", None)
    if secret_ref:
        return f"secret:{secret_ref.name}/{secret_ref.key}"
    config_ref = getattr(value_from, "config_map_key_ref", None)
    if config_ref:
        return f"configMap:{config_ref.name}/{config_ref.key}"
    field_ref = getattr(value_from, "field_ref", None)
    if field_ref:
        return f"field:{field_ref.field_path}"
    resource_ref = getattr(value_from, "resource_field_ref", None)
    if resource_ref:
        return f"resource:{resource_ref.resource}"
    return "unknown"


def format_container_spec(spec: Any) -> Dict[str, Any]:
    """One container's declared configuration: image, env, resources.

    This is the half of a Deployment that ``list_deployments`` and
    ``get_deployment_status`` both omit — they report replica arithmetic, which
    answers "is it running" but never "what is it running". A misconfigured env
    var or a bad image tag is invisible to an investigation that can only see
    the former.
    """
    env: Dict[str, Optional[str]] = {}
    env_sources: Dict[str, str] = {}
    redacted: List[str] = []
    for var in (getattr(spec, "env", None) or []):
        source = value_source(var)
        if source:
            env_sources[var.name] = source
        value = getattr(var, "value", None)
        if value is None:
            # Distinguishable from "absent": the name is present with a null
            # value, and env_sources says where the value comes from.
            env[var.name] = None
            continue
        if SECRETISH_ENV_NAME.search(var.name):
            env[var.name] = REDACTED
            redacted.append(var.name)
        else:
            env[var.name] = value

    resources = getattr(spec, "resources", None)
    entry: Dict[str, Any] = {
        "container": spec.name,
        "image": getattr(spec, "image", None),
        "image_pull_policy": getattr(spec, "image_pull_policy", None),
        "env": env,
        "limits": dict(getattr(resources, "limits", None) or {}) if resources else {},
        "requests": dict(getattr(resources, "requests", None) or {}) if resources else {},
    }
    if env_sources:
        entry["env_sources"] = env_sources
    if redacted:
        entry["env_redacted"] = redacted

    # envFrom pulls in a whole ConfigMap/Secret; none of its keys appear in
    # `env`, so a spec that looks bare here may not be. Say so rather than let
    # the agent conclude the container has no configuration.
    env_from: List[str] = []
    for ref in (getattr(spec, "env_from", None) or []):
        config_ref = getattr(ref, "config_map_ref", None)
        secret_ref = getattr(ref, "secret_ref", None)
        if config_ref:
            env_from.append(f"configMap:{config_ref.name}")
        elif secret_ref:
            env_from.append(f"secret:{secret_ref.name}")
    if env_from:
        entry["env_from"] = env_from
    return entry


# --------------------------------------------------------------------------
# Rollout history
# --------------------------------------------------------------------------

REVISION_ANNOTATION = "deployment.kubernetes.io/revision"
CHANGE_CAUSE_ANNOTATION = "kubernetes.io/change-cause"
TEMPLATE_HASH_LABEL = "pod-template-hash"


def _revision(replica_set: Any) -> Optional[int]:
    annotations = getattr(replica_set.metadata, "annotations", None) or {}
    try:
        return int(annotations.get(REVISION_ANNOTATION))
    except (TypeError, ValueError):
        return None


def _owned_by(replica_set: Any, deployment: Any) -> bool:
    """True only for a ReplicaSet this Deployment controls.

    A label selector alone is not ownership: two Deployments whose selectors
    overlap would each read the other's history as their own.
    """
    uid = getattr(deployment.metadata, "uid", None)
    for ref in getattr(replica_set.metadata, "owner_references", None) or []:
        if getattr(ref, "kind", None) != "Deployment" or not getattr(ref, "controller", None):
            continue
        if uid and getattr(ref, "uid", None):
            if ref.uid == uid:
                return True
        elif getattr(ref, "name", None) == deployment.metadata.name:
            return True
    return False


def _shown_env_value(name: str, value: Optional[str], source: Optional[str]) -> Optional[str]:
    if source:
        return f"<from {source}>"
    if value is not None and SECRETISH_ENV_NAME.search(name):
        return REDACTED
    return value


def _raw_env(spec: Any) -> Dict[str, Any]:
    """Each env var's identity for comparison: literal value or its source."""
    env: Dict[str, Any] = {}
    for var in getattr(spec, "env", None) or []:
        env[var.name] = (getattr(var, "value", None), value_source(var))
    return env


def _resources(spec: Any) -> Dict[str, Dict[str, Any]]:
    resources = getattr(spec, "resources", None)
    return {
        "limits": dict(getattr(resources, "limits", None) or {}) if resources else {},
        "requests": dict(getattr(resources, "requests", None) or {}) if resources else {},
    }


def container_changes(previous: List[Any], current: List[Any]) -> List[Dict[str, Any]]:
    """What a rollout changed in each container, values redacted as in a spec read.

    Compared on the raw values, shown redacted: a credential-named inline value
    that changed is reported as changed without either value leaving the cluster.
    """
    before = {spec.name: spec for spec in previous or []}
    after = {spec.name: spec for spec in current or []}
    changes: List[Dict[str, Any]] = []
    for name in sorted(set(before) | set(after)):
        if name not in before:
            changes.append({"container": name, "added": True, "image": getattr(after[name], "image", None)})
            continue
        if name not in after:
            changes.append({"container": name, "removed": True})
            continue
        old, new = before[name], after[name]
        entry: Dict[str, Any] = {"container": name}
        if getattr(old, "image", None) != getattr(new, "image", None):
            entry["image"] = {"from": getattr(old, "image", None), "to": getattr(new, "image", None)}
        old_env, new_env = _raw_env(old), _raw_env(new)
        added = {
            key: _shown_env_value(key, *new_env[key])
            for key in sorted(set(new_env) - set(old_env))
        }
        removed = sorted(set(old_env) - set(new_env))
        changed = {
            key: {
                "from": _shown_env_value(key, *old_env[key]),
                "to": _shown_env_value(key, *new_env[key]),
            }
            for key in sorted(set(old_env) & set(new_env))
            if old_env[key] != new_env[key]
        }
        if added:
            entry["env_added"] = added
        if removed:
            entry["env_removed"] = removed
        if changed:
            entry["env_changed"] = changed
        old_res, new_res = _resources(old), _resources(new)
        for kind in ("limits", "requests"):
            if old_res[kind] != new_res[kind]:
                entry[kind] = {"from": old_res[kind], "to": new_res[kind]}
        if len(entry) > 1:
            changes.append(entry)
    return changes


def format_rollout_history(
    deployment: Any, replica_sets: List[Any], limit: int = 5
) -> Dict[str, Any]:
    """A Deployment's retained revisions, newest first, each with what it changed.

    This is the read that answers "what did the last rollout change, and what
    would a rollback restore": the current pod template alone (get_deployment_spec)
    cannot say whether a suspicious value is new or was always there.
    """
    annotations = getattr(deployment.metadata, "annotations", None) or {}
    current_revision = annotations.get(REVISION_ANNOTATION)
    owned = [rs for rs in replica_sets or [] if _owned_by(rs, deployment)]
    ordered = sorted(
        (rs for rs in owned if _revision(rs) is not None), key=_revision
    )
    unnumbered = len(owned) - len(ordered)

    revisions: List[Dict[str, Any]] = []
    for index, rs in enumerate(ordered):
        containers = list(rs.spec.template.spec.containers or [])
        labels = getattr(rs.metadata, "labels", None) or {}
        rs_annotations = getattr(rs.metadata, "annotations", None) or {}
        status = getattr(rs, "status", None)
        entry: Dict[str, Any] = {
            "revision": _revision(rs),
            "current": str(_revision(rs)) == str(current_revision),
            "replica_set": rs.metadata.name,
            "pod_template_hash": labels.get(TEMPLATE_HASH_LABEL),
            "created": getattr(rs.metadata, "creation_timestamp", None),
            "replicas": getattr(status, "replicas", None) or 0,
            "ready_replicas": getattr(status, "ready_replicas", None) or 0,
            "images": {spec.name: getattr(spec, "image", None) for spec in containers},
        }
        cause = rs_annotations.get(CHANGE_CAUSE_ANNOTATION)
        if cause:
            entry["change_cause"] = cause
        if index == 0:
            entry["changes_from_previous"] = None
            entry["previous_note"] = "oldest retained revision: nothing to compare with"
        else:
            previous = list(ordered[index - 1].spec.template.spec.containers or [])
            entry["changes_from_previous"] = container_changes(previous, containers)
            entry["previous_revision"] = _revision(ordered[index - 1])
        revisions.append(entry)

    revisions.reverse()
    shown = revisions[: max(1, int(limit))]
    name = deployment.metadata.name
    namespace = deployment.metadata.namespace
    result: Dict[str, Any] = {
        "name": name,
        "namespace": namespace,
        "current_revision": current_revision,
        "revisions_retained": len(revisions),
        "revisions": shown,
        "kubectl_equivalent": f"kubectl rollout history deployment/{name} -n {namespace}",
        "scope": {
            "shows": (
                "the DECLARED pod template of each ReplicaSet this deployment still "
                "retains, and what changed between consecutive revisions. An empty "
                "changes_from_previous means the templates' images, env and "
                "resources match; it is evidence the rollout changed none of them."
            ),
            "does_not_show": (
                "revisions already pruned by revisionHistoryLimit, values resolved "
                "from ConfigMaps or Secrets (reported by source), or the running "
                "process's effective configuration."
            ),
            "renumbering": (
                "A rollback does not restore an old revision number: the restored "
                "ReplicaSet takes the next one. Name a rollback target by "
                "pod_template_hash, not by revision."
            ),
        },
    }
    if unnumbered:
        result["unnumbered_replica_sets"] = unnumbered
    if not revisions:
        result["note"] = "no retained ReplicaSet with a revision belongs to this deployment"
    return result


# --------------------------------------------------------------------------
# Restarts
# --------------------------------------------------------------------------


def format_restarts(status: Any) -> Dict[str, Any]:
    """A container's restart count with when and why it last stopped.

    A bare count cannot tell a crash now from a node reboot yesterday: on
    2026-12-20 a count of 2 cost an incident a second investigation round that
    this field of the same response would have answered. The termination
    message is left out, as it is free text written by the workload.
    """
    running = getattr(getattr(status, "state", None), "running", None)
    ended = getattr(getattr(status, "last_state", None), "terminated", None)
    return {
        "restart_count": status.restart_count,
        "running_since": _iso(getattr(running, "started_at", None)),
        "last_termination": (
            {
                "finished_at": _iso(ended.finished_at),
                "exit_code": ended.exit_code,
                "reason": ended.reason,
            }
            if ended
            else None
        ),
    }


def _iso(moment: Any) -> Optional[str]:
    return moment.isoformat() if moment else None


# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------

# The API server names a ReplicaSet's pod by cutting "<replicaset>-" to this
# many characters and adding five random ones.
_GENERATED_NAME_BASE = 58
_POD_SUFFIX = re.compile(r"[a-z0-9]{5}")


def owned_replica_set_names(deployment: Any, replica_sets: List[Any]) -> List[str]:
    """Names of the ReplicaSets this Deployment controls."""
    return sorted(rs.metadata.name for rs in replica_sets or [] if _owned_by(rs, deployment))


def _is_pod_of(pod_name: str, replica_set: str) -> bool:
    """Matched by generated name, since an evicted pod's events outlive the pod."""
    base = f"{replica_set}-"[:_GENERATED_NAME_BASE]
    return pod_name.startswith(base) and bool(_POD_SUFFIX.fullmatch(pod_name[len(base) :]))


def _concerns(event: Dict[str, Any], name: str, replica_sets: List[str]) -> bool:
    involved = event["involved_object"]
    involved_name = involved["name"] or ""
    if involved_name == name:
        return True
    if involved["kind"] == "ReplicaSet":
        return involved_name in replica_sets
    if involved["kind"] == "Pod":
        return any(_is_pod_of(involved_name, rs) for rs in replica_sets)
    return False


def _events_covered(
    name: Optional[str], replica_sets: Optional[List[str]], lookup_error: Optional[str]
) -> str:
    if not name:
        return "events on every object in the namespace"
    if lookup_error:
        return (
            f"ONLY events on objects named exactly {name}. Whether {name} is a "
            f"Deployment could not be read ({lookup_error}), so events on its pods "
            "may exist and be missing here."
        )
    if replica_sets is None:
        return (
            f"ONLY events on objects named exactly {name}, which is not a "
            "Deployment in this namespace. If it is not a pod either, events on "
            "its pods are NOT included: ask again with a pod's name."
        )
    if not replica_sets:
        return f"events on the Deployment {name}, which owns no ReplicaSets and so no pods"
    return (
        f"events on objects named {name}, on the ReplicaSets that Deployment owns "
        f"({', '.join(replica_sets)}), and on the pods those created, including "
        "pods that are gone"
    )


def select_events(
    events: List[Dict[str, Any]],
    name: Optional[str],
    limit: int,
    *,
    replica_sets: Optional[List[str]] = None,
    lookup_error: Optional[str] = None,
) -> Dict[str, Any]:
    """The events about ``name``, newest first, and what that search covered.

    Kubernetes records a probe failure, an image-pull error or an eviction
    against the pod, never the Deployment. Matching a Deployment's name exactly
    therefore returned its scaling events alone, and three graded runs reported
    "no probe failures" from a search that could not have shown one.

    ``replica_sets`` is None when ``name`` is not a Deployment.
    """
    matched = [
        event for event in events if not name or _concerns(event, name, replica_sets or [])
    ]
    matched.sort(
        key=lambda event: event["last_timestamp"] or event["first_timestamp"] or "",
        reverse=True,
    )
    shown = matched[:limit]
    result: Dict[str, Any] = {
        "count": len(shown),
        "matched": len(matched),
        "truncated": len(shown) < len(matched),
        "scope": {
            "covers": _events_covered(name, replica_sets, lookup_error),
            "absence": (
                "The cluster deletes old events (after one hour by default), so an "
                "event missing here is not retained now; that does not prove it "
                "never happened. An OOM kill shows as a container restart, not "
                "reliably as an event."
            ),
        },
    }
    if result["truncated"]:
        result["partial_result"] = (
            f"PARTIAL: only the newest {len(shown)} of {len(matched)} matching events. "
            "An event missing here may be among the older ones left out."
        )
    # Last: the agent's context budget elides the middle of a long result, which
    # must cost it events, never the statement of what was searched.
    result["events"] = shown
    return result

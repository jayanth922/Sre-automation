#!/usr/bin/env python3
"""
Executor MCP Server — the ACT phase's hands (Phase 1).

This is the WRITE counterpart to the read-only k8s_real server. It exposes a
narrow, allow-listed set of remediation tools that mutate the target cluster:
restart, scale, patch resource limits, patch deployment env, recreate pod, and
rollback. It is the boundary where the agent's decisions finally become real
`kubectl`-equivalent operations.

One tool here reads rather than writes — ``get_deployment_config``. It lives on
this server, not on k8s_real, because it is the diagnostic half of
``patch_deployment_env``: a plan inspects what a config value currently is
through the same connection that would change it, and inspection stays modelled
as the read it is instead of borrowing a mutation's approval requirements.

Safety model (defense in depth):
- Every tool defaults to ``dry_run=True``. Dry-run maps to the Kubernetes API's
  server-side dry-run (``dryRun=All``) — the apiserver validates the change but
  persists nothing — so even a "dry run" is a real, honest validation.
- Every tool passes through ``guardrails.guardrail_check`` first: action
  allow-list, namespace allow-list, and a scale-to-0 floor. These are operator-
  owned env vars, independent of the LLM.
- Every write names the state it was approved against (a pod-template-hash, a
  replica count, a pod UID) and runs only while that state holds: it re-reads,
  decides, and writes with a compare-and-swap (``preconditions.py``,
  ``rollout.py``). Otherwise it is refused as state drift.
- The server should be granted least-privilege RBAC (patch on Deployments in
  the demo namespace only) — see README.

Returns JSON strings (matching the other edge servers), each including the
``kubectl`` equivalent for transparency and audit.
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from kubernetes import client, config
from kubernetes.client.rest import ApiException
from mcp.server.fastmcp import FastMCP

import preconditions
import rollout
from guardrails import allowed_namespaces, guardrail_check

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

k8s_client = None


def _initialize_client() -> None:
    """Initialize the Kubernetes client (mirrors k8s_real's connection logic)."""
    global k8s_client

    api_server_host = os.getenv("KUBERNETES_API_SERVER_HOST")
    kubeconfig_path = os.getenv("KUBECONFIG") or os.path.expanduser("~/.kube/config")

    if api_server_host and os.path.exists(kubeconfig_path):
        import yaml

        logger.info(f"🔧 Patching kubeconfig to use host: {api_server_host}")
        with open(kubeconfig_path, "r") as f:
            config_data = yaml.safe_load(f)
        for cluster in config_data.get("clusters", []):
            server_url = cluster.get("cluster", {}).get("server", "")
            if "127.0.0.1" in server_url or "localhost" in server_url:
                cluster["cluster"]["server"] = server_url.replace(
                    "127.0.0.1", api_server_host
                ).replace("localhost", api_server_host)
        patched = "/tmp/kubeconfig_patched"
        with open(patched, "w") as f:
            yaml.dump(config_data, f)
        config.load_kube_config(config_file=patched)
        cfg = client.Configuration.get_default_copy()
        cfg.verify_ssl = False
        cfg.assert_hostname = False
        client.Configuration.set_default(cfg)
    else:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config(config_file=kubeconfig_path)

    k8s_client = client.ApiClient()
    logger.info("✅ Executor Kubernetes client initialized")


def _apps_api() -> Optional[client.AppsV1Api]:
    global k8s_client
    if k8s_client is None:
        try:
            _initialize_client()
        except Exception as e:
            logger.error(f"❌ Failed to initialize Kubernetes client: {e}")
            return None
    return client.AppsV1Api(k8s_client)


def _core_api() -> Optional[client.CoreV1Api]:
    global k8s_client
    if k8s_client is None:
        try:
            _initialize_client()
        except Exception as e:
            logger.error(f"❌ Failed to initialize Kubernetes client: {e}")
            return None
    return client.CoreV1Api(k8s_client)


def _refused(action: str, namespace: str, reason: str) -> str:
    return json.dumps(
        {"tool": action, "namespace": namespace, "status": "REFUSED", "reason": reason},
        separators=(",", ":"),
    )


def _dry_run_kwarg(dry_run: bool) -> dict:
    # Kubernetes server-side dry-run validates without persisting.
    return {"dry_run": "All"} if dry_run else {}


def _dump(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"))


# A write that lost a race re-reads and re-decides; after this many losses the
# deployment is changing faster than a precondition can be checked.
_WRITE_ATTEMPTS = 3

# A verdict that is neither a write nor drift: the request cannot apply to this
# deployment at all (no such container, an env var owned by a ConfigMap).
_UNSATISFIABLE = "UNSATISFIABLE"


async def _bound_write(api, name: str, namespace: str, dry_run: bool, base: dict, decide) -> str:
    """Write to a deployment only while the state it was approved against holds.

    Each attempt re-reads the deployment and its ReplicaSets, and
    ``decide(deployment, replica_sets)`` returns ``(verdict, why, patch, extra)``.
    ALREADY_AT_TARGET writes nothing and says so. APPLY sends ``patch``, a JSON
    patch whose ``test`` makes it a compare-and-swap. Anything else is state
    drift and is refused. A failed ``test`` (422) or a conflict (409) means the
    object moved after the read, so the next attempt decides again on the new
    object. A 422 on an object that did not move was no lost race: the write
    itself is invalid, and is reported as the error it is.
    """
    rejected = None
    try:
        for _ in range(_WRITE_ATTEMPTS):
            deployment, replica_sets = await _read_rollout(api, name, namespace)
            version = rollout._meta(deployment).get("resourceVersion")
            if rejected is not None and rejected[0] == version:
                raise rejected[1]
            verdict, why, patch, extra = decide(deployment, replica_sets)
            if verdict == _UNSATISFIABLE:
                return _refused(base["tool"], namespace, why)
            if verdict == rollout.ALREADY_AT_TARGET:
                return _dump({**base, **extra, "status": "ALREADY_AT_TARGET", "applied": False,
                              "mutated": False, "detail": why})
            if verdict != rollout.APPLY:
                return _dump({
                    **base, **extra, "status": "STATE_DRIFT", "applied": False,
                    "refusal_code": "state_drift", "drift": verdict, "reason": why,
                    "current_template_hash": preconditions.current_template_hash(
                        deployment, replica_sets
                    ),
                    "current_replicas": preconditions.desired_replicas(deployment),
                })
            try:
                await asyncio.to_thread(
                    api.patch_namespaced_deployment, name, namespace, patch,
                    **_dry_run_kwarg(dry_run),
                )
            except ApiException as e:
                if e.status in (409, 422):
                    rejected = (version, e)
                    continue
                raise
            return _dump({**base, **extra, "status": "DRY_RUN" if dry_run else "OK",
                          "applied": not dry_run, "detail": why})
        return _dump({**base, "status": "ERROR",
                      "reason": f"the deployment kept changing; gave up after "
                                f"{_WRITE_ATTEMPTS} attempts without writing"})
    except ApiException as e:
        return _dump({**base, "status": "ERROR", "code": e.status, "reason": e.reason})


port = int(os.getenv("HTTP_PORT", "3000"))
host = os.getenv("HOST", "0.0.0.0")
mcp = FastMCP("executor-real-mcp-server", host=host, port=port)


# What the write tools send to the API server, by (verb, API group, resource).
# get_rollout_state lists ReplicaSets, recreate_pod deletes a pod, and every
# deployment write is a patch.
_WRITE_PATH_ACCESS = (
    ("get", "apps", "deployments"),
    ("patch", "apps", "deployments"),
    ("list", "apps", "replicasets"),
    ("get", "", "pods"),
    ("delete", "", "pods"),
)


def _authz_api():
    global k8s_client
    if k8s_client is None:
        try:
            _initialize_client()
        except Exception as e:
            logger.error(f"❌ Failed to initialize Kubernetes client: {e}")
            return None
    return client.AuthorizationV1Api(k8s_client)


def _review_allowed(review) -> bool:
    status = review.get("status") if isinstance(review, dict) else getattr(review, "status", None)
    allowed = status.get("allowed") if isinstance(status, dict) else getattr(status, "allowed", None)
    return allowed is True


async def _namespace_access(api, namespace: str) -> dict:
    """Ask the API server what this service account may do in ``namespace``.

    A SelfSubjectAccessReview answers for the caller's own identity and writes
    nothing, and every authenticated account may create one. A cluster-wide
    list cannot stand in for it: least-privilege RBAC grants namespaced Roles,
    so that list is refused where every real write would succeed.
    """
    access = {}
    for verb, group, resource in _WRITE_PATH_ACCESS:
        body = {
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SelfSubjectAccessReview",
            "spec": {
                "resourceAttributes": {
                    "namespace": namespace,
                    "verb": verb,
                    "group": group,
                    "resource": resource,
                }
            },
        }
        review = await asyncio.to_thread(api.create_self_subject_access_review, body)
        access[f"{verb} {resource}"] = _review_allowed(review)
    return access


@mcp.tool()
async def executor_health(namespace: str = "") -> str:
    """Report executor connectivity and the operator-configured safety envelope.

    Given a namespace, it checks the write path into it: whether the namespace
    is on the allow-list, and which of the calls the write tools make the
    service account is permitted there. It writes nothing.
    """
    namespace = (namespace or "").strip()
    allowed = sorted(allowed_namespaces())
    payload = {"allowed_namespaces": allowed, "min_replicas": int(os.getenv("EXECUTOR_MIN_REPLICAS", "1"))}
    if namespace:
        payload["namespace"] = namespace
        payload["namespace_allowed"] = namespace in allowed
        api = _authz_api()
        if api is None:
            return _dump({**payload, "status": "unhealthy", "detail": "client not initialized"})
        try:
            payload["permissions"] = await _namespace_access(api, namespace)
        except ApiException as e:
            return _dump({**payload, "status": "unhealthy", "detail": f"{e.status} {e.reason}"})
        except Exception as e:
            return _dump({**payload, "status": "unhealthy", "detail": f"{type(e).__name__}: {e}"})
        return _dump({**payload, "status": "healthy", "detail": "connected"})

    api = _apps_api()
    ok = False
    detail = "client not initialized"
    if api:
        try:
            await asyncio.to_thread(api.list_deployment_for_all_namespaces, limit=1)
            ok, detail = True, "connected"
        except Exception as e:
            detail = str(e)
    return _dump({**payload, "status": "healthy" if ok else "unhealthy", "detail": detail})


@mcp.tool()
async def restart_deployment(
    name: str, expected_template_hash: Optional[str] = None,
    namespace: str = "demo-app", dry_run: bool = True,
) -> str:
    """Rolling-restart a deployment, only while it runs ``expected_template_hash``.

    Equivalent to `kubectl rollout restart`, bound to the template the restart
    was approved against: once the deployment has moved to another template (a
    deploy, a rollback, another restart), restarting it is no longer the
    approved action, and it is refused as state drift.
    """
    allowed, reason = guardrail_check(
        "restart", namespace, {"expected_template_hash": expected_template_hash}
    )
    if not allowed:
        return _refused("restart", namespace, reason)

    api = _apps_api()
    if not api:
        return _refused("restart", namespace, "Kubernetes client unavailable")

    now = datetime.now(timezone.utc).isoformat()
    base = {
        "tool": "restart", "name": name, "namespace": namespace, "dry_run": dry_run,
        "expected_template_hash": expected_template_hash, "restartedAt": now,
        "kubectl_equivalent": f"kubectl rollout restart deployment/{name} -n {namespace}",
    }

    def decide(deployment, replica_sets):
        verdict, why = preconditions.classify_template_write(
            deployment, replica_sets, expected_template_hash
        )
        return verdict, why, preconditions.restart_patch(deployment, now), {}

    return await _bound_write(api, name, namespace, dry_run, base, decide)


@mcp.tool()
async def scale_deployment(
    name: str, replicas: int, expected_replicas: Optional[int] = None,
    namespace: str = "demo-app", dry_run: bool = True,
) -> str:
    """Scale a deployment from ``expected_replicas`` to ``replicas``.

    Blocked below the min-replicas floor, and bound to the count it was
    approved to scale from: if an autoscaler or a person has changed it since,
    the scale is refused as drift instead of overriding them. The patch tests
    ``/spec/replicas`` itself, as `kubectl scale --current-replicas` does.
    """
    allowed, reason = guardrail_check(
        "scale", namespace, {"replicas": replicas, "expected_replicas": expected_replicas}
    )
    if not allowed:
        return _refused("scale", namespace, reason)

    api = _apps_api()
    if not api:
        return _refused("scale", namespace, "Kubernetes client unavailable")

    replicas = int(replicas)
    base = {
        "tool": "scale", "name": name, "namespace": namespace, "dry_run": dry_run,
        "replicas": replicas, "expected_replicas": expected_replicas,
        "kubectl_equivalent": (
            f"kubectl scale deployment/{name} --current-replicas={expected_replicas} "
            f"--replicas={replicas} -n {namespace}"
        ),
    }

    def decide(deployment, _replica_sets):
        verdict, why = preconditions.classify_scale(deployment, expected_replicas, replicas)
        return verdict, why, preconditions.scale_patch(expected_replicas, replicas), {}

    return await _bound_write(api, name, namespace, dry_run, base, decide)


@mcp.tool()
async def patch_resource_limits(
    name: str, container: str, memory: Optional[str] = None, cpu: Optional[str] = None,
    expected_template_hash: Optional[str] = None,
    namespace: str = "demo-app", dry_run: bool = True,
) -> str:
    """Patch a container's resource limits (e.g. memory='512Mi', cpu='500m'),
    only while the deployment runs ``expected_template_hash``.

    Every other resource field is kept, and the limits it replaces are
    returned as ``prior_limits``: an exact inverse, not just "roll back".
    """
    allowed, reason = guardrail_check(
        "patch_resource_limits", namespace, {"expected_template_hash": expected_template_hash}
    )
    if not allowed:
        return _refused("patch_resource_limits", namespace, reason)
    if not memory and not cpu:
        return _refused("patch_resource_limits", namespace, "provide at least one of memory/cpu")

    api = _apps_api()
    if not api:
        return _refused("patch_resource_limits", namespace, "Kubernetes client unavailable")

    limits = {}
    if memory:
        limits["memory"] = memory
    if cpu:
        limits["cpu"] = cpu
    base = {
        "tool": "patch_resource_limits", "name": name, "namespace": namespace,
        "container": container, "limits": limits, "dry_run": dry_run,
        "expected_template_hash": expected_template_hash,
        "kubectl_equivalent": (
            f"kubectl set resources deployment/{name} -c {container} "
            f"--limits={','.join(f'{k}={v}' for k, v in limits.items())} -n {namespace}"
        ),
    }

    def decide(deployment, replica_sets):
        index = preconditions.container_index(deployment, container)
        extra = {}
        if index is not None:
            extra = {"prior_limits": preconditions.current_limits(deployment, index)}
            if preconditions.limits_at_target(deployment, index, limits):
                return (rollout.ALREADY_AT_TARGET,
                        f"container '{container}' already has these limits", None, extra)
        verdict, why = preconditions.classify_template_write(
            deployment, replica_sets, expected_template_hash
        )
        if verdict != rollout.APPLY:
            return verdict, why, None, extra
        if index is None:
            return (_UNSATISFIABLE,
                    f"container '{container}' not found in deployment '{name}'", None, extra)
        return verdict, why, preconditions.limits_patch(deployment, index, limits), extra

    return await _bound_write(api, name, namespace, dry_run, base, decide)


@mcp.tool()
async def get_deployment_config(
    name: str, container: Optional[str] = None, namespace: str = "demo-app",
) -> str:
    """Read a deployment's runtime configuration: env vars, resources, image.

    Read-only — the diagnostic counterpart to patch_deployment_env. Exists so a
    plan can inspect what a config value *currently is* before proposing to
    change it, without that inspection being modelled as a mutation and gated
    behind a human approval it does not need.
    """
    allowed, reason = guardrail_check("get_deployment_config", namespace)
    if not allowed:
        return _refused("get_deployment_config", namespace, reason)

    api = _apps_api()
    if not api:
        return _refused("get_deployment_config", namespace, "Kubernetes client unavailable")

    kubectl = f"kubectl get deployment/{name} -n {namespace} -o yaml"
    try:
        response = await asyncio.to_thread(
            api.read_namespaced_deployment, name, namespace, _preload_content=False
        )
    except ApiException as e:
        return json.dumps({"tool": "get_deployment_config", "status": "ERROR",
                           "kubectl_equivalent": kubectl, "code": e.status,
                           "reason": e.reason}, separators=(",", ":"))

    # Raw JSON, as every write reads it: the replica count a scale is bound to
    # and the env a patch is bound to come from the same representation the
    # write later tests against.
    deployment = json.loads(response.data)
    containers = [
        preconditions.container_config(spec)
        for spec in preconditions.containers(deployment)
        if not container or spec.get("name") == container
    ]
    if container and not containers:
        return _refused("get_deployment_config", namespace,
                        f"container '{container}' not found in deployment '{name}'")

    return json.dumps({
        "tool": "get_deployment_config", "name": name, "namespace": namespace,
        "replicas": preconditions.desired_replicas(deployment), "containers": containers,
        "mutated": False, "kubectl_equivalent": kubectl, "status": "OK",
    }, separators=(",", ":"))


@mcp.tool()
async def patch_deployment_env(
    name: str, container: str, env: dict, expected_template_hash: Optional[str] = None,
    namespace: str = "demo-app", dry_run: bool = True,
) -> str:
    """Set environment variables on a deployment's container (runtime config).

    The write counterpart to get_deployment_config, and the tool behind a
    `config_change` that is not a resource-limit change: feature flags,
    fault-injection toggles, log levels, timeouts.

    Two things this deliberately does not do. It does not send a bare env patch
    — a strategic-merge patch on `env` *replaces the whole list*, so patching
    one variable would silently delete every other one; it reads the current
    list and upserts into it instead. And it does not touch Secret- or
    ConfigMap-sourced entries (`valueFrom`): those are owned elsewhere, and
    overwriting one with a literal would quietly detach it from its source.

    Like the other template writes, it runs only while the deployment is on
    ``expected_template_hash``, and returns the exact values it replaced as
    ``prior_env`` (an absent key is null: restoring means removing it).
    """
    allowed, reason = guardrail_check(
        "patch_deployment_env", namespace,
        {"env": env, "expected_template_hash": expected_template_hash},
    )
    if not allowed:
        return _refused("patch_deployment_env", namespace, reason)

    api = _apps_api()
    if not api:
        return _refused("patch_deployment_env", namespace, "Kubernetes client unavailable")

    desired = {str(k): (None if v is None else str(v)) for k, v in env.items()}
    base = {
        "tool": "patch_deployment_env", "name": name, "namespace": namespace,
        "container": container, "env": desired, "dry_run": dry_run,
        "expected_template_hash": expected_template_hash,
        "kubectl_equivalent": (
            f"kubectl set env deployment/{name} -c {container} "
            + " ".join(f"{k}={v}" for k, v in desired.items())
            + f" -n {namespace}"
        ),
    }

    def decide(deployment, replica_sets):
        index = preconditions.container_index(deployment, container)
        extra = {}
        if index is not None:
            extra = {"prior_env": preconditions.prior_env(deployment, index, desired)}
            if preconditions.env_at_target(deployment, index, desired):
                return (rollout.ALREADY_AT_TARGET,
                        f"container '{container}' already has these values", None, extra)
        verdict, why = preconditions.classify_template_write(
            deployment, replica_sets, expected_template_hash
        )
        if verdict != rollout.APPLY:
            return verdict, why, None, extra
        if index is None:
            return (_UNSATISFIABLE,
                    f"container '{container}' not found in deployment '{name}'", None, extra)
        # Refuse rather than silently clobber an indirected value.
        indirected = preconditions.indirected_env(deployment, index, desired)
        if indirected:
            return (_UNSATISFIABLE,
                    f"env var(s) {indirected} are sourced from a ConfigMap/Secret "
                    "(valueFrom); the executor will not overwrite them with a literal",
                    None, extra)
        return verdict, why, preconditions.env_patch(deployment, index, desired), extra

    return await _bound_write(api, name, namespace, dry_run, base, decide)


async def _read_rollout(api: client.AppsV1Api, name: str, namespace: str):
    """The Deployment and its ReplicaSets as the apiserver's raw JSON.

    Raw, not the client's models: the rollback writes a ReplicaSet's template
    back verbatim, and a model round-trip silently drops any field this client
    version does not know.
    """
    dep_resp = await asyncio.to_thread(
        api.read_namespaced_deployment, name, namespace, _preload_content=False
    )
    deployment = json.loads(dep_resp.data)
    rs_resp = await asyncio.to_thread(
        api.list_namespaced_replica_set,
        namespace,
        label_selector=rollout.selector_string(deployment),
        _preload_content=False,
    )
    return deployment, json.loads(rs_resp.data).get("items") or []


@mcp.tool()
async def get_rollout_state(name: str, namespace: str = "demo-app") -> str:
    """Read a deployment's revision history: each ReplicaSet's template hash,
    revision, images, and which one the deployment currently runs.

    Read-only — the evidence a rollback is bound to. A rollback names its
    target by pod-template-hash (revision numbers renumber on every rollback)
    and the template it expects to replace; both come from this read.
    """
    allowed, reason = guardrail_check("get_rollout_state", namespace)
    if not allowed:
        return _refused("get_rollout_state", namespace, reason)

    api = _apps_api()
    if not api:
        return _refused("get_rollout_state", namespace, "Kubernetes client unavailable")

    kubectl = f"kubectl rollout history deployment/{name} -n {namespace}"
    try:
        deployment, replica_sets = await _read_rollout(api, name, namespace)
    except ApiException as e:
        return json.dumps({"tool": "get_rollout_state", "status": "ERROR",
                           "kubectl_equivalent": kubectl, "code": e.status,
                           "reason": e.reason}, separators=(",", ":"))

    return json.dumps({
        "tool": "get_rollout_state", "name": name, "namespace": namespace,
        **rollout.rollout_state(deployment, replica_sets),
        "mutated": False, "kubectl_equivalent": kubectl, "status": "OK",
    }, separators=(",", ":"))


@mcp.tool()
async def rollback_deployment(
    name: str,
    to_template_hash: str,
    expected_template_hash: str,
    namespace: str = "demo-app",
    dry_run: bool = True,
) -> str:
    """Roll a deployment back to the ReplicaSet with ``to_template_hash``,
    only if it is still on ``expected_template_hash``.

    Re-reads the deployment first. Already on the target: nothing is written
    and the result says so. On the expected template: the target's template is
    written back with a compare-and-swap on resourceVersion. Anything else is
    refused as state drift — the deployment is not in the state the rollback
    was approved against. Dry-run validates the write server-side
    (``dryRun=All``) without persisting it.
    """
    allowed, reason = guardrail_check(
        "rollback",
        namespace,
        {"to_template_hash": to_template_hash, "expected_template_hash": expected_template_hash},
    )
    if not allowed:
        return _refused("rollback", namespace, reason)

    api = _apps_api()
    if not api:
        return _refused("rollback", namespace, "Kubernetes client unavailable")

    kubectl = rollout.rollback_command(name, namespace, to_template_hash, expected_template_hash)
    base = {
        "tool": "rollback", "name": name, "namespace": namespace, "dry_run": dry_run,
        "to_template_hash": to_template_hash,
        "expected_template_hash": expected_template_hash,
        "kubectl_equivalent": kubectl,
    }

    def decide(deployment, replica_sets):
        verdict, why = rollout.classify_rollback(
            deployment, replica_sets, to_template_hash, expected_template_hash
        )
        if verdict != rollout.APPLY:
            return verdict, why, None, {}
        target = rollout.find_replica_set(deployment, replica_sets, to_template_hash)
        return (verdict, why, rollout.rollback_patch(deployment, target),
                {"from_template_hash": expected_template_hash})

    return await _bound_write(api, name, namespace, dry_run, base, decide)


@mcp.tool()
async def get_pod_state(name: str, namespace: str = "demo-app") -> str:
    """Read one pod's identity: UID, phase, node, owning controller, readiness.

    Read-only — the evidence a pod recreation is bound to. A pod name is not an
    identity (a StatefulSet reuses names across incarnations); its UID is.
    """
    allowed, reason = guardrail_check("get_pod_state", namespace)
    if not allowed:
        return _refused("get_pod_state", namespace, reason)

    api = _core_api()
    if not api:
        return _refused("get_pod_state", namespace, "Kubernetes client unavailable")

    kubectl = f"kubectl get pod/{name} -n {namespace} -o yaml"
    try:
        response = await asyncio.to_thread(
            api.read_namespaced_pod, name, namespace, _preload_content=False
        )
    except ApiException as e:
        return _dump({"tool": "get_pod_state", "status": "ERROR", "kubectl_equivalent": kubectl,
                      "code": e.status, "reason": e.reason})
    return _dump({
        "tool": "get_pod_state", "name": name, "namespace": namespace,
        **preconditions.pod_state(json.loads(response.data)),
        "mutated": False, "kubectl_equivalent": kubectl, "status": "OK",
    })


@mcp.tool()
async def recreate_pod(
    name: str, expected_uid: Optional[str] = None,
    namespace: str = "demo-app", dry_run: bool = True,
) -> str:
    """Delete a single pod so its controller (ReplicaSet/StatefulSet) recreates it.

    Narrower than ``restart`` (which rolling-restarts an entire deployment): use
    this to clear one stuck/crash-looping pod — e.g. wedged in Terminating, or
    the lone bad replica in an otherwise healthy set — without disturbing its
    siblings. Equivalent to `kubectl delete pod`. Reversible in the same sense
    as a restart: the controller recreates the pod immediately, it does not
    reduce capacity.

    Bound to the pod incarnation it was approved against: ``expected_uid`` goes
    to the apiserver as the delete's own precondition, so it deletes that pod or
    nothing. A pod already gone (404), or a newer incarnation under the same
    name (409), means the approved pod no longer exists: nothing is deleted,
    and the result says so.
    """
    allowed, reason = guardrail_check("recreate_pod", namespace, {"expected_uid": expected_uid})
    if not allowed:
        return _refused("recreate_pod", namespace, reason)

    api = _core_api()
    if not api:
        return _refused("recreate_pod", namespace, "Kubernetes client unavailable")

    base = {
        "tool": "recreate_pod", "name": name, "namespace": namespace, "dry_run": dry_run,
        "expected_uid": expected_uid, "kubectl_equivalent": f"kubectl delete pod/{name} -n {namespace}",
    }
    try:
        await asyncio.to_thread(
            api.delete_namespaced_pod, name, namespace,
            body={"preconditions": {"uid": expected_uid}}, **_dry_run_kwarg(dry_run),
        )
    except ApiException as e:
        if e.status in (404, 409):
            return _dump({**base, "status": "ALREADY_AT_TARGET", "applied": False,
                          "mutated": False,
                          "detail": "the approved pod incarnation is already gone; nothing deleted"})
        return _dump({**base, "status": "ERROR", "code": e.status, "reason": e.reason})
    return _dump({**base, "status": "DRY_RUN" if dry_run else "OK", "applied": not dry_run})


if __name__ == "__main__":
    logger.info("Starting Executor MCP server...")
    try:
        _initialize_client()
    except Exception as e:
        logger.warning(f"Deferred client init (will retry lazily): {e}")
    from mcp_auth import run_authenticated_sse
    run_authenticated_sse(mcp, host=host, port=port)

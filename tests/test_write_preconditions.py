#!/usr/bin/env python3
"""Every executor write bound to the state its approver saw, offline.

A restart, a resource-limit or env patch, a scale and a pod recreation are each
bound before approval to what they would change, read from the cluster: the
pod-template-hash, the replica count, the pod's UID. The approval hash covers
the binding; at execution the executor re-reads, writes only while it still
holds, and writes with a compare-and-swap. These drive the real executor MCP
tools (``executor_real/server.py``) against a fake apiserver that applies RFC
6902 patches with ``jsonpatch``: a ``test`` op that should fail does fail, and
a write that lost a race is caught by the apiserver, not by the fake agreeing.
"""

import asyncio
import copy
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jsonpatch
import pytest
from test_executor_rollout import REVISION, _ApiException, rollout
from test_safe_rollback import (
    CONTEXT,
    FakeStore,
    _approve,
    _bind,
    _report,
    _run,
    _state,
)

import sre_agent.executor as executor_module
import sre_agent.mutation_gateway as gateway
from sre_agent.approval_flow import compute_action_hash, format_approval_request
from sre_agent.executor import (
    _live_args,
    build_command,
    build_rollback_command,
    live_tool_for_action,
    missing_capability_reason,
)
from sre_agent.mutation_gateway import (
    MutationGateContext,
    MutationRejected,
    authorize_and_execute,
)
from sre_agent.write_preconditions import scope_mismatch
from tests.write_bindings import POD_UID, TEMPLATE_HASH

NS = "meridian"
IMAGE = "registry.example/checkout:1.4.2"
POD = f"checkout-{TEMPLATE_HASH}-x7k2p"
NEWER_UID = "9b2f4c1e-0d3a-4e5b-8c7d-6a5f4e3d2c1b"
CONFIG_REF = {"configMapKeyRef": {"name": "checkout-config", "key": "region"}}


def _template(image=IMAGE):
    return {
        "metadata": {"labels": {"app": "checkout"}},
        "spec": {"containers": [{
            "name": "checkout",
            "image": image,
            "resources": {
                "limits": {"memory": "256Mi", "cpu": "500m"},
                "requests": {"memory": "128Mi"},
            },
            "env": [
                {"name": "LOG_LEVEL", "value": "info"},
                {"name": "REGION", "valueFrom": CONFIG_REF},
                {"name": "TIMEOUT_MS", "value": "2000"},
            ],
        }]},
    }


def _replica_set(template, template_hash, revision):
    template = copy.deepcopy(template)
    template["metadata"]["labels"][rollout.POD_TEMPLATE_HASH_LABEL] = template_hash
    return {
        "metadata": {
            "name": f"checkout-{template_hash}",
            "labels": {"app": "checkout", rollout.POD_TEMPLATE_HASH_LABEL: template_hash},
            "annotations": {REVISION: str(revision)},
            "creationTimestamp": f"2026-12-01T10:00:{revision:02d}Z",
            "ownerReferences": [
                {"kind": "Deployment", "name": "checkout", "uid": "dep-uid", "controller": True}
            ],
        },
        "spec": {"template": template},
        "status": {"replicas": 0},
    }


def _pod(name=POD, uid=POD_UID, *, owner=("ReplicaSet", f"checkout-{TEMPLATE_HASH}"),
         template_hash=TEMPLATE_HASH):
    labels = {"app": "checkout"}
    if template_hash:
        labels[rollout.POD_TEMPLATE_HASH_LABEL] = template_hash
    metadata = {"name": name, "namespace": NS, "uid": uid, "labels": labels}
    if owner:
        metadata["ownerReferences"] = [
            {"kind": owner[0], "name": owner[1], "uid": "owner-uid", "controller": True}
        ]
    return {
        "metadata": metadata,
        "spec": {"nodeName": "node-a"},
        "status": {"phase": "Running", "containerStatuses": [{"ready": False, "restartCount": 7}]},
    }


class Cluster:
    """One namespace's apiserver, as the executor's tools reach it.

    Raw-JSON reads; RFC 6902 patches applied by ``jsonpatch``, so a ``test``
    op compares for real and a failed one is the apiserver's 422; a deployment
    controller that cuts a ReplicaSet for each new template; and pod deletes
    that honour a UID precondition (409) or find nothing (404).
    """

    def __init__(self, *, replicas=3, paused=False, before_patch=None):
        template = _template()
        self.deployment = {
            "metadata": {"name": "checkout", "namespace": NS, "uid": "dep-uid",
                         "resourceVersion": "100", "generation": 1},
            "spec": {"replicas": replicas, "paused": paused,
                     "selector": {"matchLabels": {"app": "checkout"}}, "template": template},
            "status": {"observedGeneration": 1},
        }
        self.replica_sets = [_replica_set(template, TEMPLATE_HASH, 1)]
        self.pods = {POD: _pod()}
        self.before_patch = before_patch
        self.reject = None  # an ApiException every patch raises: an invalid write
        self.patches, self.deleted, self.reads = [], [], 0

    # -- what other actors do --------------------------------------------------

    def status_update(self):
        """Status churn: the resourceVersion moves, the spec does not."""
        rv = int(self.deployment["metadata"]["resourceVersion"]) + 1
        self.deployment["metadata"]["resourceVersion"] = str(rv)

    def edit_container(self, change):
        """Someone else's template change, rolled out by the controller."""
        change(self.deployment["spec"]["template"]["spec"]["containers"][0])
        self.status_update()
        self._roll_out()

    def deploy(self, image="registry.example/checkout:1.5.0"):
        self.edit_container(lambda c: c.update(image=image))

    def autoscale(self, replicas):
        self.deployment["spec"]["replicas"] = replicas
        self.status_update()

    def _roll_out(self):
        if rollout.current_replica_set(self.deployment, self.replica_sets) is not None:
            return
        template = self.deployment["spec"]["template"]
        digest = hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()[:9]
        revision = 1 + max(int(rs["metadata"]["annotations"][REVISION]) for rs in self.replica_sets)
        self.replica_sets.append(_replica_set(template, digest, revision))

    # -- inspection ------------------------------------------------------------

    def template_hash(self):
        return rollout._template_hash(
            rollout.current_replica_set(self.deployment, self.replica_sets)
        )

    def container(self):
        return self.deployment["spec"]["template"]["spec"]["containers"][0]

    # -- AppsV1Api ---------------------------------------------------------------

    def read_namespaced_deployment(self, name, namespace, _preload_content=True):
        self.reads += 1
        return SimpleNamespace(data=json.dumps(self.deployment).encode())

    def list_namespaced_replica_set(self, namespace, label_selector="", _preload_content=True):
        assert label_selector == "app=checkout"
        return SimpleNamespace(data=json.dumps({"items": self.replica_sets}).encode())

    def patch_namespaced_deployment(self, name, namespace, body, **kwargs):
        self.patches.append(copy.deepcopy(body))
        if self.before_patch:
            hook, self.before_patch = self.before_patch, None
            hook(self)
        if self.reject is not None:
            raise self.reject
        try:
            patched = jsonpatch.apply_patch(self.deployment, body)
        except jsonpatch.JsonPatchTestFailed as exc:
            raise _ApiException(422, f"Unprocessable Entity: {exc}") from exc
        if kwargs.get("dry_run") == "All":
            return None
        moved = patched["spec"]["template"] != self.deployment["spec"]["template"]
        self.deployment = patched
        self.status_update()
        if moved:
            self._roll_out()
        return None

    # -- CoreV1Api ---------------------------------------------------------------

    def read_namespaced_pod(self, name, namespace, _preload_content=True):
        self.reads += 1
        if name not in self.pods:
            raise _ApiException(404, "Not Found")
        return SimpleNamespace(data=json.dumps(self.pods[name]).encode())

    def delete_namespaced_pod(self, name, namespace, body=None, **kwargs):
        pod = self.pods.get(name)
        if pod is None:
            raise _ApiException(404, "Not Found")
        expected = ((body or {}).get("preconditions") or {}).get("uid")
        if expected and expected != pod["metadata"]["uid"]:
            raise _ApiException(409, "Conflict: Precondition failed: UID in precondition")
        if kwargs.get("dry_run") != "All":
            self.deleted.append(pod["metadata"]["uid"])
            del self.pods[name]


class Edge:
    """The executor MCP as the agent's tool caller reaches it."""

    def __init__(self, server, cluster):
        server._apps_api = lambda: cluster
        server._core_api = lambda: cluster
        self.server, self.cluster = server, cluster
        self.before, self.calls, self.responses = {}, [], []

    async def __call__(self, tool, args):
        self.calls.append((tool, dict(args)))
        hook = self.before.pop(tool, None)
        if hook:
            hook(self.cluster)
        response = await getattr(self.server, tool)(**args)
        self.responses.append((tool, json.loads(response)))
        return response

    def tools(self):
        return [tool for tool, _ in self.calls]


@pytest.fixture
def store(monkeypatch):
    store = FakeStore()
    store.audits = []

    async def persist(context, result, *, approved):
        store.audits.append((result.status, result.detail, approved))

    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "_persist_audit_event", persist)
    return store


def _tool(server, cluster, tool, **args):
    server._apps_api = lambda: cluster
    server._core_api = lambda: cluster
    return json.loads(asyncio.run(getattr(server, tool)(namespace=NS, **args)))


def _write(server, cluster, tool, **args):
    return _tool(server, cluster, tool, dry_run=False, **args)


def _action(action_type, target="checkout", **parameters):
    return SimpleNamespace(
        action_type=action_type,
        target=target,
        parameters={"namespace": NS, **parameters},
        rollback_plan="undo it",
    )


def _bound(cluster, server, *actions):
    edge = Edge(server, cluster)
    return _bind(_state(*actions), edge), edge


def _precondition(state, index=0):
    return state["remediation_plan"].actions[index].parameters["precondition"]


def _at(state, index=0):
    return state["remediation_plan"].actions[index]


# -- the executor: re-read, decide, compare-and-swap --------------------------


def test_a_restart_runs_on_the_expected_template_as_a_compare_and_swap(server):
    cluster = Cluster()
    out = _write(server, cluster, "restart_deployment", name="checkout",
                 expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "OK" and out["applied"] is True
    [patch] = cluster.patches
    assert patch[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": "100"}
    annotations = cluster.deployment["spec"]["template"]["metadata"]["annotations"]
    assert annotations[rollout.RESTARTED_AT_ANNOTATION] == out["restartedAt"]
    # The restart is a new template: the one it was bound to is gone.
    assert cluster.template_hash() != TEMPLATE_HASH


def _bound_names(*actions):
    """The deployments binding reads and records, for an alert on checkout."""
    asked = []

    async def caller(tool, args):
        asked.append(args.get("deployment") or args.get("name"))
        return json.dumps({"error": "not needed here"})

    state = _bind(_state(*actions), caller)
    records = [
        *state["metadata"].get("rollback_bindings", []),
        *state["metadata"].get("write_preconditions", []),
    ]
    return [r["deployment"] for r in records], [r.get("reason", "") for r in records], asked


@pytest.mark.parametrize("action_type", ["restart", "scale", "rollback"])
def test_a_write_is_bound_to_the_deployment_the_plan_names(action_type):
    """The alert is on checkout; the fault, and the plan, are on payment."""
    names, _, asked = _bound_names(_action(action_type, "payment-service", replicas=3))

    assert names == ["payment-service"]
    assert set(asked) == {"payment-service"}


@pytest.mark.parametrize("action_type", ["restart", "rollback"])
def test_a_write_whose_target_is_unclear_is_refused_without_a_read(action_type):
    names, reasons, asked = _bound_names(_action(action_type, "the payment deployment"))

    assert names == [""] and asked == []
    assert "names no deployment" in reasons[0]


def test_a_restart_after_another_deploy_is_refused_as_drift(server):
    cluster = Cluster()
    cluster.deploy()

    out = _write(server, cluster, "restart_deployment", name="checkout",
                 expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "STATE_DRIFT" and out["applied"] is False
    assert out["current_template_hash"] == cluster.template_hash() != TEMPLATE_HASH
    assert cluster.patches == []


def test_a_write_that_loses_a_race_to_status_churn_rereads_and_applies(server):
    cluster = Cluster(before_patch=Cluster.status_update)

    out = _write(server, cluster, "restart_deployment", name="checkout",
                 expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "OK"
    first, second = cluster.patches
    assert (first[0]["value"], second[0]["value"]) == ("100", "101")


def test_a_write_that_loses_a_race_to_a_deploy_rereads_and_refuses(server):
    cluster = Cluster(before_patch=lambda c: c.deploy())

    out = _write(server, cluster, "restart_deployment", name="checkout",
                 expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "STATE_DRIFT"
    assert len(cluster.patches) == 1  # the CAS failed; the re-read saw the deploy
    assert "annotations" not in cluster.deployment["spec"]["template"]["metadata"]


def test_a_rejected_write_on_an_object_that_did_not_move_is_an_error_not_a_race(server):
    cluster = Cluster()
    cluster.reject = _ApiException(422, "Unprocessable Entity: limits.memory: Invalid value")

    out = _write(server, cluster, "patch_resource_limits", name="checkout", container="checkout",
                 memory="512Mi", expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "ERROR" and out["code"] == 422
    assert len(cluster.patches) == 1  # no blind retry of an invalid write


def test_a_limit_patch_sets_only_the_named_limit_and_returns_what_it_replaced(server):
    cluster = Cluster()
    out = _write(server, cluster, "patch_resource_limits", name="checkout", container="checkout",
                 memory="512Mi", expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "OK"
    assert out["prior_limits"] == {"memory": "256Mi", "cpu": "500m"}
    assert cluster.container()["resources"] == {
        "limits": {"memory": "512Mi", "cpu": "500m"},
        "requests": {"memory": "128Mi"},
    }


def test_limits_already_in_place_need_no_write_even_on_another_template(server):
    cluster = Cluster()
    cluster.edit_container(lambda c: c["resources"]["limits"].update(memory="512Mi"))

    out = _write(server, cluster, "patch_resource_limits", name="checkout", container="checkout",
                 memory="512Mi", expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "ALREADY_AT_TARGET" and out["mutated"] is False
    assert cluster.patches == []


def test_an_env_patch_upserts_and_keeps_every_other_entry_verbatim(server):
    cluster = Cluster()
    out = _write(server, cluster, "patch_deployment_env", name="checkout", container="checkout",
                 env={"LOG_LEVEL": "debug", "FEATURE_X": "on"},
                 expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "OK"
    assert out["prior_env"] == {"LOG_LEVEL": "info", "FEATURE_X": None}
    assert cluster.container()["env"] == [
        {"name": "LOG_LEVEL", "value": "debug"},
        {"name": "REGION", "valueFrom": CONFIG_REF},
        {"name": "TIMEOUT_MS", "value": "2000"},
        {"name": "FEATURE_X", "value": "on"},
    ]


def test_an_env_patch_never_replaces_a_configmap_reference_with_a_literal(server):
    cluster = Cluster()
    out = _write(server, cluster, "patch_deployment_env", name="checkout", container="checkout",
                 env={"REGION": "eu-west-1"}, expected_template_hash=TEMPLATE_HASH)

    assert out["status"] == "REFUSED" and "ConfigMap/Secret" in out["reason"]
    assert cluster.patches == []


def test_a_scale_tests_the_replica_count_itself(server):
    cluster = Cluster(replicas=3)
    out = _write(server, cluster, "scale_deployment", name="checkout", replicas=5,
                 expected_replicas=3)

    assert out["status"] == "OK"
    assert cluster.patches == [[
        {"op": "test", "path": "/spec/replicas", "value": 3},
        {"op": "replace", "path": "/spec/replicas", "value": 5},
    ]]
    assert cluster.deployment["spec"]["replicas"] == 5


def test_status_churn_never_forces_a_scale_to_retry(server):
    cluster = Cluster(replicas=3, before_patch=Cluster.status_update)
    out = _write(server, cluster, "scale_deployment", name="checkout", replicas=5,
                 expected_replicas=3)
    assert out["status"] == "OK" and len(cluster.patches) == 1


def test_a_scale_the_autoscaler_beat_is_refused_as_drift(server):
    cluster = Cluster(replicas=3)
    cluster.autoscale(4)

    out = _write(server, cluster, "scale_deployment", name="checkout", replicas=5,
                 expected_replicas=3)

    assert out["status"] == "STATE_DRIFT" and out["current_replicas"] == 4
    assert cluster.patches == []


def test_an_autoscaler_landing_mid_write_is_caught_by_the_patch_test(server):
    cluster = Cluster(replicas=3, before_patch=lambda c: c.autoscale(4))

    out = _write(server, cluster, "scale_deployment", name="checkout", replicas=5,
                 expected_replicas=3)

    assert out["status"] == "STATE_DRIFT"
    assert len(cluster.patches) == 1 and cluster.deployment["spec"]["replicas"] == 4


def test_a_scale_already_at_its_target_writes_nothing(server):
    cluster = Cluster(replicas=5)
    out = _write(server, cluster, "scale_deployment", name="checkout", replicas=5,
                 expected_replicas=3)
    assert out["status"] == "ALREADY_AT_TARGET" and cluster.patches == []


def test_a_recreation_deletes_only_the_approved_incarnation(server):
    cluster = Cluster()
    out = _write(server, cluster, "recreate_pod", name=POD, expected_uid=POD_UID)
    assert out["status"] == "OK" and cluster.deleted == [POD_UID]


def test_a_newer_incarnation_under_the_same_name_is_left_alone(server):
    cluster = Cluster()
    cluster.pods[POD] = _pod(uid=NEWER_UID)

    out = _write(server, cluster, "recreate_pod", name=POD, expected_uid=POD_UID)

    assert out["status"] == "ALREADY_AT_TARGET" and out["mutated"] is False
    assert cluster.deleted == [] and POD in cluster.pods


def test_a_pod_already_gone_needs_no_delete(server):
    cluster = Cluster()
    cluster.pods.clear()
    out = _write(server, cluster, "recreate_pod", name=POD, expected_uid=POD_UID)
    assert out["status"] == "ALREADY_AT_TARGET" and cluster.deleted == []


@pytest.mark.parametrize("tool, args", [
    ("restart_deployment", {"name": "checkout"}),
    ("patch_resource_limits", {"name": "checkout", "container": "checkout", "memory": "512Mi"}),
    ("patch_deployment_env", {"name": "checkout", "container": "checkout",
                              "env": {"LOG_LEVEL": "debug"}}),
    ("scale_deployment", {"name": "checkout", "replicas": 5}),
    ("recreate_pod", {"name": POD}),
])
def test_a_write_without_its_precondition_is_refused_before_any_read(server, tool, args):
    cluster = Cluster()
    out = _write(server, cluster, tool, **args)
    assert out["status"] == "REFUSED"
    assert cluster.reads == 0 and cluster.patches == [] and cluster.deleted == []


def test_the_config_read_names_env_that_comes_from_a_reference(server):
    cluster = Cluster()
    del cluster.deployment["spec"]["replicas"]

    out = _tool(server, cluster, "get_deployment_config", name="checkout")

    assert out["status"] == "OK" and out["replicas"] == 1  # the apiserver's default
    [container] = out["containers"]
    assert container["env"] == {"LOG_LEVEL": "info", "REGION": None, "TIMEOUT_MS": "2000"}
    assert container["indirected_env"] == ["REGION"]
    assert container["limits"] == {"memory": "256Mi", "cpu": "500m"}


# -- binding: what each write would change, read before approval -------------


def test_a_restart_is_bound_to_the_live_template(server):
    state, edge = _bound(Cluster(), server, _action("restart"))

    binding = _precondition(state)
    assert {k: v for k, v in binding.items() if k != "observed_at"} == {
        "deployment": "checkout",
        "namespace": NS,
        "expected_template_hash": TEMPLATE_HASH,
        "expected_revision": 1,
        "expected_images": {"checkout": IMAGE},
    }
    assert datetime.fromisoformat(binding["observed_at"])
    assert edge.tools() == ["get_rollout_state"]
    [evidence] = state["metadata"]["write_preconditions"]
    assert evidence["bound"] is True and evidence["tool"] == "restart_deployment"


def test_a_limit_patch_is_bound_with_the_limits_it_replaces(server):
    state, _ = _bound(Cluster(), server, _action("config_change", memory="512Mi"))
    binding = _precondition(state)
    assert binding["expected_template_hash"] == TEMPLATE_HASH
    assert (binding["container"], binding["prior_limits"]) == ("checkout", {"memory": "256Mi"})


def test_an_env_patch_is_bound_with_the_values_it_replaces(server):
    state, _ = _bound(
        Cluster(), server, _action("config_change", env={"LOG_LEVEL": "debug", "FEATURE_X": "on"})
    )
    binding = _precondition(state)
    assert binding["prior_env"] == {"LOG_LEVEL": "info", "FEATURE_X": None}


def test_an_env_patch_over_a_configmap_reference_is_unbound_before_approval(server):
    state, _ = _bound(Cluster(), server, _action("config_change", env={"REGION": "eu-west-1"}))
    assert "come from a ConfigMap or Secret" in _precondition(state)["unbound_reason"]


def test_a_patch_to_a_container_the_deployment_lacks_is_unbound(server):
    state, _ = _bound(
        Cluster(), server, _action("config_change", memory="512Mi", container="sidecar")
    )
    assert "has no container 'sidecar'" in _precondition(state)["unbound_reason"]


def test_a_scale_is_bound_to_the_replica_count_it_scales_from(server):
    state, edge = _bound(Cluster(replicas=3), server, _action("scale", replicas=5))
    assert _precondition(state)["expected_replicas"] == 3
    assert edge.tools() == ["get_deployment_config"]


def test_the_binding_names_the_object_the_act_phase_will_address(server):
    """The planner's target is display text; the alert's service is the object."""
    state, edge = _bound(Cluster(), server, _action("restart", target="the checkout deployment"))
    assert _precondition(state)["deployment"] == "checkout"
    assert edge.calls == [("get_rollout_state", {"name": "checkout", "namespace": NS})]


def test_a_recreation_keeps_its_pod_and_is_bound_to_that_incarnation(server):
    state, edge = _bound(Cluster(), server, _action("recreate_pod", target=POD))

    binding = _precondition(state)
    assert (binding["pod"], binding["expected_uid"]) == (POD, POD_UID)
    assert binding["owner"] == {"kind": "ReplicaSet", "name": f"checkout-{TEMPLATE_HASH}"}
    assert edge.calls == [("get_pod_state", {"name": POD, "namespace": NS})]


def test_a_statefulset_pod_of_the_service_binds(server):
    cluster = Cluster()
    cluster.pods = {"checkout-0": _pod("checkout-0", owner=("StatefulSet", "checkout"),
                                       template_hash=None)}
    state, _ = _bound(cluster, server, _action("recreate_pod", target="checkout-0"))
    assert _precondition(state)["expected_uid"] == POD_UID


@pytest.mark.parametrize("pod, owner, reason", [
    ("payments-5d8f7c9b4-q9w8e", ("ReplicaSet", "payments-5d8f7c9b4"), "not to the alerted service"),
    # A name prefix is not ownership: checkout-db is another service.
    ("checkout-db-5d8f7c9b4-q9w8e", ("ReplicaSet", "checkout-db-5d8f7c9b4"),
     "not to the alerted service"),
    ("checkout-db-0", ("StatefulSet", "checkout-db"), "not to the alerted service"),
    ("checkout-debug", None, "no controller to recreate it"),
])
def test_a_pod_the_alerted_service_does_not_own_is_never_bound(server, pod, owner, reason):
    cluster = Cluster()
    cluster.pods = {pod: _pod(pod, owner=owner)}
    state, _ = _bound(cluster, server, _action("recreate_pod", target=pod))
    assert reason in _precondition(state)["unbound_reason"]
    assert live_tool_for_action(_at(state)) is None


def test_a_later_template_write_the_plan_already_moves_is_left_unbound(server):
    state, edge = _bound(
        Cluster(), server, _action("restart"), _action("config_change", memory="512Mi")
    )
    assert _precondition(state, 0)["expected_template_hash"] == TEMPLATE_HASH
    assert "an earlier action in this plan (restart)" in _precondition(state, 1)["unbound_reason"]
    assert edge.tools() == ["get_rollout_state"]


def test_a_second_scale_is_unbound_but_a_restart_leaves_the_replica_count_alone(server):
    state, _ = _bound(Cluster(), server, _action("scale", replicas=4), _action("scale", replicas=5))
    assert "replica count first" in _precondition(state, 1)["unbound_reason"]

    state, _ = _bound(Cluster(), server, _action("restart"), _action("scale", replicas=5))
    assert _precondition(state, 0)["expected_template_hash"] == TEMPLATE_HASH
    assert _precondition(state, 1)["expected_replicas"] == 3


def test_an_exact_repeat_binds_identically_and_the_act_phase_runs_it_once(server):
    state, edge = _bound(
        Cluster(), server, _action("scale", replicas=5), _action("scale", target="Checkout", replicas=5)
    )
    assert _precondition(state, 0) == _precondition(state, 1)  # observed_at included
    assert edge.tools() == ["get_deployment_config"]
    assert len(_approve(state, _report(state))) == 1


def test_a_precondition_the_planner_wrote_is_replaced_by_the_cluster_read(server):
    forged = {"deployment": "checkout", "namespace": NS, "expected_replicas": 9}
    state, _ = _bound(Cluster(replicas=3), server, _action("scale", replicas=5, precondition=forged))
    assert _precondition(state)["expected_replicas"] == 3


def test_a_paused_rollout_leaves_template_writes_unbound_but_not_a_scale(server):
    state, _ = _bound(
        Cluster(paused=True), server, _action("restart"), _action("scale", replicas=5)
    )
    assert "paused" in _precondition(state, 0)["unbound_reason"]
    assert _precondition(state, 1)["expected_replicas"] == 3


def test_an_unreadable_cluster_leaves_every_write_unbound_and_blocked():
    async def down(tool, args):
        raise ConnectionError("executor unreachable")

    state = _bind(_state(_action("restart"), _action("scale", replicas=5)), down)

    for index in (0, 1):
        assert "read failed: executor unreachable" in _precondition(state, index)["unbound_reason"]
        assert live_tool_for_action(_at(state, index)) is None
    report = _report(state)
    assert [r["decision"] for r in report.action_reports] == ["blocked", "blocked"]
    assert all("not bound to the state it would change" in r["reason"]
               for r in report.action_reports)
    assert "executor unreachable" in missing_capability_reason(_at(state))


# -- the agent: show, hash and dispatch exactly what was bound ----------------


def test_each_bound_write_dispatches_its_precondition(server):
    cluster = Cluster(replicas=3)
    for action, expected in [
        (_action("restart"), {"expected_template_hash": TEMPLATE_HASH}),
        (_action("config_change", memory="512Mi"), {"expected_template_hash": TEMPLATE_HASH}),
        (_action("scale", replicas=5), {"expected_replicas": 3}),
        (_action("recreate_pod", target=POD), {"expected_uid": POD_UID}),
    ]:
        state, _ = _bound(cluster, server, action)
        args = _live_args(_at(state))
        assert {k: args[k] for k in expected} == expected


def test_a_bound_scale_and_its_inverse_carry_kubectls_own_precondition(server):
    state, _ = _bound(Cluster(replicas=3), server, _action("scale", replicas=5))
    action = _at(state)
    assert build_command(action) == (
        "kubectl scale deployment/checkout --current-replicas=3 --replicas=5 -n meridian"
    )
    assert build_rollback_command(action) == (
        "kubectl scale deployment/checkout --current-replicas=5 --replicas=3 -n meridian"
    )


def test_the_approval_request_shows_what_each_write_is_bound_to(server):
    state, _ = _bound(
        Cluster(replicas=3), server,
        _action("scale", replicas=5), _action("recreate_pod", target=POD),
    )
    text = format_approval_request(
        _report(state).to_dict(), datetime.now(timezone.utc) + timedelta(minutes=30)
    )
    assert "runs only while deployment/checkout asks for 3 replicas" in text
    assert f"deletes only pod incarnation `{POD_UID}` (ReplicaSet/checkout-{TEMPLATE_HASH}" in text


def test_the_approval_hash_covers_the_precondition_but_not_when_it_was_read(server):
    state, _ = _bound(Cluster(replicas=3), server, _action("scale", replicas=5))
    approved = compute_action_hash(_report(state).to_dict())

    _precondition(state)["observed_at"] = "2030-01-01T00:00:00Z"  # evidence, not intent
    assert compute_action_hash(_report(state).to_dict()) == approved

    _precondition(state)["expected_replicas"] = 4
    assert compute_action_hash(_report(state).to_dict()) != approved


def test_the_gateway_refuses_a_write_dispatched_at_another_object(server, store):
    state, _ = _bound(Cluster(replicas=3), server, _action("scale", replicas=5))
    action = _at(state)
    calls = []

    async def caller(tool, args):
        calls.append(tool)

    for wrong in (
        SimpleNamespace(**{**vars(action), "target": "payments"}),
        SimpleNamespace(**{**vars(action), "parameters": {**action.parameters, "namespace": "prod"}}),
    ):
        assert "was bound to deployment/checkout in 'meridian'" in scope_mismatch(wrong)
        gate = MutationGateContext(decision="requires_approval", severity="SEV2", approved=True)
        with pytest.raises(MutationRejected) as refused:
            asyncio.run(authorize_and_execute(wrong, gate, CONTEXT, caller, None, "elsewhere"))
        assert refused.value.code == "scope_mismatch"
    assert calls == [] and store.claims == set()


# -- end to end: bind, approve, execute, refuse drift -------------------------


def _approved(cluster, server, action):
    state, edge = _bound(cluster, server, action)
    report = _report(state)
    [request] = _approve(state, report)
    return report, request, edge


def test_an_approved_scale_runs_exactly_the_command_it_displayed(server, store):
    cluster = Cluster(replicas=3)
    report, request, edge = _approved(cluster, server, _action("scale", replicas=5))
    [rep] = report.action_reports
    displayed = build_command(SimpleNamespace(**request["action"]))

    result = _run(request, edge)

    assert result["status"] == "EXECUTED"
    tool, args = edge.calls[-1]
    assert (tool, args["replicas"], args["expected_replicas"]) == ("scale_deployment", 5, 3)
    assert edge.responses[-1][1]["kubectl_equivalent"] == displayed
    assert cluster.deployment["spec"]["replicas"] == 5 and len(cluster.patches) == 1
    assert rep["target"] == "checkout" and len(store.claims) == 1


def test_drift_between_approval_and_execution_is_refused_and_escalated(server, store):
    cluster = Cluster(replicas=3)
    _, request, edge = _approved(cluster, server, _action("scale", replicas=5))
    cluster.autoscale(4)  # after the approval, before execution

    result = _run(request, edge)

    assert result["status"] == "REFUSED"
    assert result["rejection_code"] == "state_drift"
    assert result["manual_review_required"] is True
    assert cluster.deployment["spec"]["replicas"] == 4 and cluster.patches == []
    # Dispatched, so claimed and audited — and the audit says nothing applied.
    assert len(store.claims) == 1 and len(store.audits) == 1


def test_an_approved_recreation_deletes_the_pod_it_names(server, store):
    cluster = Cluster()
    report, request, edge = _approved(cluster, server, _action("recreate_pod", target=POD))
    assert report.action_reports[0]["target"] == POD

    result = _run(request, edge)

    assert result["status"] == "EXECUTED"
    assert edge.calls[-1] == ("recreate_pod", {
        "name": POD, "namespace": NS, "dry_run": False, "expected_uid": POD_UID,
    })
    assert cluster.deleted == [POD_UID]


def test_the_graph_node_binds_the_plan_before_approval(server, monkeypatch):
    from sre_agent.graph_builder import _rollback_binding_node

    edge = Edge(server, Cluster(replicas=3))

    async def connect(context):
        return edge

    monkeypatch.setattr(executor_module, "build_executor_tool_caller", connect)
    state = _state(_action("restart"), _action("scale", replicas=5))

    update = asyncio.run(_rollback_binding_node(state, CONTEXT))

    actions = update["remediation_plan"].actions
    assert actions[0].parameters["precondition"]["expected_template_hash"] == TEMPLATE_HASH
    assert actions[1].parameters["precondition"]["expected_replicas"] == 3
    assert [e["bound"] for e in update["metadata"]["write_preconditions"]] == [True, True]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))

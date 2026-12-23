"""A tool result must say which question it answered.

Two tools were answering narrower questions than the agent believed, with
nothing in the payload to say so:

- An instant Prometheus query describes one moment. Once the number reaches the
  specialist's transcript that moment is invisible, so a specialist
  reconstructing a window that has already passed, who omits `time`, is handed
  the value NOW and reads it as the incident's value.
- `get_deployment_spec` reads the declared pod template. In trial 5 the agent
  read SLOW_QUERY_RATE="0" and FAULT_INJECTION_ENABLED="false" there and
  EXCLUDED the injected-slow-query branch - while the live rate was 1.0, set
  through the service's own admin API, which leaves the pod template identical.
  Those are startup defaults the runtime had already superseded.

These tests pin both results to stating their own scope.
"""

import asyncio
import importlib.util
import json
import sys
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

_MCP = Path(__file__).resolve().parents[1] / "services" / "edge_mcp_servers" / "mcp_servers"


def _stub(name: str, **attrs):
    """Each MCP server's API client ships in that server's own container image,
    not in this venv. Stub what the module body imports - every path these tests
    exercise is either pure or has its client patched out.
    """
    if name in sys.modules:
        return sys.modules[name]
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        sys.modules[name] = module
        return module


def _api_stub_module(name: str):
    """A stub package whose every attribute is a fresh class.

    k8s_real annotates with `client.CoreV1Api` at import time, and `Optional[x]`
    rejects anything that is not a type - so these have to be classes, not mocks.
    Dunders are left to fail normally: the import machinery reads `__path__` and
    would otherwise try to iterate a class.
    """
    module = types.ModuleType(name)
    module.__path__ = []
    made = {}

    def _getattr(attr):
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        return made.setdefault(attr, type(attr, (), {}))

    module.__getattr__ = _getattr
    return module


_stub("prometheus_api_client", PrometheusConnect=MagicMock())
if not importlib.util.find_spec("kubernetes"):
    _k8s = _api_stub_module("kubernetes")
    _k8s_client = _api_stub_module("kubernetes.client")
    _k8s_rest = types.ModuleType("kubernetes.client.rest")
    _k8s_rest.ApiException = type("ApiException", (Exception,), {})
    _k8s.client = _k8s_client
    _k8s.config = MagicMock()
    _k8s_client.rest = _k8s_rest
    sys.modules.update(
        {
            "kubernetes": _k8s,
            "kubernetes.client": _k8s_client,
            "kubernetes.client.rest": _k8s_rest,
        }
    )

# k8s_real/server.py imports its sibling `spec_view` by bare name.
sys.path.insert(0, str(_MCP / "k8s_real"))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prom = _load("prometheus_real_server", _MCP / "prometheus_real" / "server.py")
k8s = _load("k8s_real_server", _MCP / "k8s_real" / "server.py")


# An instant vector as Prometheus returns it: the sample carries the evaluation
# timestamp, and it is the only authoritative answer to "when is this from".
INCIDENT_UNIX = 1758594728.0  # 2025-09-23T02:32:08Z
SAMPLE = [
    {
        "metric": {"service": "inventory-service"},
        "value": [INCIDENT_UNIX, "1.84"],
    }
]


# --------------------------------------------------------------------------
# Prometheus: which instant does this number describe?
# --------------------------------------------------------------------------


def test_sample_timestamp_reads_prometheus_own_stamp():
    assert prom._sample_timestamp(SAMPLE) == INCIDENT_UNIX


@pytest.mark.parametrize(
    "result",
    [[], None, "Error: could not connect", [{"metric": {}}], [{"value": []}]],
)
def test_sample_timestamp_is_none_when_there_is_no_sample(result):
    assert prom._sample_timestamp(result) is None


@pytest.mark.parametrize(
    "value",
    # "now" is what the investigation guard tells a model to pass for the
    # current value, so it must not come back flagged as unparseable.
    ["2025-09-23T02:32:08Z", "2025-09-23T02:32:08+00:00", "1758594728", 1758594728, "5m", "now", "NOW"],
)
def test_coercion_reports_no_problem_for_forms_it_understands(value):
    resolved, reason = prom._coerce_with_reason(value)
    assert reason is None
    assert resolved.tzinfo is not None


def test_coercion_reports_when_it_silently_fell_back_to_now():
    """The fallback is right; the silence was not. It answered about now."""
    resolved, reason = prom._coerce_with_reason("during the deploy")
    assert reason and "could not parse" in reason
    assert resolved.tzinfo is not None


def test_omitting_time_is_flagged_as_not_evidence_about_a_past_window():
    stamp = prom._evaluation_stamp(SAMPLE, time_argument=None, requested=None)
    assert stamp["time_argument"] is None
    assert "NOW" in stamp["warning"]
    assert "get_metric_range" in stamp["warning"]


def test_a_stamped_result_reports_the_instant_prometheus_evaluated():
    requested, _ = prom._coerce_with_reason("2025-09-23T02:32:08Z")
    stamp = prom._evaluation_stamp(
        SAMPLE, time_argument="2025-09-23T02:32:08Z", requested=requested
    )
    assert "warning" not in stamp
    assert stamp["evaluated_at"].startswith("2025-09-23T02:32:08")
    assert stamp["evaluated_at_source"] == "prometheus sample"


def test_an_unparsable_time_is_reported_to_the_agent_not_only_the_log():
    stamp = prom._evaluation_stamp(
        SAMPLE,
        time_argument="during the deploy",
        requested=None,
        coerce_error="could not parse time='during the deploy'",
    )
    assert "TIME ARGUMENT IGNORED" in stamp["warning"]
    assert "NOT evidence about a past window" in stamp["warning"]


def test_an_empty_result_still_reports_the_instant_it_asked_about():
    requested, _ = prom._coerce_with_reason("2025-09-23T02:32:08Z")
    stamp = prom._evaluation_stamp([], time_argument="2025-09-23T02:32:08Z", requested=requested)
    assert stamp["evaluated_at"].startswith("2025-09-23T02:32:08")
    assert "no sample" in stamp["evaluated_at_source"]


def _fake_prom(result):
    client = MagicMock()
    client.custom_query.return_value = result
    return client


def test_get_metric_carries_the_stamp_alongside_the_value():
    with patch.object(prom, "get_prom_client", return_value=_fake_prom(SAMPLE)):
        payload = json.loads(asyncio.run(prom.get_metric(query="up", time="2025-09-23T02:32:08Z")))
    assert payload["result"] == SAMPLE
    assert payload["evaluated_at"].startswith("2025-09-23T02:32:08")
    assert payload["time_argument"] == "2025-09-23T02:32:08Z"
    assert "warning" not in payload


def test_get_metric_without_time_warns_in_the_payload_the_agent_reads():
    with patch.object(prom, "get_prom_client", return_value=_fake_prom(SAMPLE)):
        payload = json.loads(asyncio.run(prom.get_metric(query="up")))
    assert "NOW" in payload["warning"]


def test_golden_signals_carry_the_same_scope():
    with patch.object(prom, "get_prom_client", return_value=_fake_prom(SAMPLE)):
        payload = json.loads(
            asyncio.run(prom.get_golden_signals(service="inventory-service"))
        )
    scope = payload["query_scope"]
    assert "NOW" in scope["warning"]
    assert scope["evaluated_at_source"] == "prometheus sample"


def test_golden_signals_no_longer_swallow_an_unparsable_time():
    """It used to log the failure and answer about now without saying so."""
    with patch.object(prom, "get_prom_client", return_value=_fake_prom(SAMPLE)):
        payload = json.loads(
            asyncio.run(
                prom.get_golden_signals(service="inventory-service", time="during the deploy")
            )
        )
    assert "TIME ARGUMENT IGNORED" in payload["query_scope"]["warning"]


def test_get_metric_docstring_tells_the_agent_when_time_is_required():
    doc = prom.get_metric.__doc__
    assert "reconstructing an incident" in doc
    assert "evaluated_at" in doc


# --------------------------------------------------------------------------
# Kubernetes: declared spec is not running configuration
# --------------------------------------------------------------------------


def _fake_deployment():
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="inventory-service",
            namespace="meridian",
            annotations={"deployment.kubernetes.io/revision": "4"},
        ),
        spec=SimpleNamespace(
            replicas=2,
            selector=SimpleNamespace(
                match_labels={"part-of": "shop", "name": "inventory"}
            ),
            template=SimpleNamespace(
                spec=SimpleNamespace(containers=[], init_containers=[])
            ),
        ),
        status=SimpleNamespace(conditions=[]),
    )


def _deployment_spec():
    api = MagicMock()
    api.read_namespaced_deployment.return_value = _fake_deployment()
    with patch.object(k8s, "get_apps_v1_api", return_value=api):
        return json.loads(
            asyncio.run(
                k8s.handle_get_deployment_spec(
                    k8s.GetDeploymentSpecParams(
                        deployment_name="inventory-service", namespace="meridian"
                    )
                )
            )
        )


def test_deployment_spec_says_how_to_find_its_pods():
    """Not every app labels its pods `app=<name>`."""
    assert _deployment_spec()["pod_label_selector"] == "name=inventory,part-of=shop"


def test_deployment_spec_states_what_it_read():
    scope = _deployment_spec()["scope"]
    assert "DECLARED" in scope["shows"]
    assert "admin/config API" in scope["does_not_show"]


def test_deployment_spec_refuses_to_let_a_declared_value_close_a_branch():
    """Trial 5's real shape: inventory-service DECLARES SLOW_QUERY_RATE="0",
    SLOW_QUERY_DELAY_SECONDS="0" and FAULT_INJECTION_ENABLED="false", while the
    fault adapter drives the live rate to 1.0 through PUT /admin/config and
    leaves the pod template untouched. The agent read three specific, current-
    looking values that the runtime had superseded, and called the injection
    inert. A stale value is worse than a missing one, so the scope names it
    first."""
    scope = _deployment_spec()["scope"]
    claim = scope["not_evidence_of_runtime_state"]
    assert "STARTUP DEFAULT" in claim
    assert "can be live and on right now" in claim
    assert "absent is not a setting that is off" in claim


def test_deployment_spec_still_reports_the_declared_configuration():
    result = _deployment_spec()
    assert result["name"] == "inventory-service"
    assert result["replicas"] == 2
    assert result["revision"] == "4"


def test_get_deployment_spec_docstring_no_longer_promises_running_config():
    doc = k8s.get_deployment_spec.__doc__
    assert "actually configured to run" not in doc
    assert "NOT the running process's effective" in doc
    assert "STARTUP DEFAULT that may already have been superseded" in doc


def test_rollout_history_lists_by_the_deployments_own_selector():
    """The handler lists ReplicaSets by the deployment's matchLabels, in its
    namespace, and returns the rendered history as JSON."""
    deployment = SimpleNamespace(
        metadata=SimpleNamespace(
            name="checkout-service",
            namespace="meridian",
            uid="uid-1",
            annotations={"deployment.kubernetes.io/revision": "2"},
        ),
        spec=SimpleNamespace(
            selector=SimpleNamespace(match_labels={"app": "checkout-service", "tier": "web"})
        ),
    )
    api = MagicMock()
    api.read_namespaced_deployment.return_value = deployment
    api.list_namespaced_replica_set.return_value = SimpleNamespace(items=[])
    with patch.object(k8s, "get_apps_v1_api", return_value=api):
        out = json.loads(
            asyncio.run(
                k8s.handle_get_rollout_history(
                    k8s.GetRolloutHistoryParams(
                        deployment_name="checkout-service", namespace="meridian", limit=3
                    )
                )
            )
        )
    api.list_namespaced_replica_set.assert_called_once_with(
        "meridian", label_selector="app=checkout-service,tier=web"
    )
    assert out["current_revision"] == "2"
    assert out["kubectl_equivalent"].startswith("kubectl rollout history deployment/checkout-service")


def test_rollout_history_reports_an_api_error_as_text():
    api = MagicMock()
    api.read_namespaced_deployment.side_effect = RuntimeError("forbidden")
    with patch.object(k8s, "get_apps_v1_api", return_value=api):
        out = asyncio.run(
            k8s.handle_get_rollout_history(
                k8s.GetRolloutHistoryParams(deployment_name="x", namespace="meridian")
            )
        )
    assert out.startswith("Error getting rollout history")


# --------------------------------------------------------------------------
# Events: which objects did this search cover?
# --------------------------------------------------------------------------
#
# In three graded runs (2026-12-19 and -20) the agent searched events by the
# name `checkout-service` and reported "no probe failures, image pull errors or
# evictions". Those are recorded against the pod, and an exact-name match
# returned the Deployment's and Service's events alone, so the search could not
# have shown one.


def _at(clock):
    return datetime.fromisoformat(f"2026-12-19T{clock}+00:00")


def _event(kind, name, reason, at="09:48:26", **overrides):
    fields = {
        "metadata": SimpleNamespace(name=f"{name}.{reason}", namespace="meridian"),
        "type": "Normal",
        "reason": reason,
        "message": reason,
        "count": 1,
        "first_timestamp": _at(at),
        "last_timestamp": _at(at),
        "involved_object": SimpleNamespace(
            kind=kind, name=name, namespace="meridian", uid="uid"
        ),
        "source": SimpleNamespace(component="kubelet", host="node"),
    }
    return SimpleNamespace(**{**fields, **overrides})


def _owned_rs(name, deployment_uid="uid-checkout"):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            owner_references=[
                SimpleNamespace(
                    kind="Deployment", controller=True, uid=deployment_uid, name="any"
                )
            ],
        )
    )


def _api_error(status):
    error = RuntimeError(f"HTTP {status}")
    error.status = status
    return error


def _list_events(events, *, replica_sets=(), deployment_error=None, **params):
    core, apps = MagicMock(), MagicMock()
    core.list_namespaced_event.return_value = SimpleNamespace(items=list(events))
    if deployment_error:
        apps.read_namespaced_deployment.side_effect = deployment_error
    else:
        apps.read_namespaced_deployment.return_value = SimpleNamespace(
            metadata=SimpleNamespace(
                name="checkout-service", namespace="meridian", uid="uid-checkout"
            ),
            spec=SimpleNamespace(
                selector=SimpleNamespace(match_labels={"app": "checkout-service"})
            ),
        )
    apps.list_namespaced_replica_set.return_value = SimpleNamespace(items=list(replica_sets))
    with (
        patch.object(k8s, "get_k8s_api", return_value=core),
        patch.object(k8s, "get_apps_v1_api", return_value=apps),
    ):
        raw = asyncio.run(
            k8s.handle_list_events(k8s.ListEventsParams(namespace="meridian", **params))
        )
    return json.loads(raw)


def _involved(out):
    return [event["involved_object"]["name"] for event in out["events"]]


def test_a_deployments_events_include_those_on_its_pods():
    out = _list_events(
        [
            _event("Deployment", "checkout-service", "ScalingReplicaSet", "09:48:26"),
            _event("Service", "checkout-service", "UpdatedLoadBalancer", "09:48:27"),
            _event("ReplicaSet", "checkout-service-55f67798b8", "SuccessfulCreate", "09:48:28"),
            _event("Pod", "checkout-service-55f67798b8-vzjvn", "Unhealthy", "09:48:29"),
            # An evicted pod's events outlive the pod, so no live-pod list finds them.
            _event("Pod", "checkout-service-5bd845f74d-9xk2p", "Evicted", "09:48:30"),
        ],
        replica_sets=[
            _owned_rs("checkout-service-5bd845f74d"),
            _owned_rs("checkout-service-55f67798b8"),
        ],
        involved_object_name="checkout-service",
    )
    assert [event["reason"] for event in out["events"]] == [
        "Evicted",
        "Unhealthy",
        "SuccessfulCreate",
        "UpdatedLoadBalancer",
        "ScalingReplicaSet",
    ]
    assert out["count"] == out["matched"] == 5
    assert out["truncated"] is False and "partial_result" not in out
    covers = out["scope"]["covers"]
    assert "checkout-service-55f67798b8, checkout-service-5bd845f74d" in covers
    assert "pods those created" in covers


def test_a_deployments_events_exclude_its_neighbours():
    """Names that merely start the same belong to other workloads."""
    out = _list_events(
        [
            _event("Pod", "checkout-service-55f67798b8-vzjvn", "Started"),
            _event("Deployment", "checkout-service-worker", "ScalingReplicaSet"),
            _event("ReplicaSet", "checkout-service-worker-6c9d8f7b5", "SuccessfulCreate"),
            _event("Pod", "checkout-service-worker-6c9d8f7b5-abcde", "Unhealthy"),
            _event("Pod", "checkout-service-55f67798b8-vzjvn-debug", "Unhealthy"),
            _event("Pod", "payment-service-65c7dc88df-tjzs6", "Unhealthy"),
        ],
        replica_sets=[
            _owned_rs("checkout-service-55f67798b8"),
            # Listed by an overlapping selector, controlled by another Deployment.
            _owned_rs("checkout-service-worker-6c9d8f7b5", deployment_uid="uid-worker"),
        ],
        involved_object_name="checkout-service",
    )
    assert _involved(out) == ["checkout-service-55f67798b8-vzjvn"]


def test_a_long_replica_set_name_still_finds_its_pods():
    """The API server cuts a generated name's base to 58 characters."""
    replica_set = "checkout-service-with-a-very-long-descriptive-name-55f67798b8"
    pod = f"{replica_set}-"[:58] + "vzjvn"
    assert len(pod) == 63
    out = _list_events(
        [_event("Pod", pod, "Unhealthy")],
        replica_sets=[_owned_rs(replica_set)],
        involved_object_name="checkout-service",
    )
    assert _involved(out) == [pod]


def test_a_pods_own_name_returns_that_pod_and_says_so():
    pod = "checkout-service-55f67798b8-vzjvn"
    out = _list_events(
        [
            _event("Pod", pod, "Pulled"),
            _event("Deployment", "checkout-service", "ScalingReplicaSet"),
        ],
        deployment_error=_api_error(404),
        involved_object_name=pod,
    )
    assert _involved(out) == [pod]
    assert f"ONLY events on objects named exactly {pod}" in out["scope"]["covers"]
    assert "its pods are NOT included" in out["scope"]["covers"]


def test_an_unreadable_deployment_is_not_reported_as_having_no_pod_events():
    out = _list_events(
        [
            _event("Deployment", "checkout-service", "ScalingReplicaSet"),
            _event("Pod", "checkout-service-55f67798b8-vzjvn", "Unhealthy"),
        ],
        deployment_error=_api_error(403),
        involved_object_name="checkout-service",
    )
    assert _involved(out) == ["checkout-service"]
    assert "could not be read" in out["scope"]["covers"]
    assert "status 403" in out["scope"]["covers"]
    assert "may exist and be missing here" in out["scope"]["covers"]


def test_a_cut_event_list_keeps_the_newest_and_says_it_is_partial():
    out = _list_events(
        [
            _event("Deployment", "checkout-service", "Oldest", "09:00:00"),
            _event("Deployment", "checkout-service", "Newest", "09:48:37"),
            _event("Deployment", "checkout-service", "Middle", "09:30:00"),
        ],
        involved_object_name="checkout-service",
        limit=2,
    )
    assert [event["reason"] for event in out["events"]] == ["Newest", "Middle"]
    assert (out["count"], out["matched"], out["truncated"]) == (2, 3, True)
    assert "newest 2 of 3" in out["partial_result"]
    # The agent's context budget elides the middle of a long result.
    assert list(out)[-1] == "events"


def test_a_scheduler_event_has_its_time():
    """The scheduler leaves first/last_timestamp null. One run was graded on a
    Scheduled time it made up because the tool returned none."""
    scheduled = _event(
        "Pod",
        "checkout-service-55f67798b8-sq68s",
        "Scheduled",
        first_timestamp=None,
        last_timestamp=None,
        event_time=_at("04:01:16"),
    )
    recurring = _event(
        "Pod",
        "checkout-service-55f67798b8-sq68s",
        "FailedScheduling",
        first_timestamp=None,
        last_timestamp=None,
        event_time=_at("04:00:00"),
        series=SimpleNamespace(count=4, last_observed_time=_at("04:02:00")),
    )
    out = _list_events(
        [scheduled, recurring],
        replica_sets=[_owned_rs("checkout-service-55f67798b8")],
        involved_object_name="checkout-service",
    )
    assert [(e["reason"], e["first_timestamp"], e["last_timestamp"]) for e in out["events"]] == [
        ("FailedScheduling", "2026-12-19T04:00:00+00:00", "2026-12-19T04:02:00+00:00"),
        ("Scheduled", "2026-12-19T04:01:16+00:00", "2026-12-19T04:01:16+00:00"),
    ]


def test_an_empty_event_result_is_not_proof_nothing_happened():
    out = _list_events(
        [],
        replica_sets=[_owned_rs("checkout-service-55f67798b8")],
        involved_object_name="checkout-service",
    )
    assert out["count"] == 0 and out["events"] == []
    assert "does not prove it never happened" in out["scope"]["absence"]
    assert "OOM kill shows as a container restart" in out["scope"]["absence"]


def test_the_agent_is_told_what_an_event_search_covers():
    doc = " ".join((k8s.list_events.__doc__ or "").split())
    assert "its ReplicaSets and its pods" in doc and "scope.covers" in doc
    prompt = " ".join(
        (
            Path(__file__).resolve().parents[1]
            / "src/sre_agent/config/prompts/kubernetes_agent_prompt.txt"
        )
        .read_text(encoding="utf-8")
        .split()
    )
    assert "also returns the events on its ReplicaSets and pods" in prompt
    assert "only for the objects `scope.covers` names" in prompt


# --------------------------------------------------------------------------
# A token for one namespace: a refusal is one sentence, and no read needs more
# than the plain `get` such a token has.
# --------------------------------------------------------------------------


def test_a_refusal_is_the_api_servers_sentence_without_the_headers():
    error = SimpleNamespace(
        status=403, reason="Forbidden", headers={"Audit-Id": "abc"},
        body=json.dumps({"message": "nodes is forbidden: cannot list"}),
    )
    assert k8s._why(error) == "(403) nodes is forbidden: cannot list"
    assert k8s._why(SimpleNamespace(status=500, reason="Boom", body="<html>")) == "(500) Boom"
    assert k8s._why(RuntimeError("no route")) == "no route"


def test_status_reads_ask_for_the_object_not_its_status_subresource():
    api = MagicMock()
    api.read_namespaced_pod.side_effect = RuntimeError("read")
    api.read_namespaced_deployment.side_effect = RuntimeError("read")
    api.read_node.side_effect = RuntimeError("read")
    with (
        patch.object(k8s, "get_k8s_api", return_value=api),
        patch.object(k8s, "get_apps_v1_api", return_value=api),
    ):
        outs = [
            asyncio.run(k8s.get_pod_status("p", "ns")),
            asyncio.run(k8s.get_deployment_status("d", "ns")),
            asyncio.run(k8s.get_node_status("n")),
        ]
    assert all(out.endswith("read") for out in outs), outs

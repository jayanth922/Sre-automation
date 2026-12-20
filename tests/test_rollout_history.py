"""The Kubernetes lane's rollout-history read.

Rehearsal 7 (2026-12-20) resolved, but its reflector sent a second round
because "no one diffed revision 14 against revision 15, so it is not
established that this env var is what the rollout changed. Without that diff,
a rollback's effect is predicted rather than evidenced". No tool could read a
previous revision's template, so the second round could not answer it either.
``get_rollout_history`` is that read. What it shows reaches an LLM and the war
room, so redaction is tested at the source.
"""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml

_SPEC_VIEW_PATH = (
    Path(__file__).resolve().parents[1]
    / "services"
    / "edge_mcp_servers"
    / "mcp_servers"
    / "k8s_real"
    / "spec_view.py"
)
_spec = importlib.util.spec_from_file_location("k8s_spec_view_rollout", _SPEC_VIEW_PATH)
spec_view = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = spec_view
_spec.loader.exec_module(spec_view)

DEPLOYMENT_UID = "uid-checkout"


def _env(name, value=None, source=None):
    value_from = None
    if source:
        kind, ref = source.split(":", 1)
        cm_name, key = ref.split("/", 1)
        value_from = SimpleNamespace(
            secret_key_ref=None,
            config_map_key_ref=SimpleNamespace(name=cm_name, key=key)
            if kind == "configMap"
            else None,
            field_ref=None,
            resource_field_ref=None,
        )
    return SimpleNamespace(name=name, value=value, value_from=value_from)


def _container(name="checkout", image="checkout:1.0", env=(), limits=None):
    return SimpleNamespace(
        name=name,
        image=image,
        env=list(env),
        resources=SimpleNamespace(limits=limits or {"cpu": "500m"}, requests={}),
    )


def _rs(name, revision, containers, *, owner_uid=DEPLOYMENT_UID, hash_="h", created="t"):
    annotations = {} if revision is None else {"deployment.kubernetes.io/revision": str(revision)}
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            annotations=annotations,
            labels={"pod-template-hash": hash_},
            creation_timestamp=created,
            owner_references=[
                SimpleNamespace(kind="Deployment", controller=True, uid=owner_uid, name="checkout")
            ],
        ),
        spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(containers=containers))),
        status=SimpleNamespace(replicas=1, ready_replicas=1),
    )


def _deployment(revision="15"):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name="checkout",
            namespace="shop",
            uid=DEPLOYMENT_UID,
            annotations={"deployment.kubernetes.io/revision": revision},
        )
    )


def _history(replica_sets, revision="15", limit=5):
    return spec_view.format_rollout_history(_deployment(revision), replica_sets, limit)


def test_latest_rollout_change_is_named_against_the_revision_before_it():
    out = _history(
        [
            _rs("checkout-a", 13, [_container(env=[_env("ERROR_RATE", "0")])], hash_="aaa"),
            _rs("checkout-b", 14, [_container(env=[_env("ERROR_RATE", "0")])], hash_="bbb"),
            _rs("checkout-c", 15, [_container(env=[_env("ERROR_RATE", "0.6")])], hash_="ccc"),
        ]
    )
    newest, previous, oldest = out["revisions"]
    assert [newest["revision"], previous["revision"], oldest["revision"]] == [15, 14, 13]
    assert newest["current"] is True and previous["current"] is False
    assert newest["previous_revision"] == 14
    assert newest["changes_from_previous"] == [
        {"container": "checkout", "env_changed": {"ERROR_RATE": {"from": "0", "to": "0.6"}}}
    ]
    # Identical templates read as an empty change list: evidence, not silence.
    assert previous["changes_from_previous"] == []
    assert oldest["changes_from_previous"] is None
    # A rollback target is named by hash, since revisions renumber.
    assert previous["pod_template_hash"] == "bbb"
    assert "pod_template_hash" in out["scope"]["renumbering"]


def test_image_env_and_resource_changes_are_all_reported():
    out = _history(
        [
            _rs("a", 1, [_container(image="c:1", env=[_env("A", "1"), _env("GONE", "x")])]),
            _rs(
                "b",
                2,
                [_container(image="c:2", env=[_env("A", "1"), _env("NEW", "y")], limits={"cpu": "1"})],
            ),
        ],
        revision="2",
    )
    change = out["revisions"][0]["changes_from_previous"][0]
    assert change["image"] == {"from": "c:1", "to": "c:2"}
    assert change["env_added"] == {"NEW": "y"}
    assert change["env_removed"] == ["GONE"]
    assert change["limits"] == {"from": {"cpu": "500m"}, "to": {"cpu": "1"}}


def test_a_changed_credential_is_reported_changed_without_either_value():
    out = _history(
        [
            _rs("a", 1, [_container(env=[_env("PAYMENT_API_KEY", "old-secret-value")])]),
            _rs("b", 2, [_container(env=[_env("PAYMENT_API_KEY", "new-secret-value")])]),
        ],
        revision="2",
    )
    rendered = repr(out)
    assert "old-secret-value" not in rendered and "new-secret-value" not in rendered
    change = out["revisions"][0]["changes_from_previous"][0]
    assert change["env_changed"]["PAYMENT_API_KEY"] == {"from": "<redacted>", "to": "<redacted>"}


def test_a_source_change_is_reported_by_source_never_resolved():
    out = _history(
        [
            _rs("a", 1, [_container(env=[_env("MODE", source="configMap:cfg/old")])]),
            _rs("b", 2, [_container(env=[_env("MODE", source="configMap:cfg/new")])]),
        ],
        revision="2",
    )
    change = out["revisions"][0]["changes_from_previous"][0]
    assert change["env_changed"]["MODE"] == {
        "from": "<from configMap:cfg/old>",
        "to": "<from configMap:cfg/new>",
    }


def test_only_this_deployments_replica_sets_count_as_its_history():
    out = _history(
        [
            _rs("mine", 1, [_container()]),
            _rs("theirs", 9, [_container(image="other:1")], owner_uid="uid-other"),
            _rs("unnumbered", None, [_container()]),
        ],
        revision="1",
    )
    assert [rev["replica_set"] for rev in out["revisions"]] == ["mine"]
    assert out["revisions_retained"] == 1
    assert out["unnumbered_replica_sets"] == 1


def test_limit_keeps_the_newest_revisions():
    out = _history([_rs(f"r{n}", n, [_container()]) for n in range(1, 8)], revision="7", limit=3)
    assert [rev["revision"] for rev in out["revisions"]] == [7, 6, 5]
    assert out["revisions_retained"] == 7


def test_no_history_says_so():
    out = _history([], revision="1")
    assert out["revisions"] == []
    assert "no retained ReplicaSet" in out["note"]


def test_the_read_is_namespace_scoped_and_allowed_to_the_cluster_reader():
    from sre_agent.namespace_scope import _NAMESPACE_ARG_TOOLS

    assert "get_rollout_history" in _NAMESPACE_ARG_TOOLS
    config = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / "src" / "sre_agent" / "config" / "agent_config.yaml"
        ).read_text()
    )
    assert "get_rollout_history" in config["agents"]["kubernetes_agent"]["tools"]


def _container_status(restarts, started, ended=None):
    return SimpleNamespace(
        restart_count=restarts,
        state=SimpleNamespace(running=started and SimpleNamespace(started_at=started)),
        last_state=SimpleNamespace(terminated=ended),
    )


def test_a_restart_count_says_when_and_why_the_container_last_stopped():
    """payment-service, 2026-12-20: 2 restarts from a node reboot 8 hours before
    the alert read as an unexplained crash and cost a second round."""
    hour = datetime(2026, 12, 19, 21, 38, 17, tzinfo=timezone.utc)
    ended = SimpleNamespace(
        finished_at=hour, exit_code=255, reason="Error", message="token=hunter2"
    )
    view = spec_view.format_restarts(_container_status(2, hour + timedelta(hours=1), ended))
    assert view == {
        "restart_count": 2,
        "running_since": "2026-12-19T22:38:17+00:00",
        "last_termination": {
            "finished_at": "2026-12-19T21:38:17+00:00",
            "exit_code": 255,
            "reason": "Error",
        },
    }


def test_a_container_that_never_ran_or_never_stopped_has_no_times():
    view = spec_view.format_restarts(_container_status(0, None))
    assert view == {
        "restart_count": 0,
        "running_since": None,
        "last_termination": None,
    }


def test_both_pod_reads_return_the_restart_times():
    server = (_SPEC_VIEW_PATH.parent / "server.py").read_text()
    assert server.count("**format_restarts(") == 2
    assert '"restart_count":' not in server


def test_the_kubernetes_prompt_asks_for_the_history_without_this_scenarios_answer():
    prompt = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "sre_agent"
        / "config"
        / "prompts"
        / "kubernetes_agent_prompt.txt"
    ).read_text()
    assert "get_rollout_history" in prompt
    assert "`last_termination`" in prompt
    # The worked example must not be a benchmark scenario's own fault.
    assert "ERROR_RATE" not in prompt

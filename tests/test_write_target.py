"""A write is refused when the cluster has not saved the credentials for it."""

from types import SimpleNamespace

import pytest

from sre_agent.write_target import missing_write_credentials, saved_target_policy

K8S = {"k8s_api_server": "https://a:6443", "k8s_token": "t"}
GITHUB = {"github_repo": "a/b", "github_token": "t"}


@pytest.mark.parametrize(
    "kind, saved, missing",
    [
        ("restart", K8S, []),
        ("restart", GITHUB, ["Kubernetes API server address", "Kubernetes token"]),
        ("Restart", {**K8S, "k8s_token": " "}, ["Kubernetes token"]),
        ("revert_commit", GITHUB, []),
        ("revert_commit", {"github_repo": "a/b"}, ["GitHub token"]),
        ("code_fix", K8S, ["GitHub repository", "GitHub token"]),
        ("escalate", {}, []),
    ],
)
def test_the_missing_credentials_are_named(monkeypatch, kind, saved, missing):
    # The deployment's own settings never stand in for the cluster's.
    monkeypatch.setenv("EXECUTOR_K8S_API_SERVER", "https://host:6443")
    monkeypatch.setenv("GITHUB_REPO", "host/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "host-token")
    said = missing_write_credentials(kind, SimpleNamespace(credentials=saved))
    assert bool(said) is bool(missing)
    for label in missing:
        assert label in said


def test_no_context_means_no_credentials():
    assert missing_write_credentials("restart", None)


def test_the_plan_shows_the_write_blocked():
    action = SimpleNamespace(action_type="restart", target="web", parameters={})
    allowed, reason = saved_target_policy(SimpleNamespace(credentials={}))(action, "production", 0.1)
    assert allowed is False
    assert "Kubernetes token" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind, params, saved",
    [
        ("scale", {"namespace": "shop", "replicas": 2}, GITHUB),
        ("revert_commit", {"commit_sha": "abc"}, K8S),
    ],
)
async def test_the_gateway_refuses_whatever_the_plan_said(monkeypatch, kind, params, saved):
    from sre_agent import mutation_gateway as gateway

    # Bound writes are covered in test_write_preconditions.py.
    monkeypatch.setattr(gateway, "live_tool_for_action", lambda _action: "scale_deployment")
    context = SimpleNamespace(
        organization_id="o", cluster_id="c", namespace="shop", allowlist=("shop",),
        credentials=saved,
    )
    action = SimpleNamespace(action_type=kind, target="checkout", parameters=params)
    with pytest.raises(gateway.MutationRejected) as refused:
        gateway._verify_scope(action, context)
    assert refused.value.code == "target_not_saved"

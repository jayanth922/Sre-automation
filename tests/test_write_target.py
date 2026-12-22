"""A write is refused when the saved target is not the deployment's."""

from types import SimpleNamespace

import pytest

from sre_agent.write_target import write_target_mismatch


@pytest.mark.parametrize(
    "kind, saved, env, refused",
    [
        ("restart", {}, {}, False),
        ("restart", {"k8s_api_server": "https://a:6443"}, {}, True),
        ("restart", {"k8s_api_server": "https://a:6443/"}, {"EXECUTOR_K8S_API_SERVER": "https://A:6443"}, False),
        ("restart", {"k8s_api_server": "https://a:6443"}, {"EXECUTOR_K8S_API_SERVER": "https://a:443"}, True),
        ("restart", {"k8s_api_server": "https://a:bad"}, {"EXECUTOR_K8S_API_SERVER": "https://a"}, True),
        ("restart", {"github_repo": "a/b"}, {}, False),
        ("revert_commit", {"github_repo": "a/b"}, {"GITHUB_REPO": "A/b"}, False),
        ("revert_commit", {"github_repo": "a/b"}, {"GITHUB_REPO": "a/c"}, True),
        ("code_fix", {"github_repo": "a/b"}, {}, True),
        ("revert_commit", {"k8s_api_server": "https://a"}, {}, False),
        ("escalate", {"k8s_api_server": "https://a", "github_repo": "a/b"}, {}, False),
    ],
)
def test_mismatch(monkeypatch, kind, saved, env, refused):
    for name in ("EXECUTOR_K8S_API_SERVER", "GITHUB_REPO"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert bool(write_target_mismatch(kind, SimpleNamespace(credentials=saved))) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind, params, saved",
    [
        ("scale", {"namespace": "shop", "replicas": 2}, {"k8s_api_server": "https://other"}),
        ("revert_commit", {"commit_sha": "abc"}, {"github_repo": "other/repo"}),
    ],
)
async def test_the_gateway_refuses_whatever_the_plan_said(monkeypatch, kind, params, saved):
    from sre_agent import mutation_gateway as gateway

    monkeypatch.delenv("EXECUTOR_K8S_API_SERVER", raising=False)
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    # Bound writes are covered in test_write_preconditions.py.
    monkeypatch.setattr(gateway, "live_tool_for_action", lambda _action: "scale_deployment")
    context = SimpleNamespace(
        organization_id="o", cluster_id="c", namespace="shop", allowlist=("shop",),
        credentials=saved,
    )
    action = SimpleNamespace(action_type=kind, target="checkout", parameters=params)
    with pytest.raises(gateway.MutationRejected) as refused:
        gateway._verify_scope(action, context)
    assert refused.value.code == "target_mismatch"

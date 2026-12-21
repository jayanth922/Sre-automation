#!/usr/bin/env python3
"""The preflight must grade the credential the agent will actually use.

Settings stores an encrypted per-cluster GitHub PAT, and
`ExecutionContext.from_cluster` reads it. While this check consulted only
`GITHUB_TOKEN`, the Settings page -- whose whole job is telling a new operator
whether their setup is wired -- answered about a different credential: red for
a tenant who configured one correctly, green for a tenant who configured
nothing on a host that happens to export the variable.
"""

from types import SimpleNamespace

import httpx
import pytest

from sre_agent.api.v1 import services
from sre_agent.api.v1.services import (
    _executor_verdict,
    _failure_reason,
    _github_token,
    _github_verdict,
    _llm_verdict,
)


class _Cluster:
    def __init__(self, token):
        self.github_token = token


def test_the_cluster_pat_wins_over_the_process_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "from-the-host")
    assert _github_token(_Cluster("from-settings")) == "from-settings"


def test_the_env_var_is_only_a_fallback(monkeypatch):
    """Single-tenant local runs still work -- `from_environment` is their context."""
    monkeypatch.setenv("GITHUB_TOKEN", "from-the-host")
    assert _github_token(_Cluster(None)) == "from-the-host"


def test_nothing_configured_anywhere_is_no_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert _github_token(_Cluster(None)) is None


def test_a_row_without_the_attribute_does_not_raise(monkeypatch):
    """The check runs against whatever `_load_cluster` returns; it must not 500."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    class _Bare:
        pass

    assert _github_token(_Bare()) is None


def test_a_public_repo_with_no_token_is_not_reported_as_a_working_token():
    """The check said "Repo accessible." with nothing saved, while every one of
    the agent's GitHub calls failed."""
    healthy, detail = _github_verdict(200, saved_token=False, host_token=False)
    assert healthy
    assert "without a token" in detail and "60 requests an hour" in detail

    assert _github_verdict(200, saved_token=True, host_token=True) == (True, "Repo accessible.")
    assert "None is saved for this cluster" in _github_verdict(
        200, saved_token=False, host_token=True
    )[1]


def test_a_missing_repo_without_a_token_might_just_be_private():
    healthy, detail = _github_verdict(404, saved_token=False, host_token=False)
    assert not healthy
    assert "private" in detail


# --- why a probe failed -------------------------------------------------------

def test_a_failure_names_its_cause_not_only_its_class():
    reason = _failure_reason(httpx.ConnectError("[Errno 111] Connection refused"))
    assert reason == "ConnectError: [Errno 111] Connection refused"


def test_an_exception_group_is_reported_by_its_first_leaf():
    group = BaseExceptionGroup("unhandled errors in a TaskGroup", [ValueError("the real cause")])
    assert _failure_reason(group) == "ValueError: the real cause"


def test_credentials_in_a_url_are_masked():
    reason = _failure_reason(RuntimeError("GET https://user:s3cret@prom.example/api failed"))
    assert "s3cret" not in reason
    assert "https://***@prom.example/api" in reason


def test_a_long_message_is_cut_and_an_empty_one_leaves_the_name():
    assert len(_failure_reason(RuntimeError("x" * 500))) < 230
    assert _failure_reason(TimeoutError()) == "TimeoutError"


# --- the write path -----------------------------------------------------------

_ALL_ALLOWED = {
    "get deployments": True,
    "patch deployments": True,
    "list replicasets": True,
    "get pods": True,
    "delete pods": True,
}


def _report(**overrides):
    payload = {"status": "healthy", "allowed_namespaces": ["shop"], "permissions": dict(_ALL_ALLOWED)}
    payload.update(overrides)
    return payload


def test_the_write_path_passes_only_with_the_allow_list_and_every_permission():
    ok, detail = _executor_verdict(_report(), "shop")
    assert ok is True
    assert "patch deployments" in detail


def test_a_namespace_off_the_allow_list_fails_and_names_the_list():
    ok, detail = _executor_verdict(_report(allowed_namespaces=["demo-app"]), "shop")
    assert ok is False
    assert "demo-app" in detail and "shop" in detail


def test_a_denied_permission_fails_and_names_it():
    ok, detail = _executor_verdict(_report(permissions={**_ALL_ALLOWED, "patch deployments": False}), "shop")
    assert ok is False
    assert "patch deployments" in detail
    assert "delete pods" not in detail


def test_an_unreachable_api_fails_with_the_executors_reason():
    ok, detail = _executor_verdict(_report(status="unhealthy", detail="401 Unauthorized"), "shop")
    assert ok is False
    assert "401 Unauthorized" in detail


def test_an_older_executor_without_permissions_is_unknown_not_a_pass():
    ok, _ = _executor_verdict(_report(permissions=None), "shop")
    assert ok is None


def test_an_unreadable_answer_fails():
    assert _executor_verdict(None, "shop")[0] is False


def _cluster(**kw):
    base = dict(id="c1", org_id="o1", namespace="shop")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_the_write_check_asks_the_executor_about_the_clusters_namespace(monkeypatch):
    import sre_agent.execution_context as execution_context
    import sre_agent.executor as executor

    calls = []

    async def fake_builder(context):
        assert context.mcp_endpoints == {"executor": "http://executor/sse"}

        async def caller(tool, args):
            calls.append((tool, args))
            return '{"status": "healthy", "allowed_namespaces": ["shop"], "permissions": {"patch deployments": true}}'

        return caller

    monkeypatch.setattr(execution_context, "operator_mcp_endpoints", lambda: {"executor": "http://executor/sse"})
    monkeypatch.setattr(executor, "build_executor_tool_caller", fake_builder)
    row = await services._check_kubernetes_writes(_cluster())
    assert calls == [("executor_health", {"namespace": "shop"})]
    assert row["name"] == "Kubernetes (writes)"
    assert row["ok"] is True


@pytest.mark.asyncio
async def test_the_write_check_reports_why_the_executor_was_unreachable(monkeypatch):
    import sre_agent.execution_context as execution_context
    import sre_agent.executor as executor

    async def fake_builder(context):
        raise BaseExceptionGroup("unhandled errors", [httpx.ConnectError("Connection refused")])

    monkeypatch.setattr(execution_context, "operator_mcp_endpoints", lambda: {"executor": "http://executor/sse"})
    monkeypatch.setattr(executor, "build_executor_tool_caller", fake_builder)
    row = await services._check_kubernetes_writes(_cluster())
    assert row["ok"] is False
    assert "Connection refused" in row["detail"]


@pytest.mark.asyncio
async def test_the_write_check_fails_without_an_executor_or_a_namespace(monkeypatch):
    import sre_agent.execution_context as execution_context
    import sre_agent.namespace_scope as namespace_scope

    monkeypatch.setattr(execution_context, "operator_mcp_endpoints", lambda: {})
    row = await services._check_kubernetes_writes(_cluster())
    assert row["ok"] is False and "MCP_EXECUTOR_URI" in row["detail"]

    monkeypatch.setattr(namespace_scope, "namespace_required", lambda: True)
    row = await services._check_kubernetes_writes(_cluster(namespace=""))
    assert row["ok"] is False and row["configured"] is False


# --- the model key ------------------------------------------------------------


def test_an_accepted_key_with_a_retired_model_names_the_replacement():
    ok, detail = _llm_verdict(200, model="claude-new", replaced="claude-old", routed=False, saved_key=True)
    assert ok is True
    assert "claude-old is retired" in detail and "claude-new" in detail
    assert "server's own key" not in detail


def test_the_detail_says_when_the_servers_own_key_answered():
    ok, detail = _llm_verdict(200, model=None, replaced=None, routed=True, saved_key=False)
    assert ok is True
    assert "router" in detail and "server's own key answered" in detail


def test_a_rejected_key_and_an_unavailable_model_fail_with_distinct_reasons():
    assert "401" in _llm_verdict(401, model="m", replaced=None, routed=False, saved_key=True)[1]
    ok, detail = _llm_verdict(404, model="claude-x", replaced=None, routed=False, saved_key=True)
    assert ok is False and "claude-x is not available" in detail
    assert _llm_verdict(529, model=None, replaced=None, routed=False, saved_key=True) == (False, "Anthropic responded 529.")


def _llm_client(seen, status=200):
    def handler(request):
        seen.append(request)
        return httpx.Response(status, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_the_model_check_asks_for_the_pinned_model_with_the_saved_key(monkeypatch):
    monkeypatch.delenv("ALLOWED_LLM_MODELS", raising=False)
    monkeypatch.delenv("ALLOWED_LLM_PROVIDERS", raising=False)
    seen = []
    cluster = _cluster(llm_provider="anthropic", llm_model="claude-sonnet-5-5", llm_api_key="sk-ant-saved-0123456789abcdef")
    async with _llm_client(seen) as client:
        row = await services._check_llm(cluster, client)
    assert row["ok"] is True, row
    assert seen[0].url.path == "/v1/models/claude-sonnet-5-5"
    assert seen[0].headers["x-api-key"] == "sk-ant-saved-0123456789abcdef"
    assert "anthropic-version" in seen[0].headers


@pytest.mark.asyncio
async def test_the_model_check_falls_back_to_the_servers_key_as_the_runtime_does(monkeypatch):
    monkeypatch.delenv("ALLOWED_LLM_MODELS", raising=False)
    monkeypatch.delenv("ALLOWED_LLM_PROVIDERS", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-host-0123456789abcdef")
    seen = []
    cluster = _cluster(llm_provider="anthropic", llm_model=None, llm_api_key=None)
    async with _llm_client(seen) as client:
        row = await services._check_llm(cluster, client)
    assert row["ok"] is True, row
    assert seen[0].url.path == "/v1/models"
    assert seen[0].headers["x-api-key"] == "sk-ant-host-0123456789abcdef"
    assert "server's own key answered" in row["detail"]


@pytest.mark.asyncio
async def test_the_model_check_fails_without_a_provider_or_any_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    async with _llm_client([]) as client:
        row = await services._check_llm(_cluster(llm_provider=None), client)
        assert row["ok"] is False and row["configured"] is False
        row = await services._check_llm(_cluster(llm_provider="anthropic", llm_api_key=None), client)
        assert row["ok"] is False and "No API key" in row["detail"]

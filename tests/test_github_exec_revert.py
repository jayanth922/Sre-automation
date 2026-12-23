#!/usr/bin/env python3
"""Tests for github-exec truthful revert outcomes (R11)."""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SERVER = _ROOT / "services" / "edge_mcp_servers" / "mcp_servers" / "github_exec"


@pytest.fixture()
def github_exec(monkeypatch, saved):
    saved(github_repo="acme/demo", github_token="cluster-token")
    monkeypatch.delenv("GITHUB_EXEC_REVERT_LABEL", raising=False)

    # Stub FastMCP so importing server.py does not need the mcp package.
    class _FakeMCP:
        def __init__(self, *args, **kwargs):
            pass

        def tool(self):
            def decorator(fn):
                return fn

            return decorator

    fake_mcp = SimpleNamespace(FastMCP=_FakeMCP)
    # `setitem`, not assignment: `mcp` is a real installed package, and leaving
    # these stubs behind breaks every later test in the session that imports
    # something built on it — `langchain_mcp_adapters` does `from mcp import
    # ClientSession`, so `sre_agent.agent_runtime` stops importing at all.
    monkeypatch.setitem(
        sys.modules, "mcp", SimpleNamespace(server=SimpleNamespace(fastmcp=fake_mcp))
    )
    monkeypatch.setitem(sys.modules, "mcp.server", SimpleNamespace(fastmcp=fake_mcp))
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake_mcp)

    monkeypatch.syspath_prepend(str(_SERVER))
    for name in ("guardrails", "server"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    spec = importlib.util.spec_from_file_location("github_exec_server_r11", _SERVER / "server.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "github_exec_server_r11", module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_create_revert_pr_dry_run(github_exec):
    raw = await github_exec.create_revert_pr("42", dry_run=True)
    payload = json.loads(raw)
    assert payload["status"] == "DRY_RUN"
    assert payload["applied"] is False


@pytest.mark.asyncio
async def test_create_revert_pr_created(github_exec, monkeypatch):
    def fake_gh(args, timeout=60):
        assert args[:3] == ["pr", "revert", "42"]
        return SimpleNamespace(
            returncode=0,
            stdout="https://github.com/acme/demo/pull/99\n",
            stderr="",
        )

    monkeypatch.setattr(github_exec, "_gh", fake_gh)
    raw = await github_exec.create_revert_pr("42", dry_run=False)
    payload = json.loads(raw)
    assert payload["status"] == "CREATED"
    assert payload["applied"] is True
    assert payload["pr_url"] == "https://github.com/acme/demo/pull/99"


@pytest.mark.asyncio
async def test_create_revert_pr_manual_for_sha(github_exec):
    raw = await github_exec.create_revert_pr("abc123def", dry_run=False)
    payload = json.loads(raw)
    assert payload["status"] == "MANUAL_REQUIRED"
    assert payload["applied"] is False
    assert "pr_url" not in payload or not payload.get("pr_url")


@pytest.mark.asyncio
async def test_create_revert_pr_workflow_not_created(github_exec, monkeypatch):
    monkeypatch.setenv("GITHUB_EXEC_REVERT_LABEL", "needs-revert")
    calls = []

    def fake_gh(args, timeout=60):
        calls.append(args)
        if args[1] == "revert":
            return SimpleNamespace(returncode=1, stdout="", stderr="cannot revert")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(github_exec, "_gh", fake_gh)
    raw = await github_exec.create_revert_pr("7", dry_run=False)
    payload = json.loads(raw)
    assert payload["status"] == "WORKFLOW_TRIGGERED"
    assert payload["applied"] is False
    assert payload.get("pr_url") is None


def test_the_child_process_gets_this_clusters_token_and_no_other(github_exec, monkeypatch):
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        monkeypatch.setenv(name, "host-token")
    env = github_exec._credential_env()
    assert env["GH_TOKEN"] == "cluster-token"
    assert "host-token" not in env.values()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials, reason",
    [({}, "no GitHub repository"), ({"github_repo": "acme/demo"}, "no GitHub token")],
)
async def test_a_cluster_without_its_own_credentials_is_refused(
    github_exec, monkeypatch, saved, credentials, reason
):
    monkeypatch.setenv("GITHUB_REPO", "host/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "host-token")
    monkeypatch.setattr(github_exec, "_gh", lambda *a, **k: pytest.fail("gh was run"))
    saved(**credentials)
    payload = json.loads(await github_exec.create_revert_pr("42", dry_run=False))
    assert payload["status"] == "REFUSED"
    assert reason in payload["reason"]

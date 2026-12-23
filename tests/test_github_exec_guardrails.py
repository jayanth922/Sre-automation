#!/usr/bin/env python3
"""Unit tests for the github-exec MCP server guardrails."""

import importlib.util
import sys
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "services"
    / "edge_mcp_servers"
    / "mcp_servers"
    / "github_exec"
    / "guardrails.py"
)
_spec = importlib.util.spec_from_file_location("github_exec_guardrails", _MODULE_PATH)
g = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = g
_spec.loader.exec_module(g)


def test_revert_allowed_with_identifier():
    ok, _ = g.guardrail_check(
        "create_revert_pr", "org/repo", {"identifier": "abc123"}, has_token=True
    )
    assert ok is True


def test_revert_requires_identifier():
    ok, reason = g.guardrail_check("create_revert_pr", "org/repo", {}, has_token=True)
    assert ok is False and "commit_sha or pr_number" in reason


@pytest.mark.parametrize(
    "repo, has_token, reason",
    [
        ("", True, "no GitHub repository"),
        ("org/repo", False, "no GitHub token"),
        ("--repo=x", True, "owner/name"),
        ("org/repo/../other", True, "owner/name"),
    ],
)
def test_an_unusable_target_is_refused(repo, has_token, reason):
    ok, said = g.guardrail_check("comment_on_pr", repo, {"pr_number": 1}, has_token=has_token)
    assert ok is False and reason in said


def test_disallowed_action_refused():
    ok, reason = g.guardrail_check("force_push", "org/repo", {}, has_token=True)
    assert ok is False and "allow-list" in reason


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))

#!/usr/bin/env python3
"""Which repository the read-only GitHub server answers from.

Loaded by path: ``server.py`` needs PyGithub and ``mcp``, which the platform
venv does not have, so the rules live in a dependency-free module beside it.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from sre_agent.mcp_tool_wrapper import server_reported_failure

_SERVER_DIR = (
    Path(__file__).resolve().parents[1]
    / "services/edge_mcp_servers/mcp_servers/github_real"
)
_spec = importlib.util.spec_from_file_location(
    "github_real_repo_access", _SERVER_DIR / "repo_access.py"
)
access = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = access
_spec.loader.exec_module(access)


class GitHubSays(Exception):
    def __init__(self, status):
        super().__init__(f"{status} {{}}")
        self.status = status


class Opener:
    """Stands in for PyGithub: records each lookup, then answers or fails."""

    def __init__(self, fails_with=None):
        self.calls = []
        self._fails_with = fails_with

    def __call__(self, token, repo_name):
        self.calls.append((token, repo_name))
        if self._fails_with is not None:
            raise self._fails_with
        return f"repo:{repo_name}"


def _resolver(opener, static_repo="HOST REPO", static_repo_name="host/private"):
    return access.RepositoryResolver(
        open_repo=opener, static_repo=static_repo, static_repo_name=static_repo_name
    )


def test_a_relayed_repo_without_a_token_is_read_anonymously():
    opener = Opener()
    assert _resolver(opener).resolve(None, "acme/shop") == "repo:acme/shop"
    assert opener.calls == [(None, "acme/shop")]


def test_a_relayed_token_is_used_for_its_own_repo():
    opener = Opener()
    assert _resolver(opener).resolve("pat", "acme/shop") == "repo:acme/shop"
    assert opener.calls == [("pat", "acme/shop")]


def test_the_static_repo_serves_a_deployment_that_relays_nothing():
    assert _resolver(Opener()).resolve(None, None) == "HOST REPO"


def test_a_single_tenant_cluster_naming_the_host_repo_keeps_the_host_credential():
    opener = Opener()
    assert _resolver(opener).resolve(None, "Host/Private") == "HOST REPO"
    assert opener.calls == []


@pytest.mark.parametrize("token", [None, "expired"])
def test_an_unreadable_repo_is_an_error_and_never_another_repo(token):
    """The old fallback answered from the host's repository, so one tenant's
    expired token returned another codebase's commits as evidence."""
    with pytest.raises(access.RepositoryUnavailable, match="acme/shop"):
        _resolver(Opener(GitHubSays(404))).resolve(token, "acme/shop")


def test_nothing_configured_anywhere_says_so():
    with pytest.raises(access.RepositoryUnavailable, match="no repository is set"):
        _resolver(Opener(), static_repo=None).resolve(None, None)


@pytest.mark.parametrize(
    "token, error, expected",
    [
        ("pat", GitHubSays(401), "invalid or expired"),
        ("pat", GitHubSays(404), "token cannot see it"),
        (None, GitHubSays(404), "private and no token is saved"),
        (None, GitHubSays(403), "limit on reads without a token"),
        ("pat", GitHubSays(502), "status 502"),
        (None, ConnectionError("refused"), "could not be reached"),
    ],
)
def test_the_reason_is_specific_and_counts_as_a_tool_failure(token, error, expected):
    """A repository nobody can read is an outage for the investigation, even
    when GitHub's own status for it is the 404 that otherwise means "no such
    commit"."""
    with pytest.raises(access.RepositoryUnavailable, match=expected) as caught:
        _resolver(Opener(error)).resolve(token, "acme/shop")

    text = f"Error: {caught.value}"
    assert server_reported_failure([{"type": "text", "text": text}]) == text
    assert "pat" not in text.replace("cannot", "")


def test_a_failed_lookup_is_not_cached():
    opener = Opener(GitHubSays(502))
    resolver = _resolver(opener)
    for _ in range(2):
        with pytest.raises(access.RepositoryUnavailable):
            resolver.resolve("pat", "acme/shop")
    assert len(opener.calls) == 2


def test_the_cache_is_bounded_and_keyed_by_token():
    opener = Opener()
    resolver = _resolver(opener)
    for token in ("a", "a", "b"):
        resolver.resolve(token, "acme/shop")
    assert opener.calls == [("a", "acme/shop"), ("b", "acme/shop")]
    for n in range(20):
        resolver.resolve("a", f"acme/repo-{n}")
    assert len(resolver._cache) == 8


def test_the_image_ships_the_module():
    """The Dockerfile names each file it copies; one missing is an import error
    only the running container reports."""
    dockerfile = (_SERVER_DIR / "Dockerfile").read_text()
    for module in ("server.py", "payload.py", "repo_access.py"):
        assert f"COPY mcp_servers/github_real/{module} ." in dockerfile

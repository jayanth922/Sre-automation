#!/usr/bin/env python3
"""MCP bearer-authentication and network-exposure regression tests."""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

from sre_agent.mcp_server_tokens import SERVERS, env_name, server_token, write

_ROOT = Path(__file__).resolve().parents[1]
_EDGE_DIR = _ROOT / "services" / "edge_mcp_servers"


def _module():
    # mcp_auth.py does `from relay_credentials import ...` — a flat, same-directory
    # import that resolves naturally in the container (both files copied to the same
    # WORKDIR); add the directory to sys.path here so it resolves the same way in-test.
    if str(_EDGE_DIR) not in sys.path:
        sys.path.insert(0, str(_EDGE_DIR))
    path = _EDGE_DIR / "mcp_auth.py"
    spec = importlib.util.spec_from_file_location("_edge_mcp_auth", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_bearer_auth_accepts_only_its_exact_token(monkeypatch):
    module = _module()
    monkeypatch.setenv("MCP_SERVER_TOKEN", "shared-secret")
    assert module.bearer_authorized(
        [(b"authorization", b"Bearer shared-secret")]
    )
    assert not module.bearer_authorized([])
    assert not module.bearer_authorized(
        [(b"authorization", b"Bearer wrong-secret")]
    )
    assert not module.bearer_authorized(
        [(b"authorization", b"Basic shared-secret")]
    )


def test_unset_token_fails_closed(monkeypatch):
    module = _module()
    monkeypatch.delenv("MCP_SERVER_TOKEN", raising=False)
    assert not module.bearer_authorized(
        [(b"authorization", b"Bearer anything")]
    )


def test_middleware_rejects_before_reaching_mcp_app(monkeypatch):
    module = _module()
    monkeypatch.setenv("MCP_SERVER_TOKEN", "shared-secret")
    reached = []
    sent = []

    async def app(scope, receive, send):
        reached.append(True)

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    asyncio.run(
        module.MCPBearerAuthMiddleware(app)(
            {"type": "http", "headers": []}, receive, send
        )
    )
    assert not reached
    assert sent[0]["status"] == 401
    assert (b"www-authenticate", b"Bearer") in sent[0]["headers"]


def test_every_edge_server_runs_authenticated_transport():
    servers = list(
        (_ROOT / "services" / "edge_mcp_servers" / "mcp_servers").glob("*/server.py")
    )
    assert len(servers) == 8
    for server in servers:
        source = server.read_text()
        assert "run_authenticated(mcp, host=host, port=port)" in source, server
        assert "mcp.run(" not in source, server


def test_compose_ports_are_loopback_only_and_each_server_gets_only_its_token():
    compose = yaml.safe_load((_EDGE_DIR / "docker-compose.yaml").read_text())
    services = compose["services"]
    assert len(services) == len(SERVERS) == 8
    given = []
    for name, service in services.items():
        assert all(port.startswith("127.0.0.1:") for port in service["ports"]), name
        # env_file would hand this container every other server's token too.
        assert "env_file" not in service, name
        env = dict(line.split("=", 1) for line in service["environment"])
        assert "MCP_SERVICE_TOKEN" not in env, name
        given.append(env["MCP_SERVER_TOKEN"])
        assert service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
    assert sorted(given) == sorted(f"${{{env_name(s)}:?required}}" for s in SERVERS)


@pytest.mark.parametrize("dockerfile", sorted(_EDGE_DIR.glob("mcp_servers/*/Dockerfile")))
def test_no_tool_server_runs_as_root(dockerfile):
    text = dockerfile.read_text()
    assert "\nUSER 1000:1000\n" in text
    assert text.index("USER 1000") < text.index("CMD ")
    assert "COPY mcp_runtime.py ." in text


def test_one_servers_token_is_not_anothers():
    tokens = {server_token("secret", name) for name in SERVERS}
    assert len(tokens) == len(SERVERS)
    assert "secret" not in tokens
    with pytest.raises(ValueError):
        server_token("secret", "unknown")
    with pytest.raises(RuntimeError):
        server_token("", "k8s")


def test_the_token_file_keeps_what_an_older_release_needs(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_SERVICE_TOKEN", raising=False)
    platform, edge = tmp_path / "platform.env", tmp_path / "edge.env"
    platform.write_text('MCP_SERVICE_TOKEN="secret"\n')
    edge.write_text("MCP_SERVICE_TOKEN=old\nMCP_SERVER_TOKEN_K8S=stale\nSANDBOX_NAMESPACE=x\n")
    write(platform, edge)
    write(platform, edge)
    lines = edge.read_text().splitlines()
    assert lines[:2] == ["MCP_SERVICE_TOKEN=old", "SANDBOX_NAMESPACE=x"]
    assert lines[2:] == [f"{env_name(s)}={server_token('secret', s)}" for s in SERVERS]
    assert edge.stat().st_mode & 0o077 == 0

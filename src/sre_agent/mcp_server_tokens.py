#!/usr/bin/env python3
"""One access token per MCP tool server, derived from ``MCP_SERVICE_TOKEN``.

The control plane holds the one generated secret and works out each server's
token from it. A tool server is given only its own, so a token read out of the
log server cannot be used to call the one that changes the cluster. There is
nothing to configure: the install scripts call this file, and the Helm chart
computes the same value.

Stdlib-only, so a host without the project's packages can run it:

    python3 src/sre_agent/mcp_server_tokens.py write <platform .env> <edge .env>
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

SERVERS = (
    "k8s", "executor", "metrics", "logs", "runbooks", "github", "github_exec", "sandbox",
)


def server_token(service_token: str, server: str) -> str:
    """SHA-256 over a label naming the server, then the secret.

    A plain hash rather than HMAC because Helm templates have no HMAC. It is
    sound here: the secret is long and random, and the server name comes first,
    so extending one server's token never yields another's.
    """
    if not service_token:
        raise RuntimeError("MCP_SERVICE_TOKEN is required")
    if server not in SERVERS:
        raise ValueError(f"unknown MCP server {server!r}")
    return hashlib.sha256(
        f"sentinel-mcp:{server}:{service_token}".encode("utf-8")
    ).hexdigest()


def env_name(server: str) -> str:
    return f"MCP_SERVER_TOKEN_{server.upper()}"


def _saved(path: Path, name: str) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        key, found, value = line.partition("=")
        if found and key.strip() == name:
            return value.strip().strip("\"'")
    return ""


def write(platform_env: Path, edge_env: Path) -> None:
    """Put every server's token in the tool servers' .env.

    A ``MCP_SERVICE_TOKEN`` line from an older install stays, because rolling
    back to that release needs it. No container is given it.
    """
    secret = os.getenv("MCP_SERVICE_TOKEN", "").strip() or _saved(
        platform_env, "MCP_SERVICE_TOKEN"
    )
    tokens = {env_name(name): server_token(secret, name) for name in SERVERS}
    lines = edge_env.read_text(encoding="utf-8").splitlines() if edge_env.exists() else []
    kept = [
        line for line in lines
        if line.partition("=")[0].strip() not in tokens
    ]
    kept += [f"{name}={value}" for name, value in tokens.items()]
    fd, staged = tempfile.mkstemp(dir=edge_env.parent, prefix=".env.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:  # mkstemp makes it 0600
        handle.write("\n".join(kept) + "\n")
    os.replace(staged, edge_env)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "write":
        sys.exit("usage: mcp_server_tokens.py write <platform .env> <edge .env>")
    write(Path(sys.argv[2]), Path(sys.argv[3]))

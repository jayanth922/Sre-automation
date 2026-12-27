"""Per-cluster credentials relayed over the MCP transport.

One control plane manages many ``Cluster`` rows, and one set of edge MCP
servers (``services/edge_mcp_servers/mcp_servers/*``) works for all of them. So
an edge server holds no credentials of its own: each connection carries the
ones saved for its cluster, as headers next to the tenant identity set by
``ExecutionContext.transport_headers()``. A cluster that saved none gets a
refusal, never another system's answer.

Each server is sent only what it needs (``_CREDENTIALS_BY_SERVER``): the metrics
server has no use for a GitHub token. Each also has its own access token
(``mcp_server_tokens.py``).

See ``services/edge_mcp_servers/relay_credentials.py`` for the receiving side.
It is a separately deployed container that must not import ``sre_agent``, so the
header names are repeated there; a test compares the two lists.
"""

from __future__ import annotations

import base64
import os
from typing import TYPE_CHECKING, Dict, Optional

from ..mcp_server_tokens import server_token

if TYPE_CHECKING:
    from ..execution_context import ExecutionContext

# Must match the constants in services/edge_mcp_servers/relay_credentials.py exactly.
GITHUB_TOKEN_HEADER = "X-Sentinel-Relay-Github-Token"
GITHUB_REPO_HEADER = "X-Sentinel-Relay-Github-Repo"
K8S_API_SERVER_HEADER = "X-Sentinel-Relay-K8s-Api-Server"
K8S_TOKEN_HEADER = "X-Sentinel-Relay-K8s-Token"
# base64 of the PEM text: a header value cannot hold line breaks.
K8S_CA_CERT_HEADER = "X-Sentinel-Relay-K8s-Ca"
NOTION_API_KEY_HEADER = "X-Sentinel-Relay-Notion-Key"
NOTION_DATABASE_ID_HEADER = "X-Sentinel-Relay-Notion-Database"
PROMETHEUS_URL_HEADER = "X-Sentinel-Relay-Prometheus-Url"
LOKI_URL_HEADER = "X-Sentinel-Relay-Loki-Url"
# base64 of the saved JSON: the names of this cluster's own metrics and labels.
METRICS_CONFIG_HEADER = "X-Sentinel-Relay-Metrics-Config"


_GITHUB = ("github_repo", "github_token")
_KUBERNETES = ("k8s_api_server", "k8s_token", "k8s_ca_cert")
_NOTION = ("notion_api_key", "notion_database_id")

# MCP server name -> the saved credentials it is sent. A server missing here
# gets the tenant identity alone.
_CREDENTIALS_BY_SERVER = {
    "k8s": _KUBERNETES,
    "executor": _KUBERNETES,
    "github": _GITHUB,
    "github_exec": _GITHUB,
    "runbooks": _NOTION,
    "metrics": ("prometheus_url", "metrics_config"),
    "logs": ("loki_url",),
}

_HEADER_BY_CREDENTIAL = {
    "github_token": GITHUB_TOKEN_HEADER,
    "github_repo": GITHUB_REPO_HEADER,
    "k8s_api_server": K8S_API_SERVER_HEADER,
    "k8s_token": K8S_TOKEN_HEADER,
    "k8s_ca_cert": K8S_CA_CERT_HEADER,
    "notion_api_key": NOTION_API_KEY_HEADER,
    "notion_database_id": NOTION_DATABASE_ID_HEADER,
    "prometheus_url": PROMETHEUS_URL_HEADER,
    "loki_url": LOKI_URL_HEADER,
    "metrics_config": METRICS_CONFIG_HEADER,
}


def relay_headers(
    server_name: str,
    context: "ExecutionContext",
    *,
    service_token: Optional[str] = None,
) -> Dict[str, str]:
    """Every header for this cluster's connection to one MCP server."""
    secret = service_token or os.getenv("MCP_SERVICE_TOKEN", "").strip()
    # This server's own token; the secret it comes from is never sent.
    headers = dict(context.transport_headers(server_token(secret, server_name)))
    for name in _CREDENTIALS_BY_SERVER.get(server_name, ()):
        value = context.credentials.get(name)
        if not value:
            continue
        if name in ("k8s_ca_cert", "metrics_config"):
            value = base64.b64encode(value.encode("utf-8")).decode("ascii")
        headers[_HEADER_BY_CREDENTIAL[name]] = value
    return headers

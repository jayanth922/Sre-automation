"""Per-request relayed tenant credentials, captured off the MCP transport.

Deliberately dependency-free — this module is copied flat into each edge MCP
server's container image alongside ``mcp_auth.py`` and must never import
``sre_agent`` (a separate, customer-deployed process). Header names here
must match ``src/sre_agent/multitenant/relay_auth.py`` exactly; kept as
duplicated string constants rather than a shared import for that reason.

One Sentinel control plane can manage many ``Cluster`` rows, so a single
edge deployment may be asked to act on behalf of different tenants across
different MCP requests. The bearer-auth ASGI middleware in
``mcp_auth.py`` captures each request's relayed credential headers into a
``contextvar`` here before handing off to the FastMCP app. The transport is
stateless, so the tool runs inside that same request and reads them
back via ``get_relay_credential``. They are the only credentials used: a
cluster that saved none gets a clear refusal, never this server's own.
"""

from __future__ import annotations

import base64
import json
import re
from contextvars import ContextVar
from typing import Dict, Iterable, Optional, Tuple

GITHUB_TOKEN_HEADER = b"x-sentinel-relay-github-token"
GITHUB_REPO_HEADER = b"x-sentinel-relay-github-repo"
K8S_API_SERVER_HEADER = b"x-sentinel-relay-k8s-api-server"
K8S_TOKEN_HEADER = b"x-sentinel-relay-k8s-token"
K8S_CA_CERT_HEADER = b"x-sentinel-relay-k8s-ca"
NOTION_API_KEY_HEADER = b"x-sentinel-relay-notion-key"
NOTION_DATABASE_ID_HEADER = b"x-sentinel-relay-notion-database"
PROMETHEUS_URL_HEADER = b"x-sentinel-relay-prometheus-url"
LOKI_URL_HEADER = b"x-sentinel-relay-loki-url"
METRICS_CONFIG_HEADER = b"x-sentinel-relay-metrics-config"
# Sent with every tenant connection, not only when a credential is relayed.
NAMESPACE_HEADER = b"x-sentinel-namespace"

_RELAY_HEADER_NAMES = {
    GITHUB_TOKEN_HEADER: "github_token",
    GITHUB_REPO_HEADER: "github_repo",
    K8S_API_SERVER_HEADER: "k8s_api_server",
    K8S_TOKEN_HEADER: "k8s_token",
    K8S_CA_CERT_HEADER: "k8s_ca_cert",
    NOTION_API_KEY_HEADER: "notion_api_key",
    NOTION_DATABASE_ID_HEADER: "notion_database_id",
    PROMETHEUS_URL_HEADER: "prometheus_url",
    LOKI_URL_HEADER: "loki_url",
    METRICS_CONFIG_HEADER: "metrics_config",
    NAMESPACE_HEADER: "namespace",
}

_relay_credentials: "ContextVar[Dict[str, str]]" = ContextVar(
    "sentinel_relay_credentials", default={}
)


# W3C Trace Context: version, trace id, parent span id, flags.
_TRACEPARENT = re.compile(rb"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")
_trace_id: "ContextVar[Optional[str]]" = ContextVar("sentinel_trace_id", default=None)


def get_trace_id() -> Optional[str]:
    """The run this request belongs to, for this server's own log lines."""
    return _trace_id.get()


def capture_relay_credentials(headers: Iterable[Tuple[bytes, bytes]]) -> None:
    """Parse one ASGI request's headers into this module's contextvars."""
    parsed: Dict[str, str] = {}
    _trace_id.set(None)
    for name, value in headers:
        if name.lower() == b"traceparent":
            match = _TRACEPARENT.fullmatch(value)
            _trace_id.set(match.group(1).decode() if match else None)
            continue
        key = _RELAY_HEADER_NAMES.get(name.lower())
        if key is not None:
            parsed[key] = value.decode("utf-8", errors="strict")
    _relay_credentials.set(parsed)


def get_relay_credential(name: str) -> Optional[str]:
    """A credential relayed for the in-flight request, if any."""
    return _relay_credentials.get().get(name)


def get_metrics_config() -> Dict[str, str]:
    """What this cluster calls its own metrics and labels; empty if not saved."""
    try:
        saved = json.loads(base64.b64decode(get_relay_credential("metrics_config") or ""))
    except ValueError:
        return {}
    if not isinstance(saved, dict):
        return {}
    return {k: v.strip() for k, v in saved.items() if isinstance(v, str) and v.strip()}

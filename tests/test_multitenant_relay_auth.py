"""Unit tests for the credential relay: src/sre_agent/multitenant/relay_auth.py
(control-plane side) and services/edge_mcp_servers/relay_credentials.py (edge side).
"""
import base64
import importlib.util
from pathlib import Path

import pytest

from sre_agent.mcp_server_tokens import server_token

from sre_agent.execution_context import ExecutionContext
from sre_agent.multitenant import relay_auth

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _service_token(monkeypatch):
    monkeypatch.setenv("MCP_SERVICE_TOKEN", "svc-token")


def _edge_module():
    path = _ROOT / "services" / "edge_mcp_servers" / "relay_credentials.py"
    spec = importlib.util.spec_from_file_location("_edge_relay_credentials", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _context(**credentials):
    return ExecutionContext(
        organization_id="org-1",
        cluster_id="cluster-1",
        mcp_endpoints={"github": "http://edge/github/sse"},
        credentials=credentials,
    )


EVERYTHING = {
    "github_token": "pat-123",
    "github_repo": "acme/widgets",
    "k8s_api_server": "https://k8s.acme.internal",
    "k8s_token": "k8s-tok",
    "k8s_ca_cert": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n",
    "notion_api_key": "notion-key",
    "notion_database_id": "notion-db",
    "prometheus_url": "http://prometheus.acme",
    "loki_url": "http://loki.acme",
    "metrics_config": '{"service_label": " app ", "latency_histogram": "", "request_metric": "web_hits_total"}',
}
_K8S = {"k8s_api_server", "k8s_token", "k8s_ca_cert"}
_GITHUB = {"github_token", "github_repo"}


def _received(server_name, **credentials):
    """What the edge server ends up holding for one connection."""
    headers = relay_auth.relay_headers(server_name, _context(**credentials))
    edge = _edge_module()
    edge.capture_relay_credentials((k.encode(), v.encode()) for k, v in headers.items())
    held = {name: edge.get_relay_credential(name) for name in EVERYTHING}
    return {name: value for name, value in held.items() if value is not None}


def test_every_connection_carries_the_tenant_identity():
    headers = relay_auth.relay_headers("sandbox", _context(**EVERYTHING), service_token="svc-token")
    # The sandbox server's own token, which opens no other server.
    assert headers["Authorization"] == f"Bearer {server_token('svc-token', 'sandbox')}"
    assert headers["X-Sentinel-Organization-ID"] == "org-1"
    assert headers["X-Sentinel-Cluster-ID"] == "cluster-1"


@pytest.mark.parametrize(
    "server_name, names",
    [
        ("k8s", _K8S),
        ("executor", _K8S),
        ("github", _GITHUB),
        ("github_exec", _GITHUB),
        ("runbooks", {"notion_api_key", "notion_database_id"}),
        ("metrics", {"prometheus_url", "metrics_config"}),
        ("logs", {"loki_url"}),
        ("sandbox", set()),
    ],
)
def test_each_server_receives_only_what_it_needs(server_name, names):
    received = _received(server_name, **EVERYTHING)
    assert set(received) == names
    for name in names - {"k8s_ca_cert", "metrics_config"}:
        assert received[name] == EVERYTHING[name]


def test_the_ca_certificate_survives_the_header():
    received = _received("k8s", **EVERYTHING)["k8s_ca_cert"]
    assert "\n" not in received
    assert base64.b64decode(received).decode() == EVERYTHING["k8s_ca_cert"]


def test_the_metrics_server_reads_the_names_the_cluster_saved():
    edge = _edge_module()

    def names(**credentials):
        headers = relay_auth.relay_headers("metrics", _context(**credentials))
        edge.capture_relay_credentials((k.encode(), v.encode()) for k, v in headers.items())
        return edge.get_metrics_config()

    assert names(**EVERYTHING) == {"service_label": "app", "request_metric": "web_hits_total"}
    assert names(prometheus_url="http://prometheus.acme") == {}
    assert names(metrics_config="not json") == {}


def test_a_repository_without_a_token_is_still_relayed():
    """A public repository can be read anonymously."""
    assert _received("github", github_repo="acme/widgets") == {"github_repo": "acme/widgets"}


def test_a_relayed_server_name_is_one_the_control_plane_connects_to():
    from sre_agent.execution_context import _MCP_ENDPOINT_ENV

    assert set(relay_auth._CREDENTIALS_BY_SERVER) <= set(_MCP_ENDPOINT_ENV)


# ── edge side ─────────────────────────────────────────────────────────────

def test_edge_headers_match_control_plane_header_names():
    edge = _edge_module()
    names = [name for name in vars(relay_auth) if name.endswith("_HEADER")]
    assert names
    for name in names:
        assert getattr(relay_auth, name).lower().encode() == getattr(edge, name), name


def test_capture_and_get_relay_credential_roundtrip():
    edge = _edge_module()
    edge.capture_relay_credentials(
        [
            (b"x-sentinel-relay-github-token", b"pat-123"),
            (b"X-Sentinel-Relay-Github-Repo", b"acme/widgets"),
            (b"content-type", b"application/json"),
        ]
    )
    assert edge.get_relay_credential("github_token") == "pat-123"
    assert edge.get_relay_credential("github_repo") == "acme/widgets"
    assert edge.get_relay_credential("k8s_token") is None


def test_capture_relay_credentials_resets_between_connections():
    edge = _edge_module()
    edge.capture_relay_credentials([(b"x-sentinel-relay-github-token", b"pat-123")])
    assert edge.get_relay_credential("github_token") == "pat-123"
    edge.capture_relay_credentials([])
    assert edge.get_relay_credential("github_token") is None


# ── edge server wiring (source-level, mirrors test_mcp_auth.py's style) ────

def test_mcp_auth_middleware_captures_relay_credentials():
    source = (_ROOT / "services" / "edge_mcp_servers" / "mcp_auth.py").read_text()
    assert "capture_relay_credentials(" in source
    assert "import capture_relay_credentials" in source


def test_github_real_server_prefers_relayed_repo():
    source = (_ROOT / "services" / "edge_mcp_servers" / "mcp_servers" / "github_real" / "server.py").read_text()
    assert "_active_repo(" in source
    assert "get_relay_credential" in source


def test_kubernetes_servers_use_the_saved_api_client():
    servers = _ROOT / "services" / "edge_mcp_servers" / "mcp_servers"
    for name in ("k8s_real", "executor_real"):
        source = (servers / name / "server.py").read_text()
        assert "saved_api_client(" in source
        for fallback in ("load_incluster_config", "load_kube_config"):
            assert fallback not in source
        dockerfile = (servers / name / "Dockerfile").read_text()
        for module in ("k8s_target.py", "telemetry_target.py", "tenant_url.py"):
            assert module in dockerfile


def test_all_relay_dockerfiles_copy_relay_credentials_module():
    dockerfiles = list(
        (_ROOT / "services" / "edge_mcp_servers" / "mcp_servers").glob("*/Dockerfile")
    )
    assert dockerfiles
    for dockerfile in dockerfiles:
        source = dockerfile.read_text()
        assert "COPY relay_credentials.py ." in source, dockerfile


def test_a_server_the_platform_does_not_know_gets_no_headers_at_all():
    """No token is derived for it, so nothing is sent rather than a guess."""
    with pytest.raises(ValueError, match="unknown MCP server"):
        relay_auth.relay_headers("some_new_server", _context(**EVERYTHING))

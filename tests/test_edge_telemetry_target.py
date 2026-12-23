"""The metrics and logs servers read the Prometheus or Loki each cluster saved.

One server process answers for every cluster, so the danger is a mix-up: one
tenant's evidence read from another's system, or from the deployment's own.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest
import relay_credentials
import requests
import telemetry_target

class PrometheusConnect:
    """What matters here of prometheus-api-client 0.7.2, which only the edge
    image installs: it mounts its own adapter on the session it is given."""

    def __init__(self, url, session):
        self.url, self._session = url, session
        session.mount(url, requests.adapters.HTTPAdapter(max_retries=3))

    def _get(self, path, params=None):
        return self._session.request(method="GET", url=f"{self.url}{path}", params=params)

    def check_prometheus_connection(self):
        return self._get("/").ok

    def all_metrics(self):
        return self._get("/api/v1/label/__name__/values").json()["data"]

    def custom_query(self, query, params=None):
        response = self._get("/api/v1/query", {"query": query, **(params or {})})
        return response.json()["data"]["result"]

    def custom_query_range(self, query, start_time, end_time, step, params=None):
        return self._get("/api/v1/query_range", {"query": query}).json()["data"]["result"]


try:
    import prometheus_api_client  # noqa: F401
except ModuleNotFoundError:
    sys.modules["prometheus_api_client"] = types.SimpleNamespace(
        PrometheusConnect=PrometheusConnect
    )

_SERVERS = Path(__file__).resolve().parents[1] / "services/edge_mcp_servers/mcp_servers"


def _load(name):
    path = _SERVERS / name / "server.py"
    spec = importlib.util.spec_from_file_location(f"{name}_target", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prom, loki = _load("prometheus_real"), _load("loki_real")


@contextlib.contextmanager
def cluster(**saved):
    """A request carrying what one cluster saved, as the middleware binds it."""
    token = relay_credentials._relay_credentials.set(saved)
    try:
        yield
    finally:
        relay_credentials._relay_credentials.reset(token)


@pytest.fixture
def asked(monkeypatch):
    """Every request sent, answered with an empty success."""
    sent = []

    def send(_adapter, request, **_kwargs):
        sent.append(request)
        response = requests.Response()
        response.status_code, response.request, response.url = 200, request, request.url
        response._content = json.dumps(
            {"status": "success", "data": {"resultType": "vector", "result": [], "groups": []}}
        ).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setenv("PROMETHEUS_URL", "http://deployment.example")
    monkeypatch.setenv("LOKI_URL", "http://deployment.example")
    telemetry_target._targets.clear()
    return sent


def hosts(sent):
    return {request.url.split("/")[2] for request in sent}


METRIC_TOOLS = {
    "get_metric": lambda: prom.get_metric("up", "now"),
    "get_metric_range": lambda: prom.get_metric_range("up", "10m", "now"),
    "get_golden_signals": lambda: prom.get_golden_signals("checkout", "shop", "now"),
    "get_alert_rule": lambda: prom.get_alert_rule("High"),
    "list_metric_names": lambda: prom.list_metric_names(),
    "validate_promql_syntax": lambda: prom.validate_promql_syntax("up"),
    "check_prometheus_health": lambda: prom.check_prometheus_health(),
}


@pytest.mark.parametrize("tool", METRIC_TOOLS)
def test_each_metrics_tool_reads_the_saved_prometheus(asked, tool):
    with cluster(prometheus_url="http://a.example/prefix"):
        asyncio.run(METRIC_TOOLS[tool]())
    assert hosts(asked) == {"a.example"}
    assert all("/prefix/api/" in r.url for r in asked)


@pytest.mark.parametrize("tool", METRIC_TOOLS)
def test_a_refused_prometheus_is_reported_and_nothing_else_is_read(asked, tool):
    with cluster(prometheus_url="http://169.254.169.254"):
        try:
            said = asyncio.run(METRIC_TOOLS[tool]())
        except telemetry_target.RefusedTargetError as exc:
            said = str(exc)
    assert "metadata address" in said
    assert asked == []


def test_logs_come_from_the_saved_loki(asked):
    with cluster(loki_url="http://a.example/loki-prefix"):
        loki._get_json(loki.LOKI_LABELS_ENDPOINT, {})
        loki._fetch_logs('{app="x"}', 10, "1h", None)
    assert hosts(asked) == {"a.example"}
    assert asked[0].url.startswith("http://a.example/loki-prefix/loki/api/v1/labels")


def test_a_refused_loki_is_reported_and_nothing_else_is_read(asked):
    with cluster(loki_url="http://localhost:3100"):
        with pytest.raises(requests.exceptions.RequestException, match="own machine"):
            loki._fetch_logs('{app="x"}', 10, "1h", None)
    assert asked == []


def test_concurrent_requests_do_not_mix_clusters(asked):
    async def one(name):
        with cluster(prometheus_url=f"http://{name}.example"):
            await asyncio.sleep(0)
            await prom.get_metric(f"metric_{name}", "now")

    async def both():
        await asyncio.gather(*(one(name) for name in ("a", "b") * 5))

    asyncio.run(both())
    assert len(asked) == 10
    for request in asked:
        name = request.url.split("//")[1][0]
        assert f"metric_{name}" in request.url


@pytest.mark.parametrize("tool", METRIC_TOOLS)
def test_a_cluster_that_saved_no_prometheus_is_told_so(asked, tool):
    with cluster():
        try:
            said = asyncio.run(METRIC_TOOLS[tool]())
        except telemetry_target.RefusedTargetError as exc:
            said = str(exc)
    assert "No Prometheus URL is saved" in said
    assert asked == []


def test_a_cluster_that_saved_no_loki_is_told_so(asked):
    with cluster():
        with pytest.raises(requests.exceptions.RequestException, match="No Loki URL is saved"):
            loki._fetch_logs('{app="x"}', 10, "1h", None)
    assert asked == []


def test_a_login_in_the_url_is_sent_as_a_header_and_not_shown(asked):
    with cluster(prometheus_url="http://bob:p%40ss@a.example"):
        target = telemetry_target.saved_target("prometheus_url")
        asyncio.run(prom.get_alert_rule("High"))
    assert target.url == "http://a.example"
    assert asked[0].headers["Authorization"] == requests.auth._basic_auth_str("bob", "p@ss")


def test_the_prometheus_client_keeps_the_guard(asked):
    """Its constructor mounts an ordinary adapter for the URL it is given."""
    with cluster(prometheus_url="http://a.example"):
        client = prom.get_prom_client()
    adapter = client._session.get_adapter("http://a.example/api/v1/query")
    assert isinstance(adapter, telemetry_target._CheckedAdapter)


def test_the_target_cache_is_bounded(asked):
    for n in range(telemetry_target._CACHE_MAX * 2):
        with cluster(loki_url=f"http://t{n}.example"):
            assert telemetry_target.saved_target("loki_url").url == f"http://t{n}.example"
    assert len(telemetry_target._targets) == telemetry_target._CACHE_MAX

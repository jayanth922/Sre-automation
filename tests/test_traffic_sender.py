"""Finding who sends the traffic, not just that a client did.

Incident fae9a83b (2026-12-20) explained a wave of 404s correctly and blamed
"a client or client population". The address was in the logs it had read, but
no tool call could turn it into a workload, so the handoff named nobody.
"""

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from sre_agent.agent_state import (
    AFFECTED_SERVICE_RULE,
    FAULT_MODES,
    ReflectorAnalysis,
)

ROOT = Path(__file__).resolve().parents[1]
PROMPTS = ROOT / "src" / "sre_agent" / "config" / "prompts"
SERVER = ROOT / "services" / "edge_mcp_servers" / "mcp_servers" / "k8s_real"


@pytest.fixture()
def server(monkeypatch):
    # The client library lives in the server's image, not in the test install.
    kubernetes = types.ModuleType("kubernetes")
    kubernetes.client = types.ModuleType("kubernetes.client")
    for attr in (
        "ApiClient",
        "AppsV1Api",
        "Configuration",
        "CoreV1Api",
        "NetworkingV1Api",
    ):
        setattr(kubernetes.client, attr, lambda *args, **kwargs: SimpleNamespace())
    kubernetes.config = types.ModuleType("kubernetes.config")
    for attr in ("load_incluster_config", "load_kube_config"):
        setattr(kubernetes.config, attr, lambda *args, **kwargs: None)
    rest = types.ModuleType("kubernetes.client.rest")
    rest.ApiException = type("ApiException", (Exception,), {})
    for name, module in (
        ("kubernetes", kubernetes),
        ("kubernetes.client", kubernetes.client),
        ("kubernetes.config", kubernetes.config),
        ("kubernetes.client.rest", rest),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.syspath_prepend(str(SERVER))
    for name in ("spec_view", "k8s_server_pod_ip"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location(
        "k8s_server_pod_ip", SERVER / "server.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("spec_view", None)


def _list_pods(server, monkeypatch, **arguments):
    calls = []

    def list_namespaced_pod(namespace, **filters):
        calls.append((namespace, filters))
        return SimpleNamespace(items=[])

    monkeypatch.setattr(
        server,
        "get_k8s_api",
        lambda: SimpleNamespace(list_namespaced_pod=list_namespaced_pod),
    )
    result = asyncio.run(server.list_pods(namespace="demo-app", **arguments))
    return json.loads(result), calls


def test_a_pod_is_looked_up_by_its_address(server, monkeypatch):
    result, calls = _list_pods(server, monkeypatch, pod_ip=" 10.42.0.7 ")

    assert calls == [
        ("demo-app", {"label_selector": None, "field_selector": "status.podIP=10.42.0.7"})
    ]
    assert result["count"] == 0


def test_a_label_lookup_is_unchanged(server, monkeypatch):
    _, calls = _list_pods(server, monkeypatch, label_selector="app=checkout-service")

    assert calls == [("demo-app", {"label_selector": "app=checkout-service"})]


@pytest.mark.parametrize("value", ["10.42.0.7,status.phase=Running", "any", "10.42.0.0/16"])
def test_only_one_plain_address_reaches_the_field_selector(server, monkeypatch, value):
    with pytest.raises(ValueError, match="pod_ip"):
        _list_pods(server, monkeypatch, pod_ip=value)


def test_the_diagnosis_names_the_service_the_cause_is_in():
    description = ReflectorAnalysis.model_fields["affected_service"].description
    assert AFFECTED_SERVICE_RULE in description


def test_the_lanes_are_told_how_to_follow_an_address():
    logs = (PROMPTS / "logs_agent_prompt.txt").read_text()
    kubernetes = (PROMPTS / "kubernetes_agent_prompt.txt").read_text()

    assert "client\naddresses on the access-log lines" in logs
    assert "is a hop, not the sender" in logs
    assert "pod_ip=" in kubernetes


def test_the_guidance_gives_away_no_scenarios_answer():
    texts = [AFFECTED_SERVICE_RULE] + [p.read_text() for p in PROMPTS.glob("*.txt")]
    for text in texts:
        assert "load-generator" not in text
        assert "item-999" not in text
    for mode in FAULT_MODES:
        assert mode not in AFFECTED_SERVICE_RULE.replace("latency", ""), mode

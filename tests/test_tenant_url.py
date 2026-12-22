"""URLs a tenant saves: which ones Sentinel calls, and what it sends them.

The servers here are real sockets on 127.0.0.1, reached by faking only the
name lookup, so the guard is tested where it acts: at the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

from sre_agent import tenant_http, tenant_url
from sre_agent.cluster_context import UnauthorizedLLMConfigError, model_endpoint
from sre_agent.tenant_url import (
    UnsafeTenantURLError,
    check_resolved,
    check_tenant_url,
    url_origin,
)

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = "93.184.216.34"


def test_the_edge_servers_use_the_same_rules():
    copy = ROOT / "services" / "edge_mcp_servers" / "tenant_url.py"
    assert copy.read_text() == Path(tenant_url.__file__).read_text()


@pytest.mark.parametrize(
    "url",
    [
        "http://prometheus.monitoring.svc:9090",
        "https://prom.example.com/prefix/",
        "http://10.1.2.3:9090",
        "http://192.168.1.4",
        "http://host.docker.internal:9090",
        "http://[2606:4700::1111]:3100",
    ],
)
def test_ordinary_urls_are_accepted(url):
    assert check_tenant_url(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "prometheus:9090",
        "file:///etc/passwd",
        "gopher://example.com",
        "http://",
        "http://127.0.0.1:9090",
        "http://127.1",
        "http://2130706433",
        "http://0x7f.0.0.1",
        "http://0.0.0.0",
        "http://localhost:9090",
        "http://LOCALHOST.",
        "http://api.localhost",
        "http://[::1]",
        "http://[::ffff:127.0.0.1]",
        "http://[::ffff:169.254.169.254]",
        "http://[64:ff9b::a9fe:a9fe]",
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal",
        "http://100.100.100.200",
        "http://[fd00:ec2::254]",
        "http://224.0.0.1",
        "http://user:pw@example.com",
        "http://example.com/?x=1",
        "http://example.com/#x",
        "http://example.com\\@127.0.0.1",
        "http://exa mple.com",
        "http://example.com\r\nX-Header: 1",
        "http://ex\u00e4mple.com",
        "http://example.com:99999",
    ],
)
def test_unsafe_urls_are_refused(url):
    with pytest.raises(UnsafeTenantURLError):
        check_tenant_url(url)


def test_a_refusal_never_repeats_the_url():
    with pytest.raises(UnsafeTenantURLError) as refused:
        check_tenant_url("http://bob:hunter2@localhost", "Loki URL", login_allowed=True)
    assert "hunter2" not in str(refused.value) and "Loki URL" in str(refused.value)


def test_operator_settings(monkeypatch):
    monkeypatch.setenv("SENTINEL_TENANT_URL_ALLOWED_HOSTS", "localhost, 127.0.0.1")
    assert check_tenant_url("http://localhost:9090")
    assert check_resolved("localhost", ["127.0.0.1"])
    monkeypatch.setenv("SENTINEL_TENANT_URL_DENY_PRIVATE", "true")
    with pytest.raises(UnsafeTenantURLError):
        check_tenant_url("http://10.1.2.3")
    with pytest.raises(UnsafeTenantURLError):
        check_resolved("prom.example.com", ["10.1.2.3"])
    assert check_resolved("prom.example.com", [PUBLIC])


def test_one_bad_address_refuses_the_name():
    with pytest.raises(UnsafeTenantURLError):
        check_resolved("prom.example.com", [PUBLIC, "127.0.0.1"])


def test_origins():
    assert url_origin("https://a.example") == url_origin("https://A.example.:443/v1")
    assert url_origin("https://a.example") != url_origin("http://a.example")
    assert url_origin("http://a.example:1") != url_origin("http://a.example:2")
    assert url_origin("http://a.example:99999") == ("", "", 0)


# -- the model endpoint -------------------------------------------------------


def test_model_endpoint(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-deployment")
    assert model_endpoint(None, None) is None
    assert model_endpoint("https://llm.example/v1/", "k") == "https://llm.example"
    for url, key in (("https://llm.example", None), ("http://localhost:1", "k")):
        with pytest.raises(UnauthorizedLLMConfigError):
            model_endpoint(url, key)


# -- at the connection --------------------------------------------------------


@contextlib.contextmanager
def server(status=200, headers=(), body=b'{"status": "success", "data": []}'):
    """A real server on 127.0.0.1 that records what it received."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            length = int(self.headers.get("content-length") or 0)
            seen.append((self.path, dict(self.headers), self.rfile.read(length)))
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield types.SimpleNamespace(port=httpd.server_port, seen=seen)
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def dns(monkeypatch):
    """Answers for host names, in order; the last one repeats."""
    real, answers, lookups = socket.getaddrinfo, {}, []

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in answers:
            return real(host, port, *args, **kwargs)
        lookups.append(name)
        queue = answers[name]
        address = queue.pop(0) if len(queue) > 1 else queue[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    answers["lookups"] = lookups
    return answers


@pytest.fixture
def loopback_allowed(monkeypatch):
    """Let the fake public name reach the test's own server."""
    monkeypatch.setenv("SENTINEL_TENANT_URL_ALLOWED_HOSTS", "tenant.example")


@pytest.fixture
def operator_secrets(monkeypatch, tmp_path):
    """What the operator's environment would add to an ordinary client."""
    netrc = tmp_path / "netrc"
    netrc.write_text("default login operator password operator-secret\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://operator:operator-secret@127.0.0.1:9")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Operator: operator-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "operator-secret")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "operator-secret")


async def _get(url):
    async with tenant_http.tenant_client(5) as client:
        return await client.get(url)


def _edge_get(url):
    import telemetry_target

    return telemetry_target.CheckedSession(None).get(url, timeout=5)


@pytest.fixture(params=["control plane", "edge"])
def get(request):
    if request.param == "edge":
        return _edge_get
    return lambda url: asyncio.run(_get(url))


def test_a_name_that_resolves_to_this_machine_is_refused(get, dns):
    dns["tenant.example"] = ["127.0.0.1"]
    with server() as target:
        with pytest.raises(Exception, match="own machine"):
            get(f"http://tenant.example:{target.port}/")
        assert target.seen == []


def test_the_checked_address_is_the_one_connected_to(get, dns, monkeypatch):
    """DNS rebinding: a good answer for the check, then a bad one."""
    dns["tenant.example"] = [PUBLIC, "127.0.0.1"]
    connected = []

    def connect(_self, address):
        connected.append(address[0])
        raise ConnectionRefusedError("stop here")

    monkeypatch.setattr(socket.socket, "connect", connect)
    if get is not _edge_get:
        import anyio

        async def connect_tcp(remote_host, *_args, **_kwargs):
            connected.append(remote_host)
            raise ConnectionRefusedError("stop here")

        monkeypatch.setattr(anyio, "connect_tcp", connect_tcp)
    with pytest.raises(Exception):  # noqa: B017 - only where it went matters
        get("http://tenant.example:8123/")
    assert connected == [PUBLIC]
    assert dns["lookups"] == ["tenant.example"]


def test_a_redirect_is_refused(get, dns, loopback_allowed):
    dns["tenant.example"] = ["127.0.0.1"]
    with server() as other:
        elsewhere = [("location", f"http://127.0.0.1:{other.port}/")]
        with server(status=302, headers=elsewhere) as target:
            with pytest.raises(Exception, match="redirect"):
                get(f"http://tenant.example:{target.port}/")
        assert other.seen == []


def test_nothing_of_the_operators_is_sent(get, dns, loopback_allowed, operator_secrets):
    dns["tenant.example"] = ["127.0.0.1"]
    with server() as target:
        assert get(f"http://tenant.example:{target.port}/").status_code == 200
        [(_path, headers, _body)] = target.seen
    assert "operator" not in json.dumps(headers)


# -- model clients ------------------------------------------------------------

MESSAGE = json.dumps(
    {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-4-5",
        "content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn",
        "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
    }
).encode()


def _model(transport, base_url):
    if transport == "litellm":
        from langchain_litellm import ChatLiteLLM

        return tenant_http.guard_litellm(
            ChatLiteLLM(
                model="anthropic/claude-haiku-4-5", api_key="tenant-key",
                api_base=base_url, max_retries=0,
            )
        )
    from langchain_anthropic import ChatAnthropic

    return tenant_http.guard_anthropic(
        ChatAnthropic(
            model="claude-haiku-4-5", api_key="tenant-key", base_url=base_url, max_retries=0
        )
    )


def _ask(model, how):
    return model.invoke("hi") if how == "sync" else asyncio.run(model.ainvoke("hi"))


models = pytest.mark.parametrize("transport", ["litellm", "anthropic"])
ways = pytest.mark.parametrize("how", ["sync", "async"])


@models
@ways
def test_a_model_call_reaches_the_saved_host_with_only_its_key(
    transport, how, dns, loopback_allowed, operator_secrets
):
    dns["tenant.example"] = ["127.0.0.1"]
    with server(body=MESSAGE) as target:
        reply = _ask(_model(transport, f"http://tenant.example:{target.port}"), how)
        [(path, headers, _body)] = target.seen
    assert reply.content == "hello"
    assert path.split("?")[0] == "/v1/messages"
    lowered = {name.lower(): value for name, value in headers.items()}
    assert lowered["x-api-key"] == "tenant-key" and "anthropic-version" in lowered
    assert "operator" not in json.dumps(headers)


@models
@ways
def test_a_model_host_that_resolves_to_this_machine_is_refused(transport, how, dns):
    dns["tenant.example"] = ["127.0.0.1"]
    with server(body=MESSAGE) as target:
        with pytest.raises(Exception, match="own machine"):
            _ask(_model(transport, f"http://tenant.example:{target.port}"), how)
        assert target.seen == []


@models
@ways
def test_a_model_redirect_does_not_take_the_key(transport, how, dns, loopback_allowed):
    dns["tenant.example"] = ["127.0.0.1"]
    with server(body=MESSAGE) as other:
        elsewhere = [("location", f"http://127.0.0.1:{other.port}/v1/messages")]
        with server(status=307, headers=elsewhere) as target:
            with pytest.raises(Exception, match="redirect"):
                _ask(_model(transport, f"http://tenant.example:{target.port}"), how)
        assert other.seen == []


def test_litellm_stays_guarded_when_it_rebuilds_its_client():
    guarded = _model("litellm", "http://tenant.example").client
    guards = tenant_http._transports(httpx)
    assert isinstance(guarded._async.create_client(timeout=1)._transport, guards[0])
    assert isinstance(guarded._sync.create_client()._transport, guards[1])

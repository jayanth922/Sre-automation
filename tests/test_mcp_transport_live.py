"""The real client against the real server runtime, over a real socket.

What is proved here cannot be read off the source: that a stateless request
keeps its own cluster's credentials while others run beside it, that a tool's
failure arrives as an MCP error, and that a token opens one server only.
"""

import ast
import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest

from sre_agent import mcp_tool_wrapper as wrapper
from sre_agent.execution_context import (
    _MCP_ENDPOINT_ENV,
    ExecutionContext,
    operator_mcp_endpoints,
)
from sre_agent.investigation_write_guard import (
    ToolNotAuthorizedError,
    remediation_only_tools,
    wrap_tool_with_write_guard,
)
from sre_agent.mcp_server_tokens import server_token

pytest.importorskip("mcp.server.fastmcp")
import mcp_runtime  # noqa: E402
from mcp_auth import MCPBearerAuthMiddleware  # noqa: E402
from relay_credentials import get_relay_credential, get_trace_id  # noqa: E402

EDGE = Path(__file__).resolve().parents[1] / "services/edge_mcp_servers/mcp_servers"
SECRET = "platform-secret"


def _server():
    mcp = mcp_runtime.EdgeMCP("test", host="0.0.0.0", port=0, status_field=True)

    @mcp.tool(annotations=mcp_runtime.READ_ONLY)
    async def whoami(pause: float = 0.0) -> str:
        """Who this request is for, before and after others had a turn."""
        before = get_relay_credential("k8s_token")
        await asyncio.sleep(pause)
        return json.dumps(
            {"before": before, "after": get_relay_credential("k8s_token"), "trace": get_trace_id()}
        )

    @mcp.tool(annotations=mcp_runtime.READ_ONLY)
    def answer(text: str) -> str:
        """Say this."""
        return text

    @mcp.tool(annotations=mcp_runtime.WRITE)
    async def brand_new_write() -> str:
        """A write nobody added to the executor's map."""
        return "written"

    return mcp


@pytest.fixture(scope="module")
def url():
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    patch = pytest.MonkeyPatch()
    patch.setenv("MCP_SERVER_TOKEN", server_token(SECRET, "executor"))
    server = uvicorn.Server(
        uvicorn.Config(
            MCPBearerAuthMiddleware(_server().streamable_http_app()),
            host="127.0.0.1", port=port, log_level="error",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(10)
    patch.undo()


@pytest.fixture
def cluster(url, monkeypatch):
    monkeypatch.setenv("MCP_SERVICE_TOKEN", SECRET)
    for name in _MCP_ENDPOINT_ENV.values():
        monkeypatch.delenv(name, raising=False)
    # An address saved before the move to /mcp still works.
    monkeypatch.setenv("MCP_EXECUTOR_URI", url.replace("/mcp", "/sse"))

    def make(name):
        return ExecutionContext(
            organization_id="org", cluster_id=name,
            mcp_endpoints=operator_mcp_endpoints(),
            credentials={"k8s_token": f"token-of-{name}"},
        )

    return make


def _text(result):
    return result if isinstance(result, str) else result[0]["text"]


def test_clusters_calling_at_once_never_see_each_others_credentials(cluster):
    from sre_agent.executor import build_executor_tool_caller

    async def body():
        names = [f"c{i}" for i in range(12)]
        callers = await asyncio.gather(*(build_executor_tool_caller(cluster(n)) for n in names))

        async def ask(name, caller, turn):
            seen = json.loads(_text(await caller("whoami", {"pause": 0.02 * (turn % 3)})))
            assert seen["before"] == seen["after"] == f"token-of-{name}"

        await asyncio.gather(
            *(ask(n, c, i + t) for t in range(4) for i, (n, c) in enumerate(zip(names, callers)))
        )

    asyncio.run(body())


def test_the_trace_reaches_the_server(cluster):
    sdk = pytest.importorskip("opentelemetry.sdk.trace")
    from sre_agent.executor import build_executor_tool_caller

    async def body():
        caller = await build_executor_tool_caller(cluster("a"))
        with sdk.TracerProvider().get_tracer("t").start_as_current_span("run") as span:
            seen = json.loads(_text(await caller("whoami", {})))
        assert seen["trace"] == f"{span.get_span_context().trace_id:032x}"
        assert json.loads(_text(await caller("whoami", {})))["trace"] is None

    asyncio.run(body())


def test_a_failure_is_an_mcp_error_and_the_executor_still_reads_it(cluster):
    from langchain_core.tools import ToolException

    from sre_agent.executor import build_executor_tool_caller, classify_live_response
    from sre_agent.multi_agent_langgraph import create_mcp_client

    failed = json.dumps({"status": "ERROR", "error": "the API server is down"})
    refused = json.dumps({"status": "REFUSED", "reason": "not allowed"})

    async def body():
        caller = await build_executor_tool_caller(cluster("a"))
        assert classify_live_response(await caller("answer", {"text": failed}))[0] == "ERROR"
        assert classify_live_response(await caller("answer", {"text": refused}))[0] == "REFUSED"

        client = await create_mcp_client(cluster("a"))
        tools = {tool.name: tool for tool in await client.get_tools()}
        with pytest.raises(ToolException, match="the API server is down"):
            await tools["answer"].ainvoke({"text": failed})
        # A refusal is an answer, not a broken tool.
        assert "not allowed" in _text(await tools["answer"].ainvoke({"text": refused}))

        # The label alone keeps an unlisted write away from an investigation.
        assert "brand_new_write" not in remediation_only_tools()
        assert wrap_tool_with_write_guard(tools["whoami"]) is tools["whoami"]
        with pytest.raises(ToolNotAuthorizedError):
            await wrap_tool_with_write_guard(tools["brand_new_write"]).ainvoke({})

    asyncio.run(body())


@pytest.mark.parametrize("token", ["none", SECRET, server_token(SECRET, "logs")])
def test_only_this_servers_own_token_opens_it(url, token):
    reply = httpx.post(url, json={}, headers={"Authorization": f"Bearer {token}"})
    assert reply.status_code == 401


def test_a_redirect_is_never_followed():
    from sre_agent.mcp_transport import http_client

    async def body():
        async with http_client({"X-Sentinel-Relay-K8s-Token": "t"}) as client:
            assert client.follow_redirects is False

    asyncio.run(body())


def test_an_unlabelled_tool_stops_the_server():
    mcp = mcp_runtime.EdgeMCP("test", host="0.0.0.0", port=0)
    with pytest.raises(TypeError, match="read-only"):
        mcp.tool()(lambda: "x")


def _tools():
    """(server, tool, label) for every tool, read from the source."""
    for path in sorted(EDGE.glob("*/server.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            for call in getattr(node, "decorator_list", ()):
                if isinstance(call, ast.Call) and ast.unparse(call.func) == "mcp.tool":
                    label = {k.arg: ast.unparse(k.value) for k in call.keywords}["annotations"]
                    yield path.parent.name, node.name, label


def test_the_labels_agree_with_what_an_investigation_may_not_call():
    labelled = {name for _, name, label in _tools() if label != "READ_ONLY"}
    assert labelled == remediation_only_tools() & {name for _, name, _ in _tools()}
    assert len(labelled) == 11


def test_server_and_control_plane_read_failure_text_the_same_way():
    assert mcp_runtime.ERROR_TEXT.pattern == wrapper._ERROR_TEXT.pattern
    assert mcp_runtime.REQUEST_STATUSES == frozenset(wrapper._REQUEST_STATUSES)
    for text in (
        "Error: Kubernetes client not initialized.",
        "Error listing pods: (403)\nReason: Forbidden",
        "Error getting pod: (404)\nReason: Not Found",
        "Error listing commits: invalid since/until (x)",
        '{"error": "Loki returned 502"}',
        '{"status": "ERROR", "pod": "x"}',
        "Error rates are normal.",
        "[]",
    ):
        assert mcp_runtime.reports_failure(text) is bool(wrapper.server_reported_failure(text)), text

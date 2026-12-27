"""What every edge MCP server shares: its transport, tool labels and errors.

Copied flat into each server's image next to ``mcp_auth.py``; never imports
``sre_agent``.

* Transport: stateless Streamable HTTP at ``/mcp``. No session outlives a
  request, so a tool can only ever see the credentials its own request carried.
* Labels: every tool says whether it reads or changes things. A tool without a
  label stops the server from starting.
* Errors: a tool that answers with its own failure is sent with ``isError``,
  so a client can tell a failure from a finding without reading the text.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Mapping, Optional

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from relay_credentials import get_trace_id

logger = logging.getLogger(__name__)

# Reads a system outside this server and changes nothing.
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
# Changes something, and asking twice ends in the same state.
IDEMPOTENT_WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
)
# Changes something, and asking twice does it twice.
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
)
# Adds something new and overwrites nothing.
ADDITIVE_WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)

# How a failure reads as plain text. Kept the same as the control plane's
# (`src/sre_agent/mcp_tool_wrapper.py`); a test compares the two.
ERROR_TEXT = re.compile(
    r"Error(?:| (?:getting|listing|querying|reading) [^:\n]{1,80}): (?P<why>.+)",
    re.DOTALL,
)
ERROR_STATUS = re.compile(
    r"\A\((?P<k8s>\d{3})\)|(?:\A|: )(?P<github>\d{3})(?= \{|\Z)"
    r"|\bHTTP (?P<http>\d{3})\b"
)
# "No such deployment" answers the question; it is not a broken tool.
REQUEST_STATUSES = frozenset({"400", "404", "409", "410", "422"})
REQUEST_MISTAKE = re.compile(r"invalid since/until|container '[^'\n]*' not found")


def reports_failure(text: str, *, status_field: bool = False) -> bool:
    """Whether a tool's own answer says that the tool failed.

    ``status_field`` is for servers whose top-level ``status`` describes the
    call. On the others it describes the cluster, where "ERROR" is evidence.
    """
    text = text.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return False
        if not isinstance(payload, Mapping):
            return False
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            return True
        return status_field and payload.get("status") == "ERROR"
    match = ERROR_TEXT.match(text)
    if match is None or REQUEST_MISTAKE.match(match.group("why")):
        return False
    status = ERROR_STATUS.search(match.group("why"))
    return not (status and next(filter(None, status.groups())) in REQUEST_STATUSES)


class EdgeMCP(FastMCP):
    """FastMCP with this project's transport, label and error rules."""

    def __init__(
        self, name: str, *, host: str, port: int, status_field: bool = False
    ) -> None:
        self._status_field = status_field
        super().__init__(
            name, host=host, port=port, stateless_http=True, json_response=True
        )

    def tool(  # type: ignore[override]
        self,
        name: Optional[str] = None,
        *,
        annotations: Optional[ToolAnnotations] = None,
        **kwargs: Any,
    ) -> Any:
        if annotations is None or annotations.readOnlyHint is None:
            raise TypeError("every edge tool must say whether it is read-only")
        # Tools return text; a second, structured copy only doubles the reply.
        kwargs.setdefault("structured_output", False)
        return super().tool(name, annotations=annotations, **kwargs)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        started, outcome = time.monotonic(), "raised"
        try:
            result = await super().call_tool(name, arguments)
            blocks = list(result) if isinstance(result, (list, tuple)) else []
            failed = (
                len(blocks) == 1
                and isinstance(blocks[0], TextContent)
                and reports_failure(blocks[0].text, status_field=self._status_field)
            )
            outcome = "failed" if failed else "ok"
            return CallToolResult(content=blocks, isError=True) if failed else result
        finally:
            logger.info(
                "tool=%s outcome=%s ms=%d trace=%s",
                name, outcome, (time.monotonic() - started) * 1000, get_trace_id() or "-",
            )

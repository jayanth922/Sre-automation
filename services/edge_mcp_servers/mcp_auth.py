"""Bearer authentication at the MCP ASGI transport boundary."""

import os
import secrets
from typing import Any, Iterable, Tuple

# This server's own token. The control plane derives one per server
# (src/sre_agent/mcp_server_tokens.py), so a token taken from one server opens
# no other. The token they are derived from never reaches a tool server.
TOKEN_ENV = "MCP_SERVER_TOKEN"


def bearer_authorized(
    headers: Iterable[Tuple[bytes, bytes]],
    expected_token: str | None = None,
) -> bool:
    expected = expected_token or os.getenv(TOKEN_ENV, "").strip()
    if not expected:
        return False
    authorization = ""
    for name, value in headers:
        if name.lower() == b"authorization":
            authorization = value.decode("latin-1")
            break
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return False
    return secrets.compare_digest(authorization[len(prefix) :], expected)


class MCPBearerAuthMiddleware:
    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and not bearer_authorized(
            scope.get("headers", ())
        ):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"text/plain; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b"Unauthorized MCP transport",
                }
            )
            return
        if scope.get("type") == "http":
            from relay_credentials import capture_relay_credentials

            capture_relay_credentials(scope.get("headers", ()))
        await self.app(scope, receive, send)


def run_authenticated(mcp: Any, *, host: str, port: int) -> None:
    """Serve Streamable HTTP behind fail-closed bearer middleware."""
    if not os.getenv(TOKEN_ENV, "").strip():
        raise RuntimeError(f"{TOKEN_ENV} is required")

    import uvicorn

    uvicorn.run(
        MCPBearerAuthMiddleware(mcp.streamable_http_app()), host=host, port=port
    )

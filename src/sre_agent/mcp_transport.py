"""How the control plane connects to its MCP tool servers.

One place for both callers (the investigation's tools and the executor), so a
read and a write use the same transport, carry the same trace, and treat a
redirect the same way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional

from .multitenant.relay_auth import relay_headers

if TYPE_CHECKING:
    import httpx

    from .execution_context import ExecutionContext


def _trace_headers() -> Dict[str, str]:
    """W3C ``traceparent`` for the span this call is made from, if there is one.

    Only the trace id. The global propagator would also send baggage, which can
    hold a user or session name.
    """
    try:
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )
    except ImportError:
        return {}
    carrier: Dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return {k: v for k, v in carrier.items() if k == "traceparent"}


def http_client(
    headers: Optional[Dict[str, str]] = None,
    timeout: "Optional[httpx.Timeout]" = None,
    auth: "Optional[httpx.Auth]" = None,
) -> "httpx.AsyncClient":
    """The client for one tool call. The adapter opens a new one for each.

    Redirects are off: the headers hold this cluster's credentials, and httpx
    drops only ``Authorization`` when a redirect leads to another host.
    """
    import httpx

    return httpx.AsyncClient(
        headers={**(headers or {}), **_trace_headers()},
        timeout=timeout or httpx.Timeout(30.0, read=300.0),
        auth=auth,
        follow_redirects=False,
    )


def http_connection(
    server_name: str,
    url: str,
    context: "ExecutionContext",
    *,
    service_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Adapter settings for one built-in server, bound to one cluster."""
    return {
        "url": url,
        "transport": "streamable_http",
        "headers": relay_headers(server_name, context, service_token=service_token),
        "httpx_client_factory": http_client,
    }

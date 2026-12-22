"""HTTP clients for URLs a tenant saved (the rules are in ``tenant_url``).

Every call the control plane makes to a cluster's own Prometheus, Loki or model
URL goes through a client from here. Compared with a plain client it:

* resolves the host once, checks the addresses, and connects to a checked one;
* never follows a redirect, which could lead anywhere and take the API key;
* ignores proxy variables and ``.netrc``, which hold the operator's own secrets
  and would move the DNS lookup out of our sight.

``httpx`` serves our own readers and LiteLLM. The Anthropic SDK uses the
separate ``httpx2``, so the transports are built once for each library.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional

import httpx

from .tenant_url import (
    UnsafeTenantURLError,
    check_host,
    check_resolved,
    resolve_checked,
)

logger = logging.getLogger(__name__)

_REDIRECT_REASON = (
    "The saved URL answered with a redirect, which Sentinel does not follow. "
    "Save the address it redirects to instead."
)


async def _resolve(host: str, port: int, timeout: Optional[float]) -> List[str]:
    check_host(host)
    found = await asyncio.wait_for(
        asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
        timeout,
    )
    return check_resolved(host, list(dict.fromkeys(str(item[4][0]) for item in found)))


class _AsyncBackend:
    """Connects to a checked address; TLS still verifies the name in the URL."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def connect_tcp(
        self, host: str, port: int, timeout: Optional[float] = None, **kwargs: Any
    ) -> Any:
        last: Optional[Exception] = None
        for address in await _resolve(host, port, timeout):
            try:
                return await self._inner.connect_tcp(address, port, timeout=timeout, **kwargs)
            except Exception as exc:
                last = exc
        raise last or OSError(f"{host} has no address")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise UnsafeTenantURLError("A saved URL cannot name a local socket.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _SyncBackend:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def connect_tcp(
        self, host: str, port: int, timeout: Optional[float] = None, **kwargs: Any
    ) -> Any:
        last: Optional[Exception] = None
        for address in resolve_checked(host, port):
            try:
                return self._inner.connect_tcp(address, port, timeout=timeout, **kwargs)
            except Exception as exc:
                last = exc
        raise last or OSError(f"{host} has no address")

    def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise UnsafeTenantURLError("A saved URL cannot name a local socket.")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


@lru_cache(maxsize=None)
def _transports(lib: Any) -> tuple[type, type]:
    """(async, sync) guarded transport classes for ``httpx`` or ``httpx2``."""

    def refuse(request: Any, reason: str, as_response: bool) -> Any:
        logger.warning("Refused a request to a saved URL: %s", reason)
        if not as_response:
            raise lib.ConnectError(reason, request=request)
        # A model client hides the text of a connection error and retries it.
        # It reports a 403 at once, with this message.
        return lib.Response(
            403,
            request=request,
            json={"type": "error", "error": {"type": "permission_error", "message": reason}},
        )

    def is_redirect(response: Any) -> bool:
        return 300 <= response.status_code < 400 and "location" in response.headers

    class AsyncTransport(lib.AsyncHTTPTransport):  # type: ignore[name-defined, misc]
        def __init__(self, *, refuse_as_response: bool = False, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._as_response = refuse_as_response
            self._pool._network_backend = _AsyncBackend(self._pool._network_backend)

        async def handle_async_request(self, request: Any) -> Any:
            try:
                check_host(request.url.host)
                response = await super().handle_async_request(request)
            except UnsafeTenantURLError as exc:
                return refuse(request, str(exc), self._as_response)
            except (OSError, asyncio.TimeoutError) as exc:
                raise lib.ConnectError(str(exc) or "DNS timeout", request=request) from exc
            if is_redirect(response):
                await response.aclose()
                return refuse(request, _REDIRECT_REASON, self._as_response)
            return response

    class SyncTransport(lib.HTTPTransport):  # type: ignore[name-defined, misc]
        def __init__(self, *, refuse_as_response: bool = False, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._as_response = refuse_as_response
            self._pool._network_backend = _SyncBackend(self._pool._network_backend)

        def handle_request(self, request: Any) -> Any:
            try:
                check_host(request.url.host)
                response = super().handle_request(request)
            except UnsafeTenantURLError as exc:
                return refuse(request, str(exc), self._as_response)
            except OSError as exc:
                raise lib.ConnectError(str(exc), request=request) from exc
            if is_redirect(response):
                response.close()
                return refuse(request, _REDIRECT_REASON, self._as_response)
            return response

    return AsyncTransport, SyncTransport


def tenant_client(timeout: Any) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for a cluster's saved Prometheus, Loki or model URL."""
    return httpx.AsyncClient(
        timeout=timeout,
        transport=_transports(httpx)[0](),
        trust_env=False,
        follow_redirects=False,
    )


def _model_clients(lib: Any, **kwargs: Any) -> tuple[Any, Any]:
    """(async, sync) clients for model calls. No connection is kept open: a
    built model outlives the event loop that first used it."""
    asynchronous, synchronous = _transports(lib)
    limits = lib.Limits(max_keepalive_connections=0)
    shared: Dict[str, Any] = {"trust_env": False, "follow_redirects": False, **kwargs}
    return (
        lib.AsyncClient(
            transport=asynchronous(refuse_as_response=True, limits=limits), **shared
        ),
        lib.Client(
            transport=synchronous(refuse_as_response=True, limits=limits), **shared
        ),
    )


class _GuardedLiteLLM:
    """The two ``litellm`` calls ``ChatLiteLLM`` makes, on guarded clients."""

    def __init__(self, litellm: Any) -> None:
        from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler

        # LiteLLM's handlers build a new client of their own after a connection
        # error, so the guard goes where they build it, not on one instance.
        class Async(AsyncHTTPHandler):
            def create_client(self, timeout: Any = None, *args: Any, **kwargs: Any) -> Any:
                return _model_clients(httpx, timeout=timeout)[0]

        class Sync(HTTPHandler):
            def create_client(self) -> Any:
                return _model_clients(httpx, timeout=self.timeout)[1]

        self._litellm = litellm
        self._async, self._sync = Async(), Sync()

    def completion(self, **kwargs: Any) -> Any:
        return self._litellm.completion(**kwargs, client=self._sync)

    async def acompletion(self, **kwargs: Any) -> Any:
        return await self._litellm.acompletion(**kwargs, client=self._async)


def guard_litellm(llm: Any) -> Any:
    """Make a ``ChatLiteLLM`` reach its ``api_base`` through guarded clients."""
    llm.client = _GuardedLiteLLM(llm.client)
    return llm


def guard_anthropic(llm: Any) -> Any:
    """Make a ``ChatAnthropic`` reach its base URL through guarded clients."""
    import anthropic
    import httpx2

    params = dict(llm._client_params)
    asynchronous, synchronous = _model_clients(
        httpx2, base_url=params["base_url"], timeout=params.get("timeout")
    )
    clients: Iterable[tuple[str, Any]] = (
        ("_client", anthropic.Client(**params, http_client=synchronous)),
        ("_async_client", anthropic.AsyncClient(**params, http_client=asynchronous)),
    )
    for name, client in clients:
        # ANTHROPIC_CUSTOM_HEADERS is the operator's, and may hold a secret.
        client._custom_headers = dict(params["default_headers"])
        llm.__dict__[name] = client
    return llm

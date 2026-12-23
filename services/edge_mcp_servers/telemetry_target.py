"""The Prometheus or Loki that the in-flight request's cluster saved.

One edge server answers for many clusters. The control plane relays each
cluster's own URL (see ``relay_credentials``); a tool then reads that one and no
other. If it cannot be used, or the cluster saved none, the tool returns the
reason. This server has no Prometheus or Loki of its own to answer from: their
data would describe another system.

The URL is tenant input, so requests to it use a session that checks where each
connection goes (``tenant_url``), refuses redirects, and ignores the operator's
proxy variables and ``.netrc``. Must not import ``sre_agent``.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, NamedTuple, Optional

import requests
from relay_credentials import get_relay_credential
from requests.adapters import HTTPAdapter
from tenant_url import (
    UnsafeTenantURLError,
    check_tenant_url,
    resolve_checked,
    split_login,
)
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.util import connection

_LABELS = {"prometheus_url": "Prometheus URL", "loki_url": "Loki URL"}
_CACHE_MAX = 8


class RefusedTargetError(requests.exceptions.ConnectionError):
    """The saved URL may not be called. Handled like an unreachable server."""


class _CheckedConnection:
    """Connect to an address that was checked. TLS still verifies the name."""

    def _new_conn(self) -> Any:
        last: Optional[Exception] = None
        try:
            # A refusal is no OSError, so urllib3 does not retry it.
            addresses = resolve_checked(self._dns_host, self.port, "saved URL")  # type: ignore[attr-defined]
        except OSError as exc:
            raise NewConnectionError(self, f"Could not resolve the host: {exc}") from exc  # type: ignore[arg-type]
        for address in addresses:
            try:
                return connection.create_connection(
                    (address, self.port),  # type: ignore[attr-defined]
                    self.timeout,  # type: ignore[attr-defined]
                    source_address=self.source_address,  # type: ignore[attr-defined]
                    socket_options=self.socket_options,  # type: ignore[attr-defined]
                )
            except OSError as exc:
                last = exc
        raise NewConnectionError(self, f"Could not connect: {last}") from last  # type: ignore[arg-type]


class _CheckedHTTPConnection(_CheckedConnection, HTTPConnection):
    pass


class _CheckedHTTPSConnection(_CheckedConnection, HTTPSConnection):
    pass


class _CheckedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _CheckedHTTPConnection


class _CheckedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _CheckedHTTPSConnection


CHECKED_POOLS = {"http": _CheckedHTTPPool, "https": _CheckedHTTPSPool}


class _CheckedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = CHECKED_POOLS


class CheckedSession(requests.Session):
    def __init__(self, login: Optional[tuple]) -> None:
        super().__init__()
        self.trust_env = False
        self.auth = login
        # What trust_env would have read, minus the proxies and .netrc.
        self.verify = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE") or True

    def mount(self, prefix: Any, adapter: Any) -> None:
        # Whoever mounts an adapter (PrometheusConnect mounts its own) gets a
        # checked one with the same retries.
        super().mount(prefix, _CheckedAdapter(max_retries=adapter.max_retries))

    def request(self, method: Any, url: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        kwargs["allow_redirects"] = False
        try:
            response = super().request(method, url, **kwargs)
        except UnsafeTenantURLError as exc:
            raise RefusedTargetError(str(exc)) from exc
        if response.is_redirect:
            response.close()
            raise RefusedTargetError(
                "The saved URL answered with a redirect, which Sentinel does not "
                "follow. Save the address it redirects to instead."
            )
        return response


class Target(NamedTuple):
    url: str
    session: CheckedSession


_targets: Dict[tuple, Target] = {}
_lock = threading.Lock()


def saved_target(name: str) -> Target:
    """Where this request's cluster keeps ``prometheus_url`` or ``loki_url``.

    Raises ``RefusedTargetError`` when it saved none, or one that may not be
    called. Read it in the request's own task: a worker thread
    does not see the request's context.
    """
    saved = get_relay_credential(name)
    if not saved:
        raise RefusedTargetError(
            f"No {_LABELS[name]} is saved for this cluster. Save one in the cluster's settings."
        )
    try:
        checked = check_tenant_url(saved, _LABELS[name], login_allowed=True)
    except UnsafeTenantURLError as exc:
        raise RefusedTargetError(str(exc)) from exc
    with _lock:
        target = _targets.get((name, checked))
        if target is None:
            url, login = split_login(checked)
            target = Target(url, CheckedSession(login))
            if len(_targets) >= _CACHE_MAX:
                _targets.pop(next(iter(_targets)))
            _targets[(name, checked)] = target
    return target

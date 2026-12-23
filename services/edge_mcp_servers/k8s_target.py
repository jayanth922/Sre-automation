"""The Kubernetes API server that the in-flight request's cluster saved.

One edge server answers for many clusters. The control plane relays each
cluster's own address, token and CA certificate (see ``relay_credentials``),
and a tool talks to that API server and no other. A cluster that saved none has
no Kubernetes connection: this server's own service account and any kubeconfig
on the machine describe another system, so they are never used instead.

The address is tenant input, so connections go through the same checked pools
as Prometheus and Loki (``telemetry_target``). Must not import ``sre_agent``.
"""

from __future__ import annotations

import base64
import binascii
import ssl
import threading
from typing import Any, Dict, Optional

from kubernetes import client
from relay_credentials import get_relay_credential
from telemetry_target import CHECKED_POOLS
from tenant_url import UnsafeTenantURLError, check_tenant_url

_LABEL = "Kubernetes API server address"
_CACHE_MAX = 8

_clients: Dict[tuple, Any] = {}
_lock = threading.Lock()


class KubernetesTargetError(Exception):
    """No usable API server. The message is for the model and the operator."""


def _ca_pem(relayed: Optional[str]) -> Optional[str]:
    """The relayed certificate as PEM text, or None to use the public CAs."""
    if not relayed:
        return None
    try:
        pem = base64.b64decode(relayed, validate=True).decode("ascii")
        ssl.create_default_context(cadata=pem)
    except (binascii.Error, UnicodeDecodeError, ValueError, ssl.SSLError):
        raise KubernetesTargetError(
            "The CA certificate saved for this cluster cannot be read."
        ) from None
    return pem


def _build(server: str, token: str, ca_pem: Optional[str]) -> Any:
    configuration = client.Configuration()
    configuration.host = server
    configuration.api_key = {"authorization": token}
    configuration.api_key_prefix = {"authorization": "Bearer"}
    configuration.verify_ssl = True
    # The operator's proxy variables are not for a tenant's address.
    configuration.proxy = None
    api_client = client.ApiClient(configuration)
    pools = api_client.rest_client.pool_manager
    pools.pool_classes_by_scheme = CHECKED_POOLS
    if ca_pem:
        pools.connection_pool_kw["ca_cert_data"] = ca_pem
    return api_client


def saved_api_client() -> Any:
    """An ApiClient for this request's cluster, or ``KubernetesTargetError``.

    Call it in the request's own task: a worker thread does not see which
    cluster is asking.
    """
    server = get_relay_credential("k8s_api_server")
    token = get_relay_credential("k8s_token")
    if not server or not token:
        raise KubernetesTargetError(
            "No Kubernetes connection is saved for this cluster. Save its API "
            "server address and token in the cluster's settings."
        )
    try:
        server = check_tenant_url(server, _LABEL)
    except UnsafeTenantURLError as exc:
        raise KubernetesTargetError(str(exc)) from exc
    if not server.startswith("https://"):
        raise KubernetesTargetError(
            f"The {_LABEL} must start with https://, or the token would be sent unencrypted."
        )

    key = (server, token, get_relay_credential("k8s_ca_cert"))
    with _lock:
        cached = _clients.get(key)
        if cached is None:
            cached = _build(server, token, _ca_pem(key[2]))
            if len(_clients) >= _CACHE_MAX:
                _clients.pop(next(iter(_clients)))
            _clients[key] = cached
    return cached


def unavailable_reason() -> str:
    """Why ``saved_api_client`` gives nothing for this request."""
    try:
        saved_api_client()
    except KubernetesTargetError as exc:
        return str(exc)
    return "The Kubernetes connection saved for this cluster could not be opened."

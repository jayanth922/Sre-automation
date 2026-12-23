"""Which Kubernetes API server a call reaches, and whose certificate it trusts."""

from __future__ import annotations

import base64
import datetime
import importlib.util
import sys
import types
from pathlib import Path

import pytest
import relay_credentials
import telemetry_target
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from sre_agent.k8s_ca import InvalidCACertificate, normalize_ca_cert

MODULE = Path(__file__).resolve().parents[1] / "services/edge_mcp_servers/k8s_target.py"


def _certificate(name: str) -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return certificate.public_bytes(serialization.Encoding.PEM).decode(), private.decode()


CA, CA_KEY = _certificate("first")
OTHER_CA, _ = _certificate("second")


@pytest.fixture
def target(monkeypatch):
    """The module with the client library stubbed: only the edge image installs it."""

    class Configuration:
        pass

    class ApiClient:
        def __init__(self, configuration):
            self.configuration = configuration
            pools = types.SimpleNamespace(connection_pool_kw={}, pool_classes_by_scheme=None)
            self.rest_client = types.SimpleNamespace(pool_manager=pools)

    stub = types.ModuleType("kubernetes")
    stub.client = types.SimpleNamespace(Configuration=Configuration, ApiClient=ApiClient)
    monkeypatch.setitem(sys.modules, "kubernetes", stub)
    spec = importlib.util.spec_from_file_location("k8s_target_under_test", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def saved():
    tokens = []

    def _save(server="https://10.0.0.5:6443", token="token-1", ca=None):
        values = {"k8s_api_server": server, "k8s_token": token}
        if ca is not None:
            values["k8s_ca_cert"] = base64.b64encode(ca.encode()).decode()
        tokens.append(relay_credentials._relay_credentials.set(values))

    yield _save
    for token in reversed(tokens):
        relay_credentials._relay_credentials.reset(token)


def test_two_clusters_never_share_a_connection(target, saved):
    saved(ca=CA)
    first = target.saved_api_client()
    saved("https://10.0.0.6:6443", "token-2", OTHER_CA)
    second = target.saved_api_client()

    for api_client, host, token, ca in (
        (first, "https://10.0.0.5:6443", "token-1", CA),
        (second, "https://10.0.0.6:6443", "token-2", OTHER_CA),
    ):
        pools = api_client.rest_client.pool_manager
        assert api_client.configuration.host == host
        assert api_client.configuration.api_key == {"authorization": token}
        assert api_client.configuration.verify_ssl is True
        assert api_client.configuration.proxy is None
        assert pools.connection_pool_kw["ca_cert_data"] == ca
        assert pools.pool_classes_by_scheme is telemetry_target.CHECKED_POOLS


def test_a_connection_is_reused_until_a_credential_changes(target, saved):
    saved(ca=CA)
    first = target.saved_api_client()
    assert target.saved_api_client() is first
    saved(token="rotated", ca=CA)
    assert target.saved_api_client() is not first
    saved(token="rotated", ca=OTHER_CA)
    assert (
        target.saved_api_client().rest_client.pool_manager.connection_pool_kw["ca_cert_data"]
        == OTHER_CA
    )


def test_old_connections_are_dropped(target, saved):
    for number in range(target._CACHE_MAX + 5):
        saved(token=f"token-{number}")
        target.saved_api_client()
    assert len(target._clients) == target._CACHE_MAX


@pytest.mark.parametrize(
    "server, token, says",
    [
        ("", "", "No Kubernetes connection is saved"),
        ("https://10.0.0.5:6443", "", "No Kubernetes connection is saved"),
        ("http://10.0.0.5:6443", "t", "must start with https://"),
        ("https://127.0.0.1:6443", "t", "Sentinel's own machine"),
        ("https://169.254.169.254", "t", "Kubernetes API server address"),
    ],
)
def test_no_usable_connection_is_refused_with_a_reason(
    target, saved, monkeypatch, server, token, says
):
    # A service account and a kubeconfig on the host must not fill in.
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.setenv("KUBECONFIG", "/root/.kube/config")
    saved(server, token)
    with pytest.raises(target.KubernetesTargetError, match=says):
        target.saved_api_client()
    assert says in target.unavailable_reason()


@pytest.mark.parametrize("relayed", ["not base64!", base64.b64encode(b"junk").decode()])
def test_an_unreadable_ca_is_refused_not_ignored(target, relayed):
    with pytest.raises(target.KubernetesTargetError, match="CA certificate"):
        target._ca_pem(relayed)


def test_a_ca_is_read_as_pem_or_as_a_kubeconfig_holds_it():
    encoded = base64.b64encode(CA.encode()).decode()
    wrapped = "\n".join(encoded[i : i + 64] for i in range(0, len(encoded), 64))
    assert normalize_ca_cert(f"\n{CA}\n") == CA
    assert normalize_ca_cert(wrapped) == CA
    assert normalize_ca_cert(CA + OTHER_CA) == CA + OTHER_CA


def test_a_private_key_pasted_with_the_ca_is_not_kept():
    assert normalize_ca_cert(CA_KEY + CA) == CA


@pytest.mark.parametrize(
    "value, says",
    [
        ("hello", "is not a certificate"),
        (CA_KEY, "is not a certificate"),
        ("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----", "cannot be read"),
        (CA * 40, "too long"),
    ],
)
def test_text_that_is_not_a_ca_is_refused(value, says):
    with pytest.raises(InvalidCACertificate, match=says):
        normalize_ca_cert(value)

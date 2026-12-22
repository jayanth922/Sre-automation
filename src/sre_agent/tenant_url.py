"""Which URLs saved by a tenant Sentinel will connect to.

A cluster's Prometheus, Loki and model URLs are typed in by its admins, and
Sentinel then calls them from inside the operator's network. Unchecked, that
lets a tenant read whatever the server can reach (SSRF): its own loopback, or
the cloud metadata service that hands out the machine's credentials.

Two checks, both needed:

* ``check_tenant_url`` reads the text. It runs when a URL is saved and again
  before each use, so a row saved before this check existed is refused too.
* ``resolve_checked`` looks at the addresses a name resolves to, at the moment
  of connecting. The caller must connect to an address it returns, not to the
  name: a second lookup could give a different answer (DNS rebinding).

Private addresses are allowed by default, because a cluster's own Prometheus
usually has one. Two operator settings change that:

* ``SENTINEL_TENANT_URL_DENY_PRIVATE=true`` refuses every address that is not
  public. Set it when tenants do not trust each other.
* ``SENTINEL_TENANT_URL_ALLOWED_HOSTS=host,host`` names hosts exempt from the
  address checks, such as ``localhost`` for native development.

Standard library only. ``services/edge_mcp_servers/tenant_url.py`` is an exact
copy, because the edge servers are deployed apart and cannot import this
package; ``tests/test_tenant_url.py`` fails if the two differ.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from typing import List, Optional, Tuple, Union
from urllib.parse import unquote, urlsplit, urlunsplit

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_HOST_NAME = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")
_NUMERIC_LABEL = re.compile(r"\d+|0x[0-9a-f]*")
_REFUSED_NAMES = frozenset({"localhost", "metadata", "metadata.google.internal"})

# Metadata services outside the link-local range: Alibaba, Oracle, Azure, AWS.
_METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(value)
    for value in (
        "100.100.100.200",
        "192.0.0.192",
        "168.63.129.16",
        "fd00:ec2::254",
    )
)
_NAT64 = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


class UnsafeTenantURLError(ValueError):
    """A saved URL Sentinel will not connect to. The message is for the user
    and never repeats the URL, which may hold a password."""


def _allowed_hosts() -> frozenset[str]:
    raw = os.getenv("SENTINEL_TENANT_URL_ALLOWED_HOSTS", "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def _deny_private() -> bool:
    raw = os.getenv("SENTINEL_TENANT_URL_DENY_PRIVATE", "")
    return raw.strip().lower() in ("1", "true", "yes")


def _embedded(address: _IPAddress) -> _IPAddress:
    """The IPv4 address an IPv6 one stands for, or the address itself."""
    if isinstance(address, ipaddress.IPv4Address):
        return address
    embedded = address.ipv4_mapped or address.sixtofour
    if embedded is None and address.teredo:
        embedded = address.teredo[1]
    if embedded is None and any(address in network for network in _NAT64):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return embedded or address


def _check_address(address: _IPAddress, label: str) -> None:
    address = _embedded(address)
    if address.is_loopback or address.is_unspecified:
        raise UnsafeTenantURLError(
            f"The {label} points at Sentinel's own machine, not at your service."
        )
    if address.is_link_local or address in _METADATA_ADDRESSES:
        raise UnsafeTenantURLError(
            f"The {label} points at a link-local or cloud metadata address, "
            "which Sentinel never calls."
        )
    if address.is_multicast or address.is_reserved:
        raise UnsafeTenantURLError(
            f"The {label} points at a reserved address, which Sentinel never calls."
        )
    if _deny_private() and not address.is_global:
        raise UnsafeTenantURLError(
            f"The {label} points at a private address, which this deployment "
            "does not allow."
        )


def _literal(host: str) -> Optional[_IPAddress]:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def check_host(host: str, label: str = "URL") -> None:
    """Refuse a host that is wrong whatever it resolves to."""
    host = host.lower().rstrip(".")
    if host in _allowed_hosts():
        return
    address = _literal(host)
    if address is not None:
        _check_address(address, label)
        return
    # 2130706433, 0x7f.1 and 127.1 are all 127.0.0.1 to a resolver.
    if not _HOST_NAME.fullmatch(host) or _NUMERIC_LABEL.fullmatch(
        host.rsplit(".", 1)[-1]
    ):
        raise UnsafeTenantURLError(f"The {label} does not have a usable host name.")
    if host in _REFUSED_NAMES or host.endswith(".localhost"):
        raise UnsafeTenantURLError(
            f"The {label} points at Sentinel's own machine or its cloud metadata "
            "service, not at your service."
        )


def check_tenant_url(url: str, label: str = "URL", *, login_allowed: bool = False) -> str:
    """The URL without its trailing slash, or ``UnsafeTenantURLError``.

    ``login_allowed`` accepts ``https://user:password@host``, the only way to
    save the login of a protected Prometheus or Loki.
    """
    text = (url or "").strip()
    if not text or not text.isascii() or not text.isprintable() or re.search(r"[\s\\]", text):
        raise UnsafeTenantURLError(f"The {label} is not a valid web address.")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise UnsafeTenantURLError(f"The {label} is not a valid web address.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or port == 0:
        raise UnsafeTenantURLError(
            f"The {label} must start with http:// or https:// and name a host."
        )
    if "@" in parts.netloc and not login_allowed:
        raise UnsafeTenantURLError(
            f"The {label} must not contain a user name or password."
        )
    if "?" in text or "#" in text:
        raise UnsafeTenantURLError(
            f"The {label} must be the base address only, without ? or #."
        )
    check_host(parts.hostname, label)
    return text.rstrip("/")


def split_login(url: str) -> Tuple[str, Optional[Tuple[str, str]]]:
    """The URL without its login, and the login. Errors and logs quote URLs."""
    parts = urlsplit(url)
    login, at, host = parts.netloc.rpartition("@")
    if not at:
        return url, None
    user, _, password = login.partition(":")
    return urlunsplit(parts._replace(netloc=host)), (unquote(user), unquote(password))


def url_origin(url: str) -> Tuple[str, str, int]:
    """(scheme, host, port): what decides who receives a request."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:  # saved before URLs were checked
        return "", "", 0
    return parts.scheme, (parts.hostname or "").rstrip("."), port


def check_resolved(host: str, addresses: List[str], label: str = "URL") -> List[str]:
    """The addresses, if every one of them may be called."""
    if host.lower().rstrip(".") not in _allowed_hosts():
        for address in addresses:
            _check_address(ipaddress.ip_address(address.split("%", 1)[0]), label)
    return addresses


def resolve_checked(host: str, port: int, label: str = "URL") -> List[str]:
    """Resolve a host once and return the addresses to connect to."""
    check_host(host, label)
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return check_resolved(host, list(dict.fromkeys(str(item[4][0]) for item in found)), label)

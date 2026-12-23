"""The CA certificate an admin pastes for a cluster's Kubernetes API server."""

from __future__ import annotations

import base64
import binascii
import re
import ssl

_CERTIFICATE = re.compile(
    r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL
)
# A relayed header has to stay under the edge servers' request limit.
_MAX_PEM_CHARS = 16_000


class InvalidCACertificate(ValueError):
    """The text is not a certificate. The message is for the admin."""


def normalize_ca_cert(value: str) -> str:
    """The certificates in ``value`` as PEM text.

    Accepts PEM, or the base64 form a kubeconfig holds in
    ``certificate-authority-data``. Anything else in the text is dropped, so a
    private key pasted along with the certificate is not stored.
    """
    text = value.strip()
    if "-----BEGIN" not in text:
        try:
            text = base64.b64decode("".join(text.split()), validate=True).decode("ascii")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            text = ""
    pem = "\n".join(_CERTIFICATE.findall(text))
    if not pem:
        raise InvalidCACertificate(
            "The CA certificate is not a certificate. Paste the PEM text, or "
            "certificate-authority-data from the kubeconfig."
        )
    if len(pem) > _MAX_PEM_CHARS:
        raise InvalidCACertificate("The CA certificate is too long. Paste only the cluster's own CA.")
    try:
        ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError):
        raise InvalidCACertificate("The CA certificate cannot be read.") from None
    return pem + "\n"

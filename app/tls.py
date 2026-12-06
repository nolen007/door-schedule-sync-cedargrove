"""TLS for the UniFi Access controller.

UniFi controllers ship with a self-signed certificate, so normal CA
verification fails. Instead of turning verification off, the setup wizard
uses trust-on-first-use: it fetches the controller's certificate, shows its
SHA-256 fingerprint, and once the admin confirms, every later connection
must present exactly that certificate.

Mechanics: an SSLContext with CA checks off, whose socket/object classes
check the leaf certificate's fingerprint right after the handshake and
abort the connection on mismatch -- before any HTTP request (and so before
the API token) is sent.
"""

import hashlib
import hmac
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography import x509


class CertificatePinError(ssl.SSLError):
    def __init__(self, expected: str, actual: str):
        self.expected = expected
        self.actual = actual
        super().__init__(
            "The UniFi controller's certificate has changed: expected SHA-256 fingerprint "
            f"{expected}, got {actual}. If the controller's certificate was replaced on purpose, "
            "re-test the connection on the Settings page and trust the new certificate."
        )


def normalize_fingerprint(value: str) -> str:
    hexchars = "".join(ch for ch in value.lower() if ch in "0123456789abcdef")
    return ":".join(hexchars[i:i + 2] for i in range(0, len(hexchars), 2)).upper()


def fingerprint_der(der: bytes) -> str:
    return normalize_fingerprint(hashlib.sha256(der).hexdigest())


def _check(der: bytes | None, expected: str) -> None:
    actual = fingerprint_der(der or b"")
    if not der or not hmac.compare_digest(actual, normalize_fingerprint(expected)):
        raise CertificatePinError(normalize_fingerprint(expected), actual if der else "(no certificate)")


class _PinnedSSLSocket(ssl.SSLSocket):
    def do_handshake(self, *args, **kwargs):
        result = super().do_handshake(*args, **kwargs)
        try:
            _check(self.getpeercert(binary_form=True), self.context.pinned_sha256)
        except CertificatePinError:
            try:
                self.close()
            finally:
                raise
        return result


class _PinnedSSLObject(ssl.SSLObject):
    def do_handshake(self):
        result = super().do_handshake()
        _check(self.getpeercert(binary_form=True), self.context.pinned_sha256)
        return result


def pinned_context(sha256: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # trust comes from the fingerprint check
    ctx.pinned_sha256 = normalize_fingerprint(sha256)
    ctx.sslsocket_class = _PinnedSSLSocket
    ctx.sslobject_class = _PinnedSSLObject
    return ctx


def ca_context(pem: str) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cadata=pem)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def system_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except Exception:  # noqa: BLE001 - system store alone is fine
        pass
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def context_for(mode: str, sha256: str | None = None, ca_pem: str | None = None) -> ssl.SSLContext:
    if mode == "pin":
        if not sha256:
            raise ValueError("No pinned certificate fingerprint is stored. Re-test the UniFi connection.")
        return pinned_context(sha256)
    if mode == "ca":
        if not ca_pem:
            raise ValueError("No CA certificate is stored. Paste one on the Settings page.")
        ctx = ca_context(ca_pem)
    else:
        ctx = system_context()
    if sha256:
        ctx.pinned_sha256 = normalize_fingerprint(sha256)
        ctx.sslsocket_class = _PinnedSSLSocket
        ctx.sslobject_class = _PinnedSSLObject
    return ctx

@dataclass(frozen=True)
class CertInfo:
    sha256: str
    subject: str
    issuer: str
    not_after: str
    self_signed: bool


def describe_der(der: bytes) -> CertInfo:
    cert = x509.load_der_x509_certificate(der)
    try:
        not_after = cert.not_valid_after_utc.strftime("%Y-%m-%d")
    except AttributeError:  # pragma: no cover - old cryptography
        not_after = cert.not_valid_after.strftime("%Y-%m-%d")
    return CertInfo(
        sha256=fingerprint_der(der),
        subject=cert.subject.rfc4514_string() or "(empty subject)",
        issuer=cert.issuer.rfc4514_string() or "(empty issuer)",
        not_after=not_after,
        self_signed=cert.subject == cert.issuer,
    )


def host_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    if not parts.hostname:
        raise ValueError(f"'{url}' is not a valid URL")
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def fetch_leaf_certificate(host: str, port: int, timeout: float = 10.0) -> CertInfo:
    """Connect without verification and return the server's leaf cert."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    if not der:
        raise ssl.SSLError("The server did not present a certificate.")
    return describe_der(der)


def find_pin_error(exc: BaseException) -> CertificatePinError | None:
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CertificatePinError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None

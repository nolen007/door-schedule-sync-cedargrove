"""Helpers for throwaway local HTTPS servers.

TLSServer records every HTTP request that actually reached it (method,
path, headers), so tests can prove that nothing -- in particular no
Authorization header -- was sent when a certificate check failed or before
the admin confirmed a certificate.
"""

import datetime
import http.server
import ipaddress
import json
import socket
import ssl
import sys
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _write(tmp_path, stem, cert, key):
    cert_path = tmp_path / f"{stem}.crt"
    key_path = tmp_path / f"{stem}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption())
    )
    return cert_path, key_path, cert.public_bytes(serialization.Encoding.DER)


def _builder(subject, issuer, public_key, days=30):
    now = datetime.datetime.now(datetime.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=days))
    )


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def make_self_signed(tmp_path, cn="unifi-test.local"):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = _builder(_name(cn), _name(cn), key.public_key()).sign(key, hashes.SHA256())
    return _write(tmp_path, cn, cert, key)


def make_ca_and_leaf(tmp_path, san_ips=(), san_dns=(), stem="leaf"):
    """A CA plus a leaf it signed, with the given subjectAltNames.
    Returns (ca_pem_text, leaf_cert_path, leaf_key_path, leaf_der)."""
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = (
        _builder(_name("Test CA"), _name("Test CA"), ca_key.public_key(), days=60)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                     crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    names = [x509.IPAddress(ipaddress.ip_address(ip)) for ip in san_ips] + [x509.DNSName(d) for d in san_dns]
    leaf = (
        _builder(_name("unifi"), ca_cert.subject, leaf_key.public_key())
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_path, key_path, der = _write(tmp_path, stem, leaf, leaf_key)
    return ca_cert.public_bytes(serialization.Encoding.PEM).decode(), cert_path, key_path, der


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.recorded.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
        body = json.dumps({"code": "SUCCESS", "msg": "success", "data": [{"id": "d1", "name": "Front"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _QuietHTTPServer(http.server.ThreadingHTTPServer):
    """Doesn't print tracebacks for clients that hang up early.

    tls.fetch_leaf_certificate() and the pinning checks close the
    connection right after the handshake, so the handler's first read hits
    a broken pipe / reset / TLS EOF. That's expected; any other error is
    still reported by the default handler."""

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, ssl.SSLError)):
            return
        super().handle_error(request, client_address)


class TLSServer:
    def __init__(self, cert_path, key_path):
        self.httpd = _QuietHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.recorded = []
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert_path, key_path)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def requests(self) -> list[dict]:
        return self.httpd.recorded

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port() -> int:
    """A loopback port that nothing listens on: bind, note it, close."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

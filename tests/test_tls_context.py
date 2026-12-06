"""Exercise combined CA and fingerprint checks without using sockets."""

import ssl

import pytest

from app import tls

from .tlsutil import make_ca_and_leaf


def handshake(client_context, server_context, hostname):
    client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(client_in, client_out, server_hostname=hostname)
    server = server_context.wrap_bio(server_in, server_out, server_side=True)
    peers = ((client, client_out, server_in), (server, server_out, client_in))
    done = set()
    for _ in range(10):
        for peer, outgoing, incoming in peers:
            if peer not in done:
                try:
                    peer.do_handshake()
                except ssl.SSLWantReadError:
                    pass
                else:
                    done.add(peer)
                incoming.write(outgoing.read())
        if len(done) == 2:
            return
    pytest.fail("TLS handshake did not finish")


@pytest.mark.parametrize("failure", [None, "pin", "hostname"])
def test_ca_validation_also_checks_confirmed_fingerprint(tmp_path, failure):
    ca, cert, key, leaf = make_ca_and_leaf(tmp_path, san_dns=["controller.test"])
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    pin = tls.fingerprint_der(leaf) if failure != "pin" else "AB" * 32
    context = tls.context_for("ca", pin, ca)
    if failure == "pin":
        with pytest.raises(tls.CertificatePinError):
            handshake(context, server, "controller.test")
    elif failure == "hostname":
        with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
            handshake(context, server, "other.test")
    else:
        handshake(context, server, "controller.test")

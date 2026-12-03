"""The PRODUCTION transport, driven against a loopback TLS listener.

Every worker test uses a fake transport, which is right for the worker and says nothing
about the code that actually opens sockets: that the connection goes to the VETTED address
and not to whatever the hostname resolves to now, that the certificate is verified against
the hostname, that one deadline bounds the whole exchange, that interim 1xx responses are
skipped, and that a 2xx whose body then stalls is still reported as the 2xx it was.

Nothing here leaves the machine. The listener is on 127.0.0.1 with a certificate made for
`partner.invalid` — a name RFC 6761 reserves never to resolve — so a successful request
PROVES the connection was pinned rather than resolved. The address policy is injected to
permit exactly 127.0.0.1 for these tests; the default policy is untouched and refuses it
(pinned in test_pact_delivery.py).
"""
import datetime as dt
import socket
import ssl
import threading
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.services.outbound_http import (DestinationRefused, HttpsTransport,
                                        TransportError, check_url_shape)

HOST = "partner.invalid"


def _only_loopback(ip):
    """The injected address policy: forbid everything except the test listener."""
    return ip != "127.0.0.1"


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("tls")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = dt.datetime.now(dt.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - dt.timedelta(days=1))
         .not_valid_after(now + dt.timedelta(days=1))
         .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), False)
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
         .sign(key, hashes.SHA256()))
    cp, kp = d / "cert.pem", d / "key.pem"
    cp.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                     serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    return str(cp), str(kp)


@pytest.fixture
def server(cert):
    """server(reply) -> (port, seen). `reply(sslsock)` writes the response; `seen` holds
    the SNI names and request heads the listener received. reply=None never handshakes."""
    listeners = []

    def start(reply):
        seen = {"sni": [], "heads": []}
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.load_cert_chain(*cert)
        sctx.sni_callback = lambda s, name, c: seen["sni"].append(name)
        ls = socket.socket()
        ls.bind(("127.0.0.1", 0))
        ls.listen(5)
        listeners.append(ls)

        def run():
            while True:
                try:
                    c, _ = ls.accept()
                except OSError:
                    return
                try:
                    if reply is None:            # accept TCP, never speak TLS
                        time.sleep(5)
                        c.close()
                        continue
                    s = sctx.wrap_socket(c, server_side=True)
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    head, _, body = data.partition(b"\r\n\r\n")
                    seen["heads"].append(head.decode())
                    # READ THE WHOLE REQUEST BEFORE REPLYING. Closing a socket with
                    # unread bytes in its receive buffer makes Linux send RST instead
                    # of FIN, and the RST can overtake the response: the client then
                    # sees RemoteDisconnected for a request the listener answered.
                    # That was a harness defect, not a transport one — it failed CI
                    # every time and macOS only intermittently.
                    length = 0
                    for line in head.split(b"\r\n")[1:]:
                        k, _, v = line.partition(b":")
                        if k.strip().lower() == b"content-length":
                            length = int(v.strip())
                    while len(body) < length:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        body += chunk
                    reply(s)
                    s.close()
                except Exception:
                    pass
        threading.Thread(target=run, daemon=True).start()
        return ls.getsockname()[1], seen
    yield start
    for ls in listeners:
        ls.close()


def _ok(s):
    s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")


def _transport(cert, **kw):
    kw.setdefault("context", ssl.create_default_context(cafile=cert[0]))
    return HttpsTransport(forbidden=_only_loopback, **kw)


def test_the_connection_goes_to_the_vetted_address_and_tls_names_the_host(cert, server):
    port, seen = server(_ok)
    r = _transport(cert).post(f"https://{HOST}:{port}/3/events",
                              headers={"Authorization": "Bearer x"}, body=b"{}",
                              connect_ip="127.0.0.1")
    assert r.status == 200 and r.body_error is None
    assert seen["sni"] == [HOST], "SNI must carry the hostname, not the pinned address"
    head = seen["heads"][0].splitlines()
    assert head[0] == "POST /3/events HTTP/1.1"
    assert f"Host: {HOST}:{port}" in head


def test_a_certificate_for_another_host_is_refused(cert, server):
    port, _ = server(_ok)
    with pytest.raises(TransportError) as exc:
        _transport(cert).post(f"https://other.invalid:{port}/3/events", headers={},
                              body=b"{}", connect_ip="127.0.0.1")
    assert exc.value.error_class == "tls"


def test_a_self_signed_certificate_is_refused_by_the_default_context(cert, server):
    port, _ = server(_ok)
    with pytest.raises(TransportError) as exc:
        HttpsTransport(forbidden=_only_loopback).post(
            f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
            connect_ip="127.0.0.1")
    assert exc.value.error_class == "tls"


def test_the_deadline_covers_the_status_line_and_headers(cert, server):
    """A partner trickling its headers a byte at a time never trips a per-recv timeout."""
    def trickle(s):
        for b in b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 40 + b"\r\n\r\n":
            s.sendall(bytes([b]))
            time.sleep(0.3)
    port, _ = server(trickle)
    t0 = time.monotonic()
    with pytest.raises(TransportError) as exc:
        _transport(cert, connect_timeout=0.5, read_timeout=1.0, total_timeout=1.5).post(
            f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
            connect_ip="127.0.0.1")
    assert exc.value.error_class == "timeout"
    assert time.monotonic() - t0 < 4.0


def test_the_deadline_covers_the_tls_handshake(cert, server):
    port, _ = server(None)
    t0 = time.monotonic()
    with pytest.raises(TransportError) as exc:
        _transport(cert, connect_timeout=0.5, read_timeout=10.0, total_timeout=1.0).post(
            f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
            connect_ip="127.0.0.1")
    assert exc.value.error_class == "timeout"
    assert time.monotonic() - t0 < 4.0, "a silent handshake outlived the deadline"


def test_interim_1xx_responses_are_skipped_to_the_final_status(cert, server):
    def early_hints(s):
        s.sendall(b"HTTP/1.1 103 Early Hints\r\nLink: </x>; rel=preload\r\n\r\n"
                  b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    port, _ = server(early_hints)
    r = _transport(cert).post(f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
                              connect_ip="127.0.0.1")
    assert r.status == 200


def test_a_2xx_whose_body_then_stalls_is_still_the_2xx(cert, server):
    """The partner accepted the event. Reporting "timeout" here would make the worker send
    it again."""
    def slow_body(s):
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n")
        for _ in range(50):
            s.sendall(b"x")
            time.sleep(0.2)
    port, _ = server(slow_body)
    r = _transport(cert, connect_timeout=0.5, read_timeout=1.0, total_timeout=1.5).post(
        f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
        connect_ip="127.0.0.1")
    assert r.status == 200
    assert r.body_error == "timeout"


@pytest.mark.parametrize("path", ["/évents", "/a b", "/a\tb"])
def test_a_url_that_cannot_go_on_the_wire_is_refused_not_raised(cert, server, path):
    port, _ = server(_ok)
    url = f"https://{HOST}:{port}{path}"
    assert check_url_shape(url) is not None
    with pytest.raises(DestinationRefused):
        _transport(cert).post(url, headers={}, body=b"{}", connect_ip="127.0.0.1")


def test_the_default_address_policy_still_refuses_loopback(cert, server):
    port, seen = server(_ok)
    with pytest.raises(DestinationRefused):
        HttpsTransport(context=ssl.create_default_context(cafile=cert[0])).post(
            f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
            connect_ip="127.0.0.1")
    assert seen["heads"] == []

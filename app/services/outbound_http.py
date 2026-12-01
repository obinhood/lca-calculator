"""The ONE way this platform makes an outbound HTTP request to a partner, and its SSRF guard.

Until PACT event delivery there was no outbound client on any request path (the factor
refresh fetches only when an operator runs it by hand). A delivery worker is different: it
connects, unattended, to a URL a TENANT typed in. That is a server-side request forgery
surface by definition — the URL could name the metadata service, the database, or anything
else on the private network the platform runs inside — so the rules below are not optional
hardening, they are the condition for having the feature at all:

  1. HTTPS ONLY, and a URL carries no userinfo, query or fragment. A configured URL is an
     address, not a place to hide a credential.
  2. The host is RESOLVED AT DELIVERY TIME, and EVERY address it resolves to must be
     globally routable. Loopback, private, link-local (169.254.169.254 is the cloud
     metadata endpoint), carrier-grade NAT, multicast, reserved and unspecified addresses
     are refused, as are IPv4-mapped IPv6 forms of the same. One bad address among several
     refuses the lot: a resolver may return them in any order.
  3. The connection is PINNED to the address that was vetted. Connecting by hostname would
     resolve it a second time, and a DNS answer that changes between the check and the
     connect (rebinding) would walk straight past rule 2. TLS still verifies the
     certificate against the HOSTNAME, so pinning does not weaken authentication.
  4. NO REDIRECTS. `http.client` never follows one, and nothing here adds that. A 3xx is
     reported to the caller as a status like any other.
  5. Connect and read timeouts, an overall deadline on reading the body, and a cap on how
     much of it is read.

The transport is a small protocol — `post(url, *, headers, body, connect_ip)` returning a
`TransportResponse` or raising `TransportError` — so the delivery worker can be driven by a
fake in tests that never touches the network, while the SSRF vetting stays in the worker
and is exercised by those same tests.
"""
import http.client
import ipaddress
import socket
import ssl
import time
from typing import Callable, List, NamedTuple, Optional
from urllib.parse import urlsplit

CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 10.0
# The whole response, headers excluded. A recipient's events endpoint SHOULD answer with an
# empty body and a token endpoint with a few hundred bytes; 64 KiB is generous for both and
# small enough that a hostile endpoint cannot make the worker buffer anything worth having.
MAX_RESPONSE_BYTES = 64 * 1024
USER_AGENT = "pact-outbound-delivery/1"


class DestinationRefused(Exception):
    """The URL, or an address it resolves to, is not a permitted destination."""


class ResolutionFailed(Exception):
    """The host did not resolve. Transient as far as anyone here can tell."""


class TransportError(Exception):
    """The request did not produce an HTTP status. `error_class` says why, in one word."""

    def __init__(self, error_class: str, message: str):
        super().__init__(message)
        self.error_class = error_class


class TransportResponse(NamedTuple):
    status: int
    body: bytes
    truncated: bool          # True if the body exceeded MAX_RESPONSE_BYTES and was cut


class Destination(NamedTuple):
    url: str
    host: str
    port: int
    ip: str                  # the vetted address the connection must be pinned to


def check_url_shape(url: str) -> Optional[str]:
    """None if `url` is an acceptable CONFIGURED destination, else the reason it is not.

    Shape only: no DNS. Resolution happens at delivery time, because an answer obtained
    when the URL was saved says nothing about where it points when it is used.
    """
    if not isinstance(url, str) or not url.strip():
        return "a URL is required"
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return "not a parseable URL"
    if parts.scheme.lower() != "https":
        return "must use https"
    if not parts.hostname:
        return "has no host"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "must not carry credentials in the URL; they belong in the client secret"
    if parts.query or parts.fragment:
        return "must not carry a query string or fragment"
    if port is not None and not (0 < port < 65536):
        return "has an invalid port"
    return None


def _forbidden(raw: str) -> bool:
    """True unless `raw` is a globally routable unicast address.

    `is_global` alone is not enough: Python calls multicast global, and calls NAT64
    (64:ff9b::/96 — 64:ff9b::7f00:1 is 127.0.0.1 behind a NAT64 gateway) global while
    also classing it reserved. IPv4-mapped IPv6 (::ffff:0:0/96) is classed private as a
    block, so ::ffff:127.0.0.1 is refused whatever it embeds. Every one of those is pinned
    by a test on the running interpreter rather than assumed.

    Which rule refused an address is deliberately NOT reported to anyone: "your hostname
    resolves to 10.0.3.4" would turn the dead-letter view into a resolver for the
    platform's internal DNS.
    """
    try:
        ip = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return True
    return (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_link_local or ip.is_private or ip.is_unspecified)


def default_resolver(host: str, port: int) -> List[str]:
    """Every address `host` resolves to. Raises ResolutionFailed."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise ResolutionFailed(f"{host} did not resolve ({type(exc).__name__})") from None
    return [info[4][0] for info in infos]


def vet_destination(url: str,
                    resolver: Callable[[str, int], List[str]] = default_resolver
                    ) -> Destination:
    """Resolve `url`'s host and return the one address the connection may use.

    Raises DestinationRefused for a URL or address that is not permitted (a configuration
    problem — retrying will not change it) and ResolutionFailed when the name does not
    resolve (possibly transient).
    """
    why = check_url_shape(url)
    if why:
        raise DestinationRefused(f"destination URL {why}")
    parts = urlsplit(url.strip())
    host, port = parts.hostname, parts.port or 443
    try:
        ipaddress.ip_address(host)
        addrs = [host]                       # a literal is its own resolution
    except ValueError:
        addrs = list(resolver(host, port) or [])
    if not addrs:
        raise ResolutionFailed(f"{host} resolved to no addresses")
    if any(_forbidden(a) for a in addrs):
        # Neither the address nor its kind is named: see _forbidden.
        raise DestinationRefused(f"{host} resolves to an address outbound delivery does "
                                 f"not connect to; only globally routable addresses are "
                                 f"permitted")
    return Destination(url=url.strip(), host=host, port=port, ip=addrs[0])


# --- the production transport --------------------------------------------------------

class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a PRE-VETTED address, with SNI and certificate checks against the hostname."""

    def __init__(self, host: str, port: int, *, connect_ip: str, connect_timeout: float,
                 read_timeout: float, context: ssl.SSLContext):
        super().__init__(host, port, timeout=connect_timeout, context=context)
        self._connect_ip = connect_ip
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout

    def connect(self):
        sock = socket.create_connection((self._connect_ip, self.port),
                                        timeout=self._connect_timeout)
        try:
            sock.settimeout(self._read_timeout)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def read_capped(resp, cap: int, deadline: float, clock=time.monotonic) -> tuple:
    """(body, truncated). Reads at most cap+1 bytes and stops at `deadline`.

    The per-recv socket timeout alone does not bound the total: a server dribbling one
    byte every few seconds never trips it. The deadline does.
    """
    chunks, total = [], 0
    while total <= cap:
        if clock() > deadline:
            raise TransportError("timeout", "response body not received within the deadline")
        chunk = resp.read(min(8192, cap + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    body = b"".join(chunks)
    if len(body) > cap:
        return body[:cap], True
    return body, False


class HttpsTransport:
    """Standard-library HTTPS POST, pinned to a vetted address, redirects never followed."""

    def __init__(self, connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
                 read_timeout: float = READ_TIMEOUT_SECONDS,
                 max_response_bytes: int = MAX_RESPONSE_BYTES,
                 context: Optional[ssl.SSLContext] = None):
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.max_response_bytes = max_response_bytes
        self.context = context or ssl.create_default_context()

    def post(self, url: str, *, headers: dict, body: bytes,
             connect_ip: str) -> TransportResponse:
        # Defence in depth: the worker has already vetted this, and must have, because a
        # transport handed an unvetted URL by some future caller should still refuse.
        why = check_url_shape(url)
        if why:
            raise DestinationRefused(f"destination URL {why}")
        if _forbidden(connect_ip or ""):
            raise DestinationRefused("connect_ip is not a vetted, globally routable address")
        parts = urlsplit(url)
        path = parts.path or "/"
        conn = _PinnedHTTPSConnection(
            parts.hostname, parts.port or 443, connect_ip=connect_ip,
            connect_timeout=self.connect_timeout, read_timeout=self.read_timeout,
            context=self.context)
        deadline = time.monotonic() + self.connect_timeout + 2 * self.read_timeout
        try:
            hdrs = {"User-Agent": USER_AGENT, **headers}
            conn.request("POST", path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data, truncated = read_capped(resp, self.max_response_bytes, deadline)
            return TransportResponse(resp.status, data, truncated)
        except TransportError:
            raise
        except TimeoutError:
            raise TransportError("timeout", "connect or read timed out") from None
        except ssl.SSLError as exc:
            raise TransportError("tls", f"TLS failure ({type(exc).__name__})") from None
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError("connection",
                                 f"connection failed ({type(exc).__name__})") from None
        finally:
            conn.close()

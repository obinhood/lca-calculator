"""The ONE way this platform makes an outbound HTTP request to a partner, and its SSRF guard.

Until PACT event delivery there was no outbound client on any request path (the factor
refresh fetches only when an operator runs it by hand). A delivery worker is different: it
connects, unattended, to a URL a TENANT typed in. That is a server-side request forgery
surface by definition — the URL could name the metadata service, the database, or anything
else on the private network the platform runs inside — so the rules below are not optional
hardening, they are the condition for having the feature at all:

  1. HTTPS ONLY, and a URL is printable ASCII with no userinfo, query or fragment. A
     configured URL is an address, not a place to hide a credential, and a URL that
     http.client cannot put on the wire is refused when it is SAVED rather than retried for
     two days and dead-lettered. So is one whose host no resolver could ever be asked for:
     the host is an IP literal or a DNS name, labels of 1-63 letters, digits, hyphens or
     underscores, 253 characters at most. (An internationalised host must be given in its
     xn-- form.)
  2. The host is RESOLVED AT DELIVERY TIME, and EVERY address it resolves to must be
     globally routable. Loopback, private, link-local (169.254.169.254 is the cloud
     metadata endpoint), site-local, carrier-grade NAT, multicast, reserved and unspecified
     addresses are refused, as are IPv4-mapped IPv6 forms of the same. One bad address among
     several refuses the lot: a resolver may return them in any order.
  3. The connection is PINNED to the address that was vetted. Connecting by hostname would
     resolve it a second time, and a DNS answer that changes between the check and the
     connect (rebinding) would walk straight past rule 2. TLS still verifies the
     certificate against the HOSTNAME (SNI and hostname check), so pinning does not weaken
     authentication.
  4. NO REDIRECTS. `http.client` never follows one, and nothing here adds that. A 3xx is
     reported to the caller as a status like any other, with its raw `Location` header
     (`TransportResponse.location`, only for a 3xx), which `redirect_target` reduces to a
     scheme and host a caller may record. The only other response header handed back is
     `Content-Type`, which `media_type` reduces to a bare type/subtype. Interim 1xx
     responses (103 Early Hints) are skipped to reach the final status.
  5. ONE DEADLINE FOR THE WHOLE EXCHANGE — connect, TLS handshake, request, status line,
     headers and body — enforced by a watchdog that shuts the socket when it passes, because
     a per-recv timeout alone never trips on a partner that trickles a byte every few
     seconds. Plus a cap on how much of the body is read.

ONCE A STATUS LINE IS RECEIVED, IT IS THE ANSWER. A failure while reading the body after it
(the deadline, a reset) is reported in `body_error` alongside the status rather than raised,
so a caller never mistakes "the partner said 200 and then dawdled" for "no answer" — which
for an event would mean sending it again.

The transport is a small protocol — `post(url, *, headers, body, connect_ip)` returning a
`TransportResponse` or raising `TransportError` / `DestinationRefused`, and nothing else —
so the delivery worker can be driven by a fake in tests that never touches the network,
while the SSRF vetting stays in the worker and is exercised by those same tests. The real
transport is tested separately against a loopback TLS listener, with its address policy
injected so the test can permit exactly 127.0.0.1 without weakening the default.
"""
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from typing import Callable, List, NamedTuple, Optional
from urllib.parse import urljoin, urlsplit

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
    # Set when the status line arrived but reading the body then failed ("timeout",
    # "connection", "tls"). The status stands; the body is whatever arrived.
    body_error: Optional[str] = None
    # The raw `Location` header of a 3xx, never followed; None for any other status or
    # when the 3xx carried none. UNTRUSTED partner text: its path and query can carry a
    # token, so a caller records only what `redirect_target` keeps — scheme and host.
    location: Optional[str] = None
    # The raw `Content-Type` header, None when there was none. UNTRUSTED partner text: a
    # caller records only what `media_type` keeps — type/subtype, no parameters.
    content_type: Optional[str] = None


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
    url = url.strip()
    if not url.isascii() or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F
                                for c in url):
        return ("must be printable ASCII with no spaces: percent-encode the path, and "
                "give an internationalised host in its xn-- form")
    try:
        parts = urlsplit(url)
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
    return _host_problem(parts.hostname, parts.netloc)


# DNS's own limits (RFC 1035 section 2.3.4): a label is 1-63 octets, a name at most 255 on
# the wire, which is 253 characters written out without its trailing dot.
MAX_DNS_LABEL_CHARS = 63
MAX_DNS_NAME_CHARS = 253
_DNS_LABEL = re.compile(r"[a-z0-9_-]+")
NOT_A_DNS_NAME = "has a host that is not a valid DNS name"


def _host_problem(host: str, netloc: str) -> Optional[str]:
    """None if `host` — as urlsplit gives it: lowercased, out of any brackets — is an IP
    literal or a name a resolver could be asked for; otherwise why not, worded to follow
    the field's name.

    Every name refused here can NEVER resolve, so left to delivery it was retried for two
    days as a transient DNS failure and then dead-lettered (rule 1): an empty label (a
    doubled dot) or one over 63 characters, which getaddrinfo's IDNA step refuses before any
    query is sent; a name over 253 characters, which DNS cannot carry; a character no
    hostname has, such as a comma typed for a dot or a percent escape. Underscores are
    allowed, as resolvers allow them; where a hyphen falls is not policed. A bracketed host
    must be an IPv6 literal: "[v1.x]" would otherwise be looked up as the name "v1.x".
    """
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if "[" in netloc:
        return (None if literal is not None and literal.version == 6
                else f"{NOT_A_DNS_NAME}: a host in brackets must be an IPv6 address")
    if literal is not None:
        return None                     # its address is vetted at delivery (rule 2)
    name = host[:-1] if host.endswith(".") else host     # one trailing dot: the root
    labels = name.split(".")
    if not all(labels):
        return f"{NOT_A_DNS_NAME}: it has an empty label (two dots in a row, or a leading dot)"
    if not all(_DNS_LABEL.fullmatch(label) for label in labels):
        return (f"{NOT_A_DNS_NAME}: only letters, digits, hyphens and underscores may stand "
                f"between its dots")
    if any(len(label) > MAX_DNS_LABEL_CHARS for label in labels):
        return (f"{NOT_A_DNS_NAME}: a label between its dots is longer than "
                f"{MAX_DNS_LABEL_CHARS} characters")
    if len(name) > MAX_DNS_NAME_CHARS:
        return f"{NOT_A_DNS_NAME}: it is longer than {MAX_DNS_NAME_CHARS} characters"
    return None


def _forbidden(raw: str) -> bool:
    """True unless `raw` is a globally routable unicast address.

    `is_global` alone is not enough: Python calls multicast global, calls NAT64
    (64:ff9b::/96 — 64:ff9b::7f00:1 is 127.0.0.1 behind a NAT64 gateway) global while also
    classing it reserved, and does not class the deprecated IPv6 site-local block
    (fec0::/10) as private at all. IPv4-mapped IPv6 (::ffff:0:0/96) is classed private as a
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
            or ip.is_link_local or ip.is_private or ip.is_unspecified
            or getattr(ip, "is_site_local", False))


def default_resolver(host: str, port: int) -> List[str]:
    """Every address `host` resolves to. Raises ResolutionFailed, or DestinationRefused for
    a name the IDNA codec cannot encode for a query at all (a UnicodeError, raised before
    any I/O): no retry changes that, so it is configuration, not a transient failure.
    `vet_destination` never asks this for such a name: its shape check refuses the URL
    first, one saved before PUT checked hosts included. This is for any other caller."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError:
        raise DestinationRefused(f"{host} is not a valid DNS name: it cannot be encoded "
                                 f"for a DNS query") from None
    except (socket.gaierror, OSError) as exc:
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


# --- describing a redirect, which is never followed ----------------------------------

# A recorded redirect target is at most this long; DNS caps a name at 253 characters, and
# nothing longer helps an admin.
MAX_REDIRECT_TARGET_CHARS = 120
_HOSTNAME = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*\.?")
_UNPARSED = "with a Location header that does not parse as an http(s) URL (not recorded)"


def redirect_target(location, request_url: str) -> str:
    """Where a redirect pointed, as an admin may read it: the end of "answered 3xx ...".

    Only the SCHEME and HOST of the Location (and its port, if not the scheme's default)
    are ever returned — never its path, query, fragment or userinfo, any of which can carry
    a token. A relative Location is resolved against the URL that was requested, so it
    names that host. Anything that is not an http(s) URL with a plain ASCII hostname or IP
    literal is reported as not parsing, and none of it is recorded. Nothing is resolved or
    fetched: this only reads the header.
    """
    if location is None or (isinstance(location, str) and not location.strip()):
        return "with no Location header"
    if not isinstance(location, str):
        return _UNPARSED
    loc = location.strip()
    if not loc.isascii() or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F
                                for c in loc):
        return _UNPARSED
    try:
        parts = urlsplit(urljoin(request_url, loc))
        host, port = parts.hostname, parts.port
    except ValueError:
        return _UNPARSED
    scheme = (parts.scheme or "").lower()
    if scheme not in ("https", "http") or not host:
        return _UNPARSED
    try:
        shown = f"[{host}]" if ipaddress.ip_address(host).version == 6 else host
    except ValueError:
        if not _HOSTNAME.fullmatch(host):
            return _UNPARSED
        shown = host
    target = f"{scheme}://{shown}"
    if port is not None and port != (443 if scheme == "https" else 80):
        target += f":{port}"
    if len(target) > MAX_REDIRECT_TARGET_CHARS:
        target = target[:MAX_REDIRECT_TARGET_CHARS] + " [truncated]"
    return f"redirecting to {target} (path and query not recorded)"


# A recorded media type is at most this long; real ones are far shorter.
MAX_MEDIA_TYPE_CHARS = 60
_MEDIA_TYPE = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+")   # RFC 9110 tokens


def media_type(content_type) -> str:
    """A response's Content-Type as an admin may read it: "text/html", or says there was
    none or that it did not parse. Only type/subtype, lowercased, are returned — never a
    parameter (charset, boundary or anything a partner chose to put there) — and only when
    both are plain RFC 9110 tokens, truncated past MAX_MEDIA_TYPE_CHARS."""
    if content_type is None or (isinstance(content_type, str)
                                and not content_type.strip()):
        return "no Content-Type"
    if not isinstance(content_type, str):
        return "a Content-Type that does not parse (not recorded)"
    shown = content_type.split(";", 1)[0].strip().lower()
    if not shown.isascii() or not _MEDIA_TYPE.fullmatch(shown):
        return "a Content-Type that does not parse (not recorded)"
    if len(shown) > MAX_MEDIA_TYPE_CHARS:
        shown = shown[:MAX_MEDIA_TYPE_CHARS] + " [truncated]"
    return shown


# --- the production transport --------------------------------------------------------

class _FinalResponse(http.client.HTTPResponse):
    """Skips every interim 1xx response (http.client skips only 100) to reach the final
    status. 101 is not interim — it ends HTTP — and is returned for the caller to judge."""

    def _read_status(self):
        while True:
            version, status, reason = super()._read_status()
            if 100 <= status < 200 and status != 101:
                http.client.parse_headers(self.fp)       # discard its header block
                continue
            return version, status, reason


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a PRE-VETTED address, with SNI and certificate checks against the hostname."""

    response_class = _FinalResponse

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
            # The handshake is run AFTER self.sock is assigned, so the deadline watchdog
            # can cut a handshake that a partner is trickling, not only a slow body.
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host,
                                                  do_handshake_on_connect=False)
            self.sock.do_handshake()
        except BaseException:
            sock.close()
            raise

    def abort(self):
        """Called by the deadline watchdog, from its own thread: shut the socket so that
        whatever the request thread is blocked on returns at once."""
        s = self.sock
        if s is not None:
            try:
                socket.socket.shutdown(s, socket.SHUT_RDWR)
            except OSError:
                pass


def read_capped(resp, cap: int, deadline: float, clock=time.monotonic) -> tuple:
    """(body, truncated). Reads at most cap+1 bytes and stops at `deadline`."""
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
    """Standard-library HTTPS POST, pinned to a vetted address, redirects never followed.

    `total_timeout` bounds the WHOLE exchange (default connect + 2 x read = 25 s). The
    delivery worker makes at most four requests per attempt (token, event, and once more
    each after a 401), so an attempt ends well inside its 300 s lease.

    `forbidden` is the address policy (default: `_forbidden`). It exists so a test can
    allow exactly a loopback listener; production never passes it.
    """

    def __init__(self, connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
                 read_timeout: float = READ_TIMEOUT_SECONDS,
                 max_response_bytes: int = MAX_RESPONSE_BYTES,
                 context: Optional[ssl.SSLContext] = None,
                 total_timeout: Optional[float] = None,
                 forbidden: Callable[[str], bool] = _forbidden):
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.total_timeout = (total_timeout if total_timeout is not None
                              else connect_timeout + 2 * read_timeout)
        self.max_response_bytes = max_response_bytes
        self.context = context or ssl.create_default_context()
        self.forbidden = forbidden

    def post(self, url: str, *, headers: dict, body: bytes,
             connect_ip: str) -> TransportResponse:
        # Defence in depth: the worker has already vetted this, and must have, because a
        # transport handed an unvetted URL by some future caller should still refuse.
        why = check_url_shape(url)
        if why:
            raise DestinationRefused(f"destination URL {why}")
        if self.forbidden(connect_ip or ""):
            raise DestinationRefused("connect_ip is not a vetted, globally routable address")
        parts = urlsplit(url.strip())
        conn = _PinnedHTTPSConnection(
            parts.hostname, parts.port or 443, connect_ip=connect_ip,
            connect_timeout=self.connect_timeout, read_timeout=self.read_timeout,
            context=self.context)
        deadline = time.monotonic() + self.total_timeout
        fired = threading.Event()

        def _expire():
            fired.set()
            conn.abort()
        watchdog = threading.Timer(self.total_timeout, _expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                conn.request("POST", parts.path or "/", body=body,
                             headers={"User-Agent": USER_AGENT, **headers})
                resp = conn.getresponse()
            except ssl.SSLError as exc:          # before ValueError: cert errors are both
                raise TransportError("timeout" if fired.is_set() else "tls",
                                     f"TLS failure ({type(exc).__name__})") from None
            except (UnicodeError, http.client.InvalidURL):
                raise DestinationRefused(
                    "destination URL cannot be written as an HTTP request") from None
            except TimeoutError:
                raise TransportError("timeout", "connect or read timed out") from None
            except (OSError, http.client.HTTPException) as exc:
                raise TransportError("timeout" if fired.is_set() else "connection",
                                     f"connection failed ({type(exc).__name__})") from None
            except Exception as exc:             # nothing else may escape the contract
                raise TransportError("transport_error",
                                     f"request raised {type(exc).__name__}") from None
            # The status line is in: from here on it is the answer, whatever the body does.
            location = (resp.getheader("Location")
                        if 300 <= resp.status <= 399 else None)
            ctype = resp.getheader("Content-Type")
            try:
                data, truncated = read_capped(resp, self.max_response_bytes, deadline)
                return TransportResponse(resp.status, data, truncated, None, location,
                                         ctype)
            except Exception as exc:
                return TransportResponse(resp.status, b"", False, _body_failure(exc, fired),
                                         location, ctype)
        finally:
            watchdog.cancel()
            conn.close()


def _body_failure(exc: BaseException, fired: threading.Event) -> str:
    """One word for why a body failed after its status line arrived."""
    if fired.is_set():
        return "timeout"
    if isinstance(exc, TransportError):
        return exc.error_class
    if isinstance(exc, ssl.SSLError):
        return "tls"
    return "connection"

"""The OAuth2 client-credentials pieces the PACT delivery worker (pact_delivery.py) uses at
a RECIPIENT's token endpoint: the Basic credential it presents, how it reads the answer,
and the bearer tokens it reuses within one run. Nothing here sends a request or touches
the database.
"""
import base64
import json
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote_plus

TOKEN_EXPIRY_MARGIN_SECONDS = 60
# A token is held for one run only, so any lifetime past a run is the same as "for the
# run"; capping it keeps the expiry arithmetic inside what a datetime can hold.
MAX_TOKEN_LIFETIME_SECONDS = 365 * 24 * 3600
MAX_TOKEN_TYPE_CHARS = 20           # "Bearer", "DPoP", "N_A": a token_type is a short word
_TOKEN_TYPE = re.compile(r"[A-Za-z0-9._~+/-]+")
# What `Authorization: Bearer <token>` can carry: one header line of visible ASCII. RFC
# 6750 section 2.1's b64token is narrower; anything visible is let through, so a partner
# whose tokens hold, say, '!' is not refused for a token its own server accepts.
_SENDABLE = re.compile(r"[\x21-\x7e]+")


class TokenResponseUnusable(Exception):
    """A 2xx token answer that issued no usable bearer token. `missing` says what was
    wrong in words of our own: nothing of the body but a short, plain token_type.
    `unsendable` marks a token that WAS issued but cannot be put in a header."""

    def __init__(self, missing: str, unsendable: bool = False):
        super().__init__(missing)
        self.missing = missing
        self.unsendable = unsendable


def _unsendable(token: str) -> Optional[str]:
    """What in `token` no Authorization header can carry, in words, or None. A line break
    ends the header line (or, before a space, folds it into an obsolete continuation the
    partner must reject or unfold into a different credential); a space splits it; a character outside ASCII is
    not one a bearer token may hold, and past Latin-1 cannot even be written. Nothing of
    the token itself is said."""
    if _SENDABLE.fullmatch(token):
        return None
    kinds = (("a line break", lambda c: c in "\r\n"),
             ("a control character", lambda c: (c < " " and c not in "\r\n") or c == "\x7f"),
             ("a space", lambda c: c == " "),
             ("a character outside ASCII", lambda c: c > "\x7f"))
    return " and ".join(name for name, hit in kinds if any(map(hit, token)))


def _shown_type(ttype) -> str:
    if not isinstance(ttype, str) or not _TOKEN_TYPE.fullmatch(ttype):
        return "a token_type that is not bearer (not recorded)"
    if len(ttype) > MAX_TOKEN_TYPE_CHARS:
        ttype = ttype[:MAX_TOKEN_TYPE_CHARS] + " [truncated]"
    return f"token_type '{ttype}', not bearer"


def read_token_response(resp) -> tuple:
    """(access_token, expires_in or None) from a 2xx token answer whose body arrived, or
    TokenResponseUnusable. RFC 6749 section 5.1: a JSON object with a non-empty
    `access_token`; a `token_type` other than bearer (any case) is refused, an absent one
    is read as bearer. A token the Authorization header cannot carry is refused HERE, at
    the boundary: sent on, a line break made the request raise and the event retry for
    ever as a transport error, a folded one went out malformed, and one outside Latin-1
    was blamed on the event URL. An unreadable `expires_in` is None (NaN included), a negative one
    (-Infinity included) 0, and one past MAX_TOKEN_LIFETIME_SECONDS (Infinity, or a
    number too large to add to a datetime) is capped there: an answer the worker cannot
    do arithmetic on must never raise out of the run and stop every partner's delivery."""
    if resp.truncated:
        raise TokenResponseUnusable("over the size cap")
    try:
        doc = json.loads(resp.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise TokenResponseUnusable("not JSON") from None
    if not isinstance(doc, dict) or "access_token" not in doc:
        raise TokenResponseUnusable("JSON with no access_token")
    token = doc["access_token"]
    if not isinstance(token, str) or not token:
        raise TokenResponseUnusable("an access_token that is empty or not a string")
    ttype = doc.get("token_type")
    if ttype is not None and str(ttype).lower() != "bearer":
        raise TokenResponseUnusable(_shown_type(ttype))
    bad = _unsendable(token)
    if bad:
        raise TokenResponseUnusable(f"an access_token holding {bad}, which no "
                                    f"Authorization header can carry", unsendable=True)
    expires_in = doc.get("expires_in")
    try:
        expires_in = int(expires_in) if expires_in is not None else None
    except OverflowError:                               # +/-Infinity (1e400 reads as one)
        expires_in = 0 if expires_in < 0 else MAX_TOKEN_LIFETIME_SECONDS
    except (TypeError, ValueError):                     # NaN, or not a number at all
        expires_in = None
    if expires_in is not None:
        expires_in = min(max(expires_in, 0), MAX_TOKEN_LIFETIME_SECONDS)
    return token, expires_in


def basic_credentials(client_id: str, secret: str) -> str:
    """The Authorization value for the client-credentials grant. RFC 6749 section 2.3.1:
    each half is form-urlencoded BEFORE being joined with ':' and base64-encoded, so a
    secret holding '+', '%' or ':' arrives intact at a conforming server."""
    raw = f"{quote_plus(client_id, safe='')}:{quote_plus(secret, safe='')}"
    return "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii")


class Tokens:
    """Per-run bearer tokens, keyed by endpoint, each valid until its `expires_in` (less a
    margin) runs out. A token without `expires_in` lives for the run; a 401 drops it."""

    def __init__(self):
        self._held = {}

    def get(self, key, at: datetime) -> Optional[str]:
        held = self._held.get(key)
        if held is None:
            return None
        token, until = held
        if until is not None and at >= until:
            del self._held[key]
            return None
        return token

    def put(self, key, token: str, expires_in: Optional[int], at: datetime) -> None:
        until = None
        if expires_in is not None:
            margin = min(TOKEN_EXPIRY_MARGIN_SECONDS, expires_in // 2)
            until = at + timedelta(seconds=max(0, expires_in - margin))
        self._held[key] = (token, until)

    def drop(self, key) -> None:
        self._held.pop(key, None)

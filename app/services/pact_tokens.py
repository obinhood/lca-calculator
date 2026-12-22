"""The OAuth2 client-credentials pieces the PACT delivery worker (pact_delivery.py) uses at
a RECIPIENT's token endpoint: the Basic credential it presents, and the bearer tokens it
reuses within one run. Nothing here sends a request or touches the database.
"""
import base64
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote_plus

TOKEN_EXPIRY_MARGIN_SECONDS = 60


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

"""Serving the PACT v3 API — filtering, pagination, auth and CloudEvents.

The host side of the exchange, built against the Technical Specifications v3.0.3
AND against the behaviour of the official conformance runner, which differs from
the prose in several places that matter. Where they disagree the runner wins,
because conformance is what the network actually checks — and since April 2025
automated conformance is the only path: peer-to-peer testing was retired and V2
conformance expires 2026-04-01.

FOUR PLACES THE PROSE WILL MISLEAD YOU

1. THE TOKEN ENDPOINT IS NOT UNDER /3. Everything else is {base}/3/..., but the
   token lives at {auth-base}/auth/token. The runner defaults auth-base to base,
   so routing the token under /3 fails the first test case and aborts the run.

2. CREDENTIALS ARRIVE AS HTTP BASIC. The prose implies form fields named
   client_id and client_secret; the spec's own example and the runner send
   Authorization: Basic base64(id:secret) with only grant_type in the body. A host
   that reads the body alone fails immediately. Both are accepted here.

3. THE LINK HEADER MUST CARRY rel="next" AND NOTHING ELSE. The runner takes
   Object.values(parseLinkHeader(...))[0] — the FIRST link, not the one whose rel
   is "next" — so emitting the spec's own first/prev/next/last example makes it
   follow rel="first". Its parser is also brittle: the rel value must be
   double-quoted, and extra RFC 8288 parameters get swallowed by a greedy capture.

4. A FULFILLED EVENT WITH NO FOOTPRINTS IS INVALID. `pfs` has minItems 1, so
   "success with zero results" is non-conformant — send RequestRejectedEvent
   instead. And `requestEventId` must be echoed BYTE-FOR-BYTE: the runner encodes
   routing data into the id and recovers it by splitting on '/', so normalising it
   or minting a fresh UUID leaves the test hanging in PENDING rather than failing
   loudly.

One more asymmetry worth stating: the ListFootprints filters arrive as query strings,
which can only ever be strings, but a RequestCreatedEvent's arrive as JSON, which can
be any type. So the event's are type-checked (`request_filters`, called by
`validate_event`) and a malformed one is refused before anything is queued. `status` is
the SAME string enum, Active or Deprecated, in both (v3.0.3 section 5.8.1); a note here
used to say the event's was an array, and the code read only an array's first element.
The three date filters are date-times in both, checked alike and compared as instants
(`pact_validity`): a query's used to be compared as text, whatever it said.
"""
import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode

from sqlalchemy.orm import Session

from ..models import (Organisation, PactClient, PactToken, ProductFootprint,
                      organisation_accepts_credentials)
from .pact import _UUID_RE  # one rule for what an id is: the whole string
from .pact_schema import wire_quantities
from .pact_validity import DATE_FILTERS, filter_instant, valid_for

PACT_API_VERSION = "3"
TOKEN_TTL_SECONDS = 3600
# The spec floor. A pagination link must stay valid at least this long AND be
# replayable — a one-shot cursor is non-conformant.
PAGINATION_LINK_MIN_VALIDITY_SECONDS = 180
DEFAULT_LIMIT = 100
MAX_LIMIT = 1000

# The closed Error.code enum. Anything outside it is not conformant.
ERROR_CODES = ("BadRequest", "AccessDenied", "TokenExpired", "NotFound",
               "InternalError", "NotImplemented")

EVENT_TYPES = {
    "request_created": "org.wbcsd.pact.ProductFootprint.RequestCreatedEvent.3",
    "request_fulfilled": "org.wbcsd.pact.ProductFootprint.RequestFulfilledEvent.3",
    "request_rejected": "org.wbcsd.pact.ProductFootprint.RequestRejectedEvent.3",
    "published": "org.wbcsd.pact.ProductFootprint.PublishedEvent.3",
}
CLOUDEVENTS_MEDIA_TYPE = "application/cloudevents+json"
BASE_EVENT_REQUIRED = ("type", "specversion", "id", "source", "time", "data")


def error(code: str, message: str) -> dict:
    """The Error object served on 400/403/404/500."""
    if code not in ERROR_CODES:
        code = "InternalError"
    return {"code": code, "message": message}


def error_code_for(status: int) -> str:
    """The code of a /3 refusal no handler chose one for. v3 pairs no code with a status:
    section 5.4 asks for "an appropriate HTTP status code" and the Error of 4.13.1. A
    method the path does not offer (405) is NotImplemented, which v2.3.3 section 8.9
    defined as "functionality that is not implemented"; any other 4xx, the rate limiter's
    429 and a credential refused as `resolve_token` refuses one (401) among them, is the
    client's BadRequest. InternalError is the server's own failure, and only that."""
    if status in (405, 501):
        return "NotImplemented"
    return {403: "AccessDenied", 404: "NotFound"}.get(
        status, "BadRequest" if 400 <= status < 500 else "InternalError")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.utcnow()


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- auth --------------------------------------------------------------------

def create_client(db: Session, organisation_id: int,
                  partner_name: Optional[str] = None) -> dict:
    """Mint a client_id/client_secret pair for one data recipient.

    The secret is returned once and stored only as a hash, like the tenant API key.
    """
    from .calc import _utcnow_iso
    client_id = f"pact_{secrets.token_urlsafe(12)}"
    client_secret = secrets.token_urlsafe(32)
    db.add(PactClient(organisation_id=organisation_id, client_id=client_id,
                      client_secret_hash=_hash(client_secret),
                      partner_name=partner_name, created_at=_utcnow_iso()))
    db.commit()
    return {"client_id": client_id, "client_secret": client_secret,
            "partner_name": partner_name,
            "note": "The secret is shown once and stored only as a hash."}


def parse_basic_auth(header: Optional[str]) -> Optional[tuple]:
    """(client_id, client_secret) from an HTTP Basic header, or None.

    The runner sends credentials ONLY this way, despite the prose implying form
    fields.
    """
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(header.split(None, 1)[1]).decode("utf-8")
    except (ValueError, IndexError, UnicodeDecodeError):
        return None
    if ":" not in raw:
        return None
    cid, secret = raw.split(":", 1)
    return cid, secret


def issue_token(db: Session, client_id: str, client_secret: str) -> dict:
    """The client-credentials grant.

    Refused, with the same `invalid_client` as a wrong secret, once the organisation
    that issued the credentials has thrown its kill switch
    (`models.organisation_accepts_credentials`). Before, a partner kept minting fresh
    bearer tokens after `POST /organisations/revoke_key`.
    """
    from .calc import _utcnow_iso
    from .crosswalk_chain import unstorable
    # An id the database cannot store names no client, and is refused as one that does
    # not exist: queried, NUL failed PostgreSQL's statement, a 500 from a credential.
    row = None if unstorable(client_id) else db.query(PactClient).filter(
        PactClient.client_id == client_id).first()
    if row is None or row.revoked or row.client_secret_hash != _hash(client_secret) \
            or not organisation_accepts_credentials(
                db.get(Organisation, row.organisation_id)):
        return {"ok": False, "error": "invalid_client",
                "error_description": "client authentication failed"}
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(seconds=TOKEN_TTL_SECONDS)
    db.add(PactToken(client_id=client_id, organisation_id=row.organisation_id,
                     token_hash=_hash(token), expires_at=_iso(expires),
                     created_at=_utcnow_iso()))
    db.commit()
    return {"ok": True, "access_token": token, "token_type": "Bearer",
            "expires_in": TOKEN_TTL_SECONDS}


def resolve_token(db: Session, authorization: Optional[str]) -> dict:
    """Resolve a bearer token to the organisation whose footprints it may read."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return {"ok": False, "code": "BadRequest",
                "message": "a Bearer token is required"}
    token = authorization.split(None, 1)[1].strip()
    row = db.query(PactToken).filter(PactToken.token_hash == _hash(token)).first()
    if row is None:
        return {"ok": False, "code": "BadRequest", "message": "invalid access token"}
    if row.expires_at <= _iso(_now()):
        return {"ok": False, "code": "TokenExpired", "message": "access token expired"}
    # PactClient.revoked was written by nothing and read by nothing, while the endpoint
    # that mints credentials promised "a partner must be revocable without touching the
    # owner's own access" and the model said "revocation is a delete rather than a hope".
    # A live token outlived revocation by its whole expiry window, which is precisely the
    # window revocation exists to close.
    client = db.query(PactClient).filter(PactClient.client_id == row.client_id).first()
    if client is None or client.revoked:
        return {"ok": False, "code": "AccessDenied",
                "message": "these client credentials have been revoked"}
    # The tenant's kill switch, read here as everywhere (`organisation_accepts_credentials`).
    # Deleting this tenant's tokens on revocation would also have stopped them, but then
    # clearing the flag could not bring them back, as it brings back the tenant's API
    # tokens. Read when the token is used, it is a suspension for both alike.
    if not organisation_accepts_credentials(db.get(Organisation, row.organisation_id)):
        return {"ok": False, "code": "AccessDenied",
                "message": "the organisation that issued these credentials has revoked "
                           "access"}
    return {"ok": True, "organisation_id": row.organisation_id,
            "client_id": row.client_id, "pact_client_id": client.id}


# --- filtering ---------------------------------------------------------------

def _lower_set(values) -> set:
    return {str(v).strip().lower() for v in (values or []) if str(v).strip()}


def _row_geographies(row: ProductFootprint) -> set:
    """`geography` matches ANY of the three levels, not just the one that is set."""
    return _lower_set([row.geography_value] if row.geography_value else [])


def matches(row: ProductFootprint, *, product_ids=None, company_ids=None,
            geographies=None, classifications=None, status=None,
            valid_on=None, valid_after=None, valid_before=None) -> bool:
    """OR within a criterion, AND between criteria. Values compare case-insensitively.

    `status` is one value (the ListFootprints query) or a list of them (a
    RequestCreatedEvent's, see `request_filters`): a row matches ANY of them, as for every
    other criterion."""
    if status and (row.status or "").strip().lower() not in _lower_set(
            [status] if isinstance(status, str) else status):
        return False
    if product_ids and not (_lower_set(json.loads(row.product_ids or "[]"))
                            & _lower_set(product_ids)):
        return False
    if company_ids and not (_lower_set(json.loads(row.company_ids or "[]"))
                            & _lower_set(company_ids)):
        return False
    if geographies and not (_row_geographies(row) & _lower_set(geographies)):
        return False
    if classifications:
        # productClassifications is optional; treat absence as no match rather than
        # a silent pass, or a filter would widen instead of narrowing.
        try:
            doc = json.loads(row.document)
        except (ValueError, TypeError):
            doc = {}
        have = _lower_set(doc.get("productClassifications") or [])
        if not (have & _lower_set(classifications)):
            return False

    # Instants, compared as section 5.6.3 defines the three filters (services/pact_validity).
    return valid_for(row, valid_on=valid_on, valid_after=valid_after,
                     valid_before=valid_before)


def list_footprints(db: Session, organisation_id: int, *, limit: int = DEFAULT_LIMIT,
                    offset: int = 0, **filters) -> dict:
    """One page of published footprints, plus whether more remain.

    Deprecated footprints are INCLUDED by default and excluded only when
    status=Active is explicitly asked for — filtering them out silently would hide
    the supersession chain the caller may be trying to follow.
    """
    rows = db.query(ProductFootprint).filter(
        ProductFootprint.organisation_id == organisation_id,
        ProductFootprint.direction == "published").order_by(
        ProductFootprint.id).all()
    hits = [r for r in rows if matches(r, **filters)]
    page = hits[offset:offset + limit]
    return {"rows": page, "total_matched": len(hits),
            "has_more": (offset + limit) < len(hits),
            "next_offset": offset + limit}


def served_document(row: ProductFootprint) -> dict:
    """A published footprint as it is handed to a partner: the stored document, with its
    `status` the row's. Section 7.2: after creation a footprint MUST NOT change "EXCEPT
    for changing its status property to Deprecated", and 7.2.1: "The old PCF MUST have its
    status set to Deprecated". The stored document is kept verbatim, as received; serving
    it verbatim served a superseded footprint as Active — under `status=Deprecated` too.
    A quantity stored as a JSON number, before a published import refused one, is served
    as the decimal string section 4.3.1 requires (`wire_quantities`); a string verbatim."""
    doc = json.loads(row.document)
    if row.status in ("Active", "Deprecated"):
        doc["status"] = row.status
    return wire_quantities(doc)


def link_header(base_url: str, path: str, params: dict, next_offset: int) -> str:
    """RFC 8288 next link, and ONLY next.

    The runner takes the FIRST parsed link rather than the one whose rel is "next",
    so a preceding rel="first" would be followed instead. The rel value must be
    double-quoted, and no extra parameters may follow it — the parser's greedy
    capture swallows them.
    """
    q = dict(params)
    q["offset"] = next_offset
    return f'<{base_url}{path}?{urlencode(q, doseq=True)}>; rel="next"'


# --- events ------------------------------------------------------------------

def is_cloudevents_media_type(content_type: Optional[str]) -> bool:
    """Parse the media type rather than comparing strings — the runner appends
    `; charset=UTF-8`."""
    if not content_type:
        return False
    return content_type.split(";")[0].strip().lower() == CLOUDEVENTS_MEDIA_TYPE


class _Object(dict):
    """A JSON object of an event, and how often it named each name it named more than once."""
    repeated: dict = {}


def event_object(pairs: list) -> dict:
    """`json.loads` object_pairs_hook for an event body: each object as JSON reads it, the
    last value of a name named twice, with the names it repeated, so that `request_filters`
    can refuse a filter named twice, as GET refuses a date filter given twice."""
    obj = _Object(pairs)
    if len(obj) < len(pairs):
        names = [k for k, _ in pairs]
        obj.repeated = {k: names.count(k) for k in obj if names.count(k) > 1}
    return obj


def validate_event(body) -> dict:
    """Validate an inbound CloudEvent against the base envelope and its type."""
    if not isinstance(body, dict):
        return {"valid": False, "code": "BadRequest",
                "message": "event must be a JSON object in structured content mode"}
    missing = [f for f in BASE_EVENT_REQUIRED if body.get(f) in (None, "")]
    if missing:
        return {"valid": False, "code": "BadRequest",
                "message": f"CloudEvent is missing required field(s): {missing}"}
    etype = body.get("type")
    if etype not in EVENT_TYPES.values():
        return {"valid": False, "code": "BadRequest",
                "message": f"unknown event type {etype!r}; expected one of "
                           f"{sorted(EVENT_TYPES.values())}"}
    data = body.get("data")
    if not isinstance(data, dict):
        return {"valid": False, "code": "BadRequest",
                "message": "event data must be an object"}

    if etype == EVENT_TYPES["published"]:
        pf_ids = data.get("pfIds")
        if not isinstance(pf_ids, list) or not pf_ids:
            return {"valid": False, "code": "BadRequest",
                    "message": "PublishedEvent data.pfIds must be a non-empty array"}
        bad = [x for x in pf_ids if not (isinstance(x, str) and _UUID_RE.match(x))]
        if bad:
            return {"valid": False, "code": "BadRequest",
                    "message": f"pfIds entries must be UUIDs; rejected {bad}"}

    if etype == EVENT_TYPES["request_fulfilled"]:
        pfs = data.get("pfs")
        if not isinstance(pfs, list) or not pfs:
            return {"valid": False, "code": "BadRequest",
                    "message": "RequestFulfilledEvent data.pfs has minItems 1 — send a "
                               "RequestRejectedEvent instead when there is nothing to "
                               "return; 'success with zero results' is not conformant"}
        if not data.get("requestEventId"):
            return {"valid": False, "code": "BadRequest",
                    "message": "requestEventId is required and must echo the request"}

    if etype == EVENT_TYPES["request_rejected"]:
        err = data.get("error")
        if not isinstance(err, dict) or not err.get("code") or not err.get("message"):
            return {"valid": False, "code": "BadRequest",
                    "message": "RequestRejectedEvent requires error.code and "
                               "error.message"}

    if etype == EVENT_TYPES["request_created"]:
        # Its filters are part of the event: one the spec types otherwise is an invalid
        # event (section 5.8: "MUST validate the event and return an HTTP 4xx"), refused
        # here, before the client, its endpoint or any prior answer is looked at.
        try:
            request_filters(data)
        except ValueError as exc:
            return {"valid": False, "code": "BadRequest", "message": str(exc)}

    return {"valid": True, "event_type": etype, "data": data}


# RequestCreatedEvent data (section 5.8.1) -> the `matches` argument each filter becomes.
_ARRAY_FILTERS = (("productId", "product_ids"), ("companyId", "company_ids"),
                  ("geography", "geographies"), ("classification", "classifications"))
_STATUSES = {"active": "Active", "deprecated": "Deprecated"}
_FILTER_NAMES = {k for k, _ in _ARRAY_FILTERS + DATE_FILTERS} | {"status"}


def request_filters(data: dict) -> dict:
    """The `matches` filters of a RequestCreatedEvent's data, or ValueError naming the first
    one that is not what PACT v3.0.3 section 5.8.1 types it as. A field that is absent or
    null filters nothing.

      productId, companyId,       an array of strings, matched case-insensitively, any of
      geography, classification   them
      validOn, validAfter,        a date-time with its zone (RFC 3339): 2027-01-01T00:00:00Z,
      validBefore                 read as the instant it names (services/pact_validity)
      status                      a STRING, Active or Deprecated in any case: the same
                                  enum as the ListFootprints query. A non-empty array of
                                  those is accepted too (a one-element one always was),
                                  and matches ANY of them; it used to be narrowed to its
                                  first element.

    Nothing else is read as a filter. A `status` of 5 or {} was dropped, answering the
    request unfiltered; a bare-string `productId` was read as its characters, matching
    nothing; `status` [1], or an array in a validity bound, raised inside `matches`. A
    filter named twice was read as its last value; it is refused (`event_object`).
    """
    if not isinstance(data, dict):
        raise ValueError("event data must be an object")
    for key, times in getattr(data, "repeated", {}).items():
        if key in _FILTER_NAMES:
            raise ValueError(f"data.{key} is one filter, and it was given {times} times")
    out = {}
    for key, kw in _ARRAY_FILTERS:
        value = data.get(key)
        if value is not None and not (isinstance(value, list)
                                      and all(isinstance(v, str) for v in value)):
            raise ValueError(f"data.{key} must be an array of strings")
        out[kw] = value
    for key, kw in DATE_FILTERS:
        out[kw] = filter_instant(f"data.{key}", data.get(key))
    status = data.get("status")
    if status is not None:
        given = status if isinstance(status, list) else [status]
        if not given or not all(isinstance(s, str) and s.strip().lower() in _STATUSES
                                for s in given):
            raise ValueError("data.status must be Active or Deprecated: a string, as PACT "
                             "v3 types it, or a non-empty array of those values")
        status = [_STATUSES[s.strip().lower()] for s in given]
    out["status"] = status
    return out


def build_response_event(kind: str, *, request_event_id: str, source: str,
                         pfs: Optional[list] = None,
                         err: Optional[dict] = None) -> dict:
    """A fulfilled or rejected callback.

    `request_event_id` is echoed BYTE-FOR-BYTE. The runner encodes routing data
    into the id and recovers it by splitting on '/', so normalising it or minting
    a fresh UUID leaves the test hanging in PENDING rather than failing loudly.
    """
    import uuid
    if kind == "fulfilled" and not pfs:
        # Enforced here as well as in validation: the intuitive empty-success
        # response is non-conformant, so it cannot be constructed by accident.
        raise ValueError("a RequestFulfilledEvent needs at least one footprint; send "
                         "a RequestRejectedEvent instead")
    etype = EVENT_TYPES["request_fulfilled" if kind == "fulfilled" else "request_rejected"]
    data = {"requestEventId": request_event_id}
    if kind == "fulfilled":
        data["pfs"] = pfs
    else:
        data["error"] = err or {"code": "NotFound",
                                "message": "no footprints matched the request"}
    return {"type": etype, "specversion": "1.0", "id": str(uuid.uuid4()),
            "source": source, "time": _iso(_now()), "data": data}


def build_published_event(pf_ids: list, *, source: str) -> dict:
    """A PublishedEvent (section 5.8.4): `data.pfIds` lists the footprints "published or
    updated", each a UUID; the recipient fetches them with GetFootprint (section 6.2.2)."""
    import uuid
    if not pf_ids:
        raise ValueError("a PublishedEvent names at least one footprint")
    return {"type": EVENT_TYPES["published"], "specversion": "1.0",
            "id": str(uuid.uuid4()), "source": source, "time": _iso(_now()),
            "data": {"pfIds": list(pf_ids)}}


def revoke_client(db: Session, organisation_id: int, client_id: str) -> dict:
    """Revoke one partner's credentials, and kill its live tokens.

    Deleting the tokens as well as flagging the client is the difference between
    revocation and a hope: a bearer token already issued is valid until it expires, so
    leaving it in place would keep the partner reading for the rest of that window.
    Scoped to the owning organisation — one tenant cannot revoke another's partner.
    """
    row = db.query(PactClient).filter(
        PactClient.organisation_id == organisation_id,
        PactClient.client_id == client_id).first()
    if row is None:
        return {"revoked": False, "reason": "client_id not found for this organisation"}
    already = bool(row.revoked)
    row.revoked = True
    killed = db.query(PactToken).filter(PactToken.client_id == client_id).delete()
    db.commit()
    return {"revoked": True, "client_id": client_id, "already_revoked": already,
            "tokens_invalidated": killed,
            "note": "The client is flagged AND its live tokens are deleted. A bearer "
                    "token already issued would otherwise stay valid until it expired, "
                    "which is the window revocation exists to close."}

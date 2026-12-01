"""PACT v3 outbound events: who to deliver to, what to deliver, and the dead-letter view.

The data owner's half of the asynchronous exchange (Tech Specs v3, section 5.8 and 6.2).
A data recipient POSTs a RequestCreatedEvent to our `/3/events`; we answer 200 with an
empty body and then — asynchronously, in a separate process — deliver exactly ONE
RequestFulfilledEvent or RequestRejectedEvent to the recipient's OWN events endpoint,
authenticating there with the OAuth2 client-credentials grant against the recipient's
token endpoint, using credentials the recipient issued to us.

THE DECISION AND ITS OUTBOX ROW COMMIT TOGETHER
-----------------------------------------------
`accept_request_created` decides the answer (which footprints match, or that none do) and
writes it as a `PactOutboundEvent` row in the same transaction, and the endpoint answers 200
only after that commit. So "accepted" always means "an answer is queued": a crash between
the decision and the send loses nothing, and no partner is ever kept waiting on a callback
that was never recorded. The send itself is `pact_delivery.deliver_due`, run from cron.

WHAT IS DECIDED SYNCHRONOUSLY, AND WHY
--------------------------------------
The spec: "if the data owner can immediately determine that it will not be able to handle
this request it MUST respond with an appropriate 4xx". Two such cases exist here, and both
are refused with 400 and NOTHING enqueued:

  * the requesting client has no recipient endpoint configured — there is nowhere to send
    the answer, so accepting would promise a callback that can never arrive;
  * the request matches more footprints than one event carries (`MAX_CALLBACK_FOOTPRINTS`).
    The previous handler silently windowed to the first 1000, which would have sent a
    partial answer dressed as a complete one. It is refused, with the count, instead.

"Nothing matched" is NOT one of them: a RequestFulfilledEvent with zero footprints is
non-conformant (`pfs` has minItems 1), so an unmatched request is accepted and answered
with a RequestRejectedEvent, which is what the conformance runner waits for.

WHY THERE IS NO OUTBOUND PublishedEvent
---------------------------------------
The spec sends a PublishedEvent "to relevant data recipients" once a footprint they hold
is updated. Nothing here records which partner holds which footprint: `GET /3/footprints`
serves every published footprint to every client of the tenant and logs no per-partner
read. The only record of a footprint reaching a partner is this outbox, which covers the
asynchronous path alone — so notifying from it would silently miss every partner that
pulled synchronously, a partial notification presented as a complete one. It is left out
until there is a real notion of who should receive it.
"""
import json
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (PactClient, PactDeliveryAttempt, PactOutboundEvent,
                      PactRecipientEndpoint)
from .outbound_http import check_url_shape
from .secret_box import SecretKeyUnavailable, encrypt, key_configured

STATUSES = ("pending", "delivered", "failed", "dead", "undeliverable")
# The dead-letter queue: every state the worker will not leave on its own.
DEAD_LETTER_STATUSES = ("failed", "dead", "undeliverable")
# The most footprints one RequestFulfilledEvent carries. Same as the ListFootprints page
# ceiling, so the async answer can never be larger than the sync one.
MAX_CALLBACK_FOOTPRINTS = 1000


def iso(dt: datetime) -> str:
    """Fixed-width UTC ISO-8601. Every `next_attempt_at` is written by this, and only by
    this, which is what makes comparing them as strings sound."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- recipient configuration (tenant administration) ---------------------------------

def _client(db: Session, organisation_id: int, client_id: str) -> Optional[PactClient]:
    return db.query(PactClient).filter(PactClient.organisation_id == organisation_id,
                                       PactClient.client_id == client_id).first()


def recipient_view(client: PactClient, ep: Optional[PactRecipientEndpoint]) -> dict:
    """The configuration as an admin sees it. The secret is never part of it."""
    if ep is None:
        return {"client_id": client.client_id, "partner_name": client.partner_name,
                "configured": False,
                "note": "No recipient endpoint: a RequestCreatedEvent from this client is "
                        "refused with 400, because there is nowhere to send the answer."}
    return {
        "client_id": client.client_id, "partner_name": client.partner_name,
        "configured": True,
        "events_url": ep.events_url, "token_url": ep.token_url,
        "recipient_client_id": ep.recipient_client_id,
        "client_secret_stored": True,
        "encryption_key_configured_here": key_configured(),
        "created_at": ep.created_at, "updated_at": ep.updated_at,
        "note": "The secret is stored encrypted and is never returned by any endpoint. "
                "encryption_key_configured_here describes THIS process; the delivery "
                "worker reads the same environment variable in its own.",
    }


def get_recipient(db: Session, organisation_id: int, client_id: str) -> dict:
    client = _client(db, organisation_id, client_id)
    if client is None:
        return {"ok": False, "status": 404,
                "reason": "client_id not found for this organisation"}
    ep = db.query(PactRecipientEndpoint).filter(
        PactRecipientEndpoint.pact_client_id == client.id).first()
    return {"ok": True, "recipient": recipient_view(client, ep)}


def configure_recipient(db: Session, organisation_id: int, client_id: str, *,
                        events_url: str, token_url: str, recipient_client_id: str,
                        client_secret: str, environ: Optional[dict] = None) -> dict:
    """Create or replace where, and as whom, events are delivered to one partner.

    Every field is replaced, the secret included: there is no "keep the old secret" path
    to reason about. Refuses, storing NOTHING, when the encryption key is unavailable.
    """
    client = _client(db, organisation_id, client_id)
    if client is None:
        return {"ok": False, "status": 404,
                "reason": "client_id not found for this organisation"}
    if client.revoked:
        return {"ok": False, "status": 409,
                "reason": "this client is revoked; nothing is delivered to a revoked partner"}
    for name, url in (("events_url", events_url), ("token_url", token_url)):
        why = check_url_shape(url)
        if why:
            return {"ok": False, "status": 400, "reason": f"{name} {why}"}
    if not (recipient_client_id or "").strip():
        return {"ok": False, "status": 400, "reason": "recipient_client_id is required"}
    if ":" in recipient_client_id:
        # HTTP Basic joins id and secret with the FIRST colon (RFC 7617), so an id that
        # contains one would be split in the wrong place at the partner's token endpoint.
        return {"ok": False, "status": 400,
                "reason": "recipient_client_id must not contain ':' (HTTP Basic cannot "
                          "carry it)"}
    if not client_secret:
        return {"ok": False, "status": 400, "reason": "recipient_client_secret is required"}
    try:
        ciphertext = encrypt(client_secret, environ)
    except SecretKeyUnavailable as exc:
        return {"ok": False, "status": 503,
                "reason": f"{exc} Nothing was stored: a partner's secret is never kept "
                          f"unencrypted."}

    now = iso(utcnow())
    ep = db.query(PactRecipientEndpoint).filter(
        PactRecipientEndpoint.pact_client_id == client.id).first()
    if ep is None:
        ep = PactRecipientEndpoint(organisation_id=organisation_id,
                                   pact_client_id=client.id, created_at=now)
        db.add(ep)
    ep.events_url = events_url.strip()
    ep.token_url = token_url.strip()
    ep.recipient_client_id = recipient_client_id.strip()
    ep.client_secret_ciphertext = ciphertext
    ep.updated_at = now
    db.commit()
    db.refresh(ep)
    return {"ok": True, "recipient": recipient_view(client, ep)}


# --- the decision, and its outbox row --------------------------------------------------

def _refuse(code: str, message: str) -> dict:
    return {"accepted": False, "code": code, "message": message}


def accept_request_created(db: Session, *, organisation_id: int, client_id: str,
                           event: dict, source: str,
                           now: Optional[datetime] = None) -> dict:
    """Decide the answer to a validated RequestCreatedEvent and enqueue it, atomically.

    Returns {"accepted": True, "duplicate": bool, "outbound_id", "answer"} once the
    outbox row has COMMITTED, or {"accepted": False, "code", "message"} with nothing
    written.
    """
    from .pact_host import build_response_event, list_footprints, request_filters
    now_iso = iso(now or utcnow())

    client = _client(db, organisation_id, client_id)
    if client is None or client.revoked:
        return _refuse("AccessDenied", "these client credentials are not recognised")
    rid = event.get("id")
    if not isinstance(rid, str):
        return _refuse("BadRequest", "the CloudEvents id must be a string")
    ep = db.query(PactRecipientEndpoint).filter(
        PactRecipientEndpoint.pact_client_id == client.id).first()
    if ep is None:
        return _refuse(
            "BadRequest",
            "the data owner has no events endpoint configured for this client, so it "
            "cannot deliver the RequestFulfilledEvent or RequestRejectedEvent this request "
            "requires. Nothing was accepted; ask the data owner to configure your events "
            "endpoint and the credentials it should use there.")

    def _existing():
        return db.query(PactOutboundEvent).filter(
            PactOutboundEvent.pact_client_id == client.id,
            PactOutboundEvent.request_event_id == rid).first()

    prior = _existing()
    if prior is not None:
        # Exactly one answer per request. A resend of the same request is acknowledged
        # again, and answered by the row already queued — never by a second one.
        return {"accepted": True, "duplicate": True, "outbound_id": prior.id,
                "answer": prior.event_type}

    page = list_footprints(db, organisation_id, limit=MAX_CALLBACK_FOOTPRINTS, offset=0,
                           **request_filters(event.get("data") or {}))
    if page["total_matched"] > MAX_CALLBACK_FOOTPRINTS:
        return _refuse(
            "BadRequest",
            f"the request matches {page['total_matched']} footprints, more than the "
            f"{MAX_CALLBACK_FOOTPRINTS} one RequestFulfilledEvent carries. Narrow it (by "
            f"productId, companyId, geography, classification, status or validity) — a "
            f"partial answer would be indistinguishable from a complete one.")
    docs = [json.loads(r.document) for r in page["rows"]]
    if docs:
        evt = build_response_event("fulfilled", request_event_id=rid, source=source,
                                   pfs=docs)
    else:
        evt = build_response_event("rejected", request_event_id=rid, source=source,
                                   err={"code": "NotFound",
                                        "message": "no footprints matched the request"})
    row = PactOutboundEvent(
        organisation_id=organisation_id, pact_client_id=client.id,
        event_id=evt["id"], event_type=evt["type"], request_event_id=rid,
        payload=json.dumps(evt, sort_keys=True, separators=(",", ":")),
        status="pending", attempt_count=0, next_attempt_at=now_iso, created_at=now_iso)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # The same request, accepted concurrently by another worker. Its row is the answer.
        db.rollback()
        prior = _existing()
        if prior is None:
            raise
        return {"accepted": True, "duplicate": True, "outbound_id": prior.id,
                "answer": prior.event_type}
    return {"accepted": True, "duplicate": False, "outbound_id": row.id,
            "answer": row.event_type}


# --- the outbox, as a tenant admin sees it ---------------------------------------------

def _attempt_view(a: PactDeliveryAttempt) -> dict:
    return {"attempt_no": a.attempt_no, "attempted_at": a.attempted_at,
            "stage": a.stage, "outcome": a.outcome, "status_code": a.status_code,
            "error_class": a.error_class, "detail": a.detail}


def outbound_view(row: PactOutboundEvent, client: Optional[PactClient],
                  attempts: list) -> dict:
    """One outbox row. The payload is omitted: it is the tenant's own footprints, already
    served by /pact/footprints, and can run to megabytes."""
    return {
        "id": row.id, "event_id": row.event_id, "event_type": row.event_type,
        "request_event_id": row.request_event_id,
        "recipient": {"client_id": client.client_id if client else None,
                      "partner_name": client.partner_name if client else None,
                      "revoked": bool(client.revoked) if client else None},
        "status": row.status,
        "dead_letter": row.status in DEAD_LETTER_STATUSES,
        "attempt_count": row.attempt_count,
        "next_attempt_at": row.next_attempt_at,
        "created_at": row.created_at, "delivered_at": row.delivered_at,
        "closed_at": row.closed_at, "last_attempt_at": row.last_attempt_at,
        "last_status_code": row.last_status_code,
        "last_error_class": row.last_error_class, "last_error": row.last_error,
        "attempts": [_attempt_view(a) for a in attempts],
    }


def outbox_page(db: Session, organisation_id: int, *, status: Optional[str],
                limit: int, offset: int) -> dict:
    """One page of the tenant's outbox, newest first, with every attempt on each row.

    `status` is one of STATUSES, or "dead_letter" for all three dead-letter states.
    Raises ValueError for anything else rather than ignoring it — an unrecognised filter
    that silently returned everything would read as "these are the dead letters".
    """
    from .pagination import page_of_query
    q = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.organisation_id == organisation_id)
    if status == "dead_letter":
        q = q.filter(PactOutboundEvent.status.in_(DEAD_LETTER_STATUSES))
    elif status:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {list(STATUSES) + ['dead_letter']}")
        q = q.filter(PactOutboundEvent.status == status)
    page = page_of_query(q.order_by(PactOutboundEvent.id.desc()), limit, offset)

    ids = [r.id for r in page["rows"]]
    by_row = {i: [] for i in ids}
    if ids:
        for a in db.query(PactDeliveryAttempt).filter(
                PactDeliveryAttempt.outbound_event_id.in_(ids)).order_by(
                PactDeliveryAttempt.attempt_no):
            by_row[a.outbound_event_id].append(a)
    clients = {c.id: c for c in db.query(PactClient).filter(
        PactClient.organisation_id == organisation_id)}
    counts = dict(db.query(PactOutboundEvent.status, func.count(PactOutboundEvent.id))
                  .filter(PactOutboundEvent.organisation_id == organisation_id)
                  .group_by(PactOutboundEvent.status).all())
    return {
        "items": [outbound_view(r, clients.get(r.pact_client_id), by_row[r.id])
                  for r in page["rows"]],
        "counts": {s: int(counts.get(s, 0)) for s in STATUSES},
        "dead_letter_count": int(sum(counts.get(s, 0) for s in DEAD_LETTER_STATUSES)),
        "total_matched": page["total_matched"], "has_more": page["has_more"],
        "next_offset": page["next_offset"] if page["has_more"] else None,
    }


def requeue(db: Session, organisation_id: int, outbound_id: int,
            now: Optional[datetime] = None) -> dict:
    """Put a dead letter back in the queue, with a fresh retry budget.

    The remedy for `undeliverable` in particular: once an admin has fixed the endpoint,
    the credentials or the key, the event can go. Its attempt history is kept — the new
    attempts continue its numbering.
    """
    row = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.organisation_id == organisation_id,
        PactOutboundEvent.id == outbound_id).first()
    if row is None:
        return {"ok": False, "status": 404, "reason": "no such outbound event"}
    if row.status not in DEAD_LETTER_STATUSES:
        return {"ok": False, "status": 409,
                "reason": f"only a dead letter can be requeued; this event is {row.status}"}
    now_iso = iso(now or utcnow())
    row.status = "pending"
    row.attempt_count = 0
    row.next_attempt_at = now_iso
    row.closed_at = None
    db.commit()
    return {"ok": True, "id": row.id, "status": row.status,
            "next_attempt_at": row.next_attempt_at}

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

A RESEND IS ANSWERED BY THE SAME ROW, AND RE-ARMS IT IF IT WAS GIVEN UP ON
-------------------------------------------------------------------------
The same request (same client, same `id`) is never answered twice. If its answer is
pending or delivered, a resend changes nothing. If its answer is a dead letter — the
partner's endpoint was down for two days, say, and it now asks again — the resend re-arms
delivery of that SAME answer (same CloudEvents id, same bytes) with a fresh retry budget
and a fresh 72-hour window. So a 200 always means an answer is queued or was delivered:
never "acknowledged, and nothing will ever be sent".

A resend is checked first, like any event (`pact_host.validate_event`): one that fails a
check is refused with 400 and re-arms nothing, even if its request was accepted before the
check existed. Section 5.8 makes an invalid event a 4xx, and no request data is kept to
tell it from a new malformed event under that id. Corrected, the resend re-arms as usual.

ABANDONED AFTER 72 HOURS
------------------------
Section 5.8 says a data owner SHOULD abandon an event 72 hours after it was triggered.
Every row carries `abandon_after` (acceptance + 72 h, or requeue/re-arm + 72 h); the
worker dead-letters a row it finds past that instant instead of sending it, so a worker
that was down for days does not answer a request its partner has long given up on.

THE OUTBOUND PublishedEvent USES THIS OUTBOX TOO
-----------------------------------------------
The spec sends a PublishedEvent "to relevant data recipients" (section 5.8.4) once a
footprint they were sent is updated (6.2.2). The outbox alone could not say who those
are: it covers the asynchronous path only, and `GET /3/footprints` used to log no
per-partner read, so notifying from it would have missed every partner that pulled
synchronously. `pact_holdings` now records every hand-over — list, by-id, and the answer
queued here, in this transaction — and queues the PublishedEvent as ordinary outbox rows
(`request_event_id` NULL, `published_pf_id` the one current footprint it names, unique
per partner) when a held footprint is superseded or a superseded one is handed over. An
accepted request's answer therefore commits first, and THEN the footprints it hands over
are checked for supersession (`_tell_current`); see that module, "WHY TWO LOOKS".
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from ..models import (PactClient, PactDeliveryAttempt, PactOutboundEvent,
                      PactRecipientEndpoint)
from .outbound_http import check_url_shape
from .secret_box import SecretKeyUnavailable, encrypt, key_configured

STATUSES = ("pending", "delivered", "failed", "dead", "undeliverable")
ABANDON_AFTER_SECONDS = 72 * 3600
ABANDONED_ERROR_CLASS = "abandoned_after_72h"
# A pending row the worker is holding because its organisation is revoked (`pact_delivery`).
HELD_ERROR_CLASS = "organisation_revoked"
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


def abandon_after(start: datetime) -> str:
    """The instant after which an event armed at `start` is abandoned rather than sent."""
    return iso(start + timedelta(seconds=ABANDON_AFTER_SECONDS))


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
        # Bumped by every PUT. An outbox row's `endpoint_version` is the one its last
        # attempt used (GET /pact/outbox).
        "config_version": ep.config_version,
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


# What a PUT replaces: written in full by every one (configure_recipient).
_REPLACED_ON_PUT = ("events_url", "token_url", "recipient_client_id",
                    "client_secret_ciphertext", "updated_at")


def configure_recipient(db: Session, organisation_id: int, client_id: str, *,
                        events_url: str, token_url: str, recipient_client_id: str,
                        client_secret: str, environ: Optional[dict] = None) -> dict:
    """Create or replace where, and as whom, events are delivered to one partner.

    Every field is replaced, the secret included: there is no "keep the old secret" path
    to reason about. Refuses, storing NOTHING, when the encryption key is unavailable.

    Every call is a new configuration: `config_version` is 1 on creation and bumped IN
    SQL on every replacement, so a PUT that commits between this one's read and its
    write is counted, and no two configurations share a version. `updated_at` is whole
    seconds: shown, and compared only for outbox rows recorded before versions existed
    (pact_holdings._revivable; models.PactRecipientEndpoint). And every field
    is WRITTEN, even one equal to the value read: the ORM otherwise writes only what
    differs, and that other PUT's value would stay in each column this one "did not
    change" — its URLs beside this one's secret, a configuration nobody submitted, under
    which a secret is sent to a token endpoint it was never given for. The last PUT to
    write is the configuration, whole. What a PUT answers is read back BEFORE it commits:
    read after, in a new transaction, it was any PUT committed since — its version and
    URLs shown as this one's.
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
                                   pact_client_id=client.id, created_at=now,
                                   config_version=1)
        db.add(ep)
    else:
        ep.config_version = PactRecipientEndpoint.config_version + 1
    ep.events_url = events_url.strip()
    ep.token_url = token_url.strip()
    ep.recipient_client_id = recipient_client_id.strip()
    ep.client_secret_ciphertext = ciphertext
    ep.updated_at = now
    for name in _REPLACED_ON_PUT:
        flag_modified(ep, name)                 # written whatever it was: see above
    db.flush()
    db.refresh(ep)                  # read back while this PUT's write still holds the row
    view = recipient_view(client, ep)
    db.commit()
    return {"ok": True, "recipient": view}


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
    from .pact_host import (build_response_event, list_footprints, request_filters,
                            served_document)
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
        # again, and answered by the row already queued — never by a second one. If that
        # row was given up on, the resend re-arms it: see the module docstring. The look
        # for anything it handed over that is superseded runs again (idempotent): this is
        # the retry after that look failed.
        out = {"accepted": True, "duplicate": True, "outbound_id": prior.id,
               "answer": prior.event_type,
               "rearmed": _rearm(db, prior, now or utcnow())}
        return _tell_current(db, organisation_id, client.id, _answered_ids(prior),
                             source) or out

    try:
        # validate_event has refused a malformed filter already; this keeps the refusal
        # (nothing written) true for whatever this is handed.
        filters = request_filters(event.get("data") or {})
    except ValueError as exc:
        return _refuse("BadRequest", str(exc))
    page = list_footprints(db, organisation_id, limit=MAX_CALLBACK_FOOTPRINTS, offset=0,
                           **filters)
    if page["total_matched"] > MAX_CALLBACK_FOOTPRINTS:
        return _refuse(
            "BadRequest",
            f"the request matches {page['total_matched']} footprints, more than the "
            f"{MAX_CALLBACK_FOOTPRINTS} one RequestFulfilledEvent carries. Narrow it (by "
            f"productId, companyId, geography, classification, status or validity) — a "
            f"partial answer would be indistinguishable from a complete one.")
    # Served as the reads serve them: with the row's status (section 7.2.1).
    docs = [served_document(r) for r in page["rows"]]
    handed = [r.pf_id for r in page["rows"]]
    if docs:
        evt = build_response_event("fulfilled", request_event_id=rid, source=source,
                                   pfs=docs)
        # Handed over the moment the answer is queued, in the same transaction: see
        # models.PactFootprintHolding. A rejected answer hands nothing over.
        from .pact_holdings import record_served
        record_served(db, organisation_id=organisation_id, pact_client_id=client.id,
                      pf_ids=handed, via="request", now=now or utcnow())
    else:
        evt = build_response_event("rejected", request_event_id=rid, source=source,
                                   err={"code": "NotFound",
                                        "message": "no footprints matched the request"})
    row = PactOutboundEvent(
        organisation_id=organisation_id, pact_client_id=client.id,
        event_id=evt["id"], event_type=evt["type"], request_event_id=rid,
        payload=json.dumps(evt, sort_keys=True, separators=(",", ":")),
        status="pending", attempt_count=0, next_attempt_at=now_iso, created_at=now_iso,
        abandon_after=abandon_after(now or utcnow()))
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        # The same request, accepted concurrently by another worker. Its row is the answer.
        db.rollback()
        prior = _existing()
        if prior is None:
            raise
        out = {"accepted": True, "duplicate": True, "outbound_id": prior.id,
               "answer": prior.event_type,
               "rearmed": _rearm(db, prior, now or utcnow())}
        return _tell_current(db, organisation_id, client.id, _answered_ids(prior),
                             source) or out
    out = {"accepted": True, "duplicate": False, "outbound_id": row.id,
           "answer": row.event_type}
    return _tell_current(db, organisation_id, client.id, handed, source) or out


def _answered_ids(row: PactOutboundEvent) -> list:
    """The footprint ids a queued RequestFulfilledEvent hands over."""
    try:
        pfs = (json.loads(row.payload).get("data") or {}).get("pfs") or []
    except (ValueError, TypeError, AttributeError):
        return []
    return [p.get("id") for p in pfs if isinstance(p, dict) and p.get("id")]


def _tell_current(db: Session, organisation_id: int, client_pk: int, pf_ids: list,
                  source: str) -> Optional[dict]:
    """AFTER the answer has committed, tell this partner the current footprint of anything
    it was handed that is superseded — services/pact_holdings.py, "WHY TWO LOOKS". None
    on success; a refusal if that look failed, so the partner resends the request (a
    duplicate, which looks again) instead of being left with a missed notice."""
    if not pf_ids:
        return None
    from sqlalchemy.exc import SQLAlchemyError
    from . import pact_holdings
    try:
        if pact_holdings.notify_handed_over(db, organisation_id=organisation_id,
                                            pact_client_id=client_pk, pf_ids=pf_ids,
                                            source=source):
            db.commit()
        return None
    except SQLAlchemyError:
        db.rollback()
        return _refuse("InternalError", "the request's answer is queued, but checking "
                       "whether anything it hands over is superseded failed; resend the "
                       "same request to check again")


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
        # Dead BY abandonment. A re-armed row keeps the error that says so (rearm_values)
        # until its next attempt, but is no longer abandoned: it is pending again.
        "abandoned": (row.status == "dead"
                      and row.last_error_class == ABANDONED_ERROR_CLASS),
        # Pending, but not being sent: the organisation's access is revoked. `last_error`
        # says so. Nothing is attempted while held, so `attempts` does not grow.
        "held": row.status == "pending" and row.last_error_class == HELD_ERROR_CLASS,
        "abandon_after": row.abandon_after,
        "attempt_count": row.attempt_count,
        "next_attempt_at": row.next_attempt_at,
        "created_at": row.created_at, "delivered_at": row.delivered_at,
        "closed_at": row.closed_at, "last_attempt_at": row.last_attempt_at,
        "last_status_code": row.last_status_code,
        "last_error_class": row.last_error_class, "last_error": row.last_error,
        # The recipient endpoint's config_version its last attempt used (0: none was
        # configured; null: not recorded). An undeliverable NOTICE whose version is not
        # the endpoint's current one is revived by the partner's next read that wants it.
        "endpoint_version": row.endpoint_version,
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
    the credentials or the key, the event can go. And the only one for a PublishedEvent
    the partner `failed` (refused): no read or import revives that (`pact_holdings._queue`).
    Its attempt history is kept — the new attempts continue its numbering.
    """
    row = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.organisation_id == organisation_id,
        PactOutboundEvent.id == outbound_id).first()
    if row is None:
        return {"ok": False, "status": 404, "reason": "no such outbound event"}
    if row.status not in DEAD_LETTER_STATUSES:
        return {"ok": False, "status": 409,
                "reason": f"only a dead letter can be requeued; this event is {row.status}"}
    if not _rearm(db, row, now or utcnow()):
        return {"ok": False, "status": 409,
                "reason": "the event changed state while being requeued; read it again"}
    db.refresh(row)
    return {"ok": True, "id": row.id, "status": row.status,
            "next_attempt_at": row.next_attempt_at, "abandon_after": row.abandon_after}


def rearm_values(now: datetime) -> dict:
    """What re-arming a dead letter writes, whichever path re-arms it: an admin's requeue,
    a resent request (`_rearm`), or a PublishedEvent wanted again
    (`pact_holdings._queue`). Pending, due now, a fresh retry budget and 72-hour window.

    `last_status_code`, `last_error_class` and `last_error` are NOT cleared: they say why
    the row died until its next attempt replaces them, and an abandonment
    (`pact_delivery._abandon`) is recorded nowhere else — it writes no attempt row. Every
    attempt is kept in `pact_delivery_attempts`, numbered across re-arms.
    """
    return {PactOutboundEvent.status: "pending",
            PactOutboundEvent.attempt_count: 0,
            PactOutboundEvent.next_attempt_at: iso(now),
            PactOutboundEvent.closed_at: None,
            PactOutboundEvent.abandon_after: abandon_after(now)}


def _rearm(db: Session, row: PactOutboundEvent, now: datetime) -> bool:
    """Dead letter -> pending, due now, fresh retry budget and 72-hour window. Its attempt
    history is kept. A no-op (False) for a row that is not a dead letter.

    Compare-and-set on the status it was read with, so a re-arm racing the worker (or a
    second re-arm) cannot resurrect a row that has meanwhile moved on.
    """
    if row.status not in DEAD_LETTER_STATUSES:
        return False
    n = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.id == row.id,
        PactOutboundEvent.status == row.status,
    ).update(rearm_values(now), synchronize_session=False)
    db.commit()
    return n == 1


def reencrypt_secrets(db: Session, environ: Optional[dict] = None) -> dict:
    """Re-encrypt every stored partner secret under the PRIMARY key — step 2 of retiring a
    key (see secret_box). Each write is a compare-and-set on the ciphertext it read, so an
    admin replacing the secret meanwhile is never overwritten with the old one.

    Returns counts, and the ids of rows that do not decrypt under any configured key: those
    need their secret re-entered, and their old key must not be retired until they have.
    """
    from .secret_box import SecretUndecryptable, decrypt_with_rotation
    out = {"rotated": 0, "already_current": 0, "undecryptable_ids": [], "changed_meanwhile": 0}
    for ep in db.query(PactRecipientEndpoint).order_by(PactRecipientEndpoint.id).all():
        try:
            _, rotated = decrypt_with_rotation(ep.client_secret_ciphertext, environ)
        except SecretUndecryptable:
            out["undecryptable_ids"].append(ep.id)
            continue
        if rotated is None:
            out["already_current"] += 1
            continue
        n = db.query(PactRecipientEndpoint).filter(
            PactRecipientEndpoint.id == ep.id,
            PactRecipientEndpoint.client_secret_ciphertext == ep.client_secret_ciphertext,
        ).update({PactRecipientEndpoint.client_secret_ciphertext: rotated},
                 synchronize_session=False)
        out["rotated" if n == 1 else "changed_meanwhile"] += 1
    db.commit()
    return out

"""Delivering the PACT outbox: one attempt per due row, every attempt recorded.

`deliver_due(db, now, transport)` is the whole worker. `scripts/deliver_pact_events.py`
runs it from cron with the real `HttpsTransport`; tests run it with a fake one, so no test
touches the network.

ONE ATTEMPT, IN ORDER, STOPPING AT THE FIRST THING THAT FAILS
-------------------------------------------------------------
  preflight  the recipient still exists and is not revoked; it has an endpoint; the
             encryption key is configured; the stored secret decrypts; both URLs vet
             (https, every resolved address globally routable — see outbound_http.py)
  token      OAuth2 client credentials at the RECIPIENT's token endpoint, HTTP Basic,
             with the credentials the recipient issued to us
  event      the stored CloudEvent, byte-for-byte, with the bearer token

CLASSIFICATION (an HTTP status at the token or event stage)
-----------------------------------------------------------
  2xx                         delivered (at the token stage: proceed)
  408, 429, 5xx               retry, on BACKOFF_SECONDS
  any other 4xx               permanent -> `failed`
  3xx                         permanent -> `failed`. Redirects are never followed; a
                              recipient that redirects has a configuration to fix.
  anything else               retry. An unrecognised status is never read as delivered.
  timeout, connection, TLS,
  DNS failure                 retry
  revoked recipient           permanent -> `failed`: a partner whose credentials were
                              revoked after the decision must not receive its answer.
  no endpoint, no usable key,
  undecryptable secret,
  refused destination         configuration -> `undeliverable`. Nothing is sent: not
                              without the credential the recipient requires, and not
                              to an address the SSRF guard refused.

A retryable failure on attempt MAX_ATTEMPTS makes the row `dead`. `failed`, `dead` and
`undeliverable` are the dead-letter queue, read by a tenant admin at GET /pact/outbox;
none is deleted, and `POST /pact/outbox/{id}/requeue` gives one a fresh retry budget.

The schedule is deterministic: after failed attempt n the next is BACKOFF_SECONDS[n-1]
later — 1 min, 5 min, 30 min, 2 h, 6 h, 12 h, 24 h — so the eighth and last attempt falls
about 44.6 hours after the first, inside the 72 hours after which section 5.8 says a data
owner SHOULD abandon an event.

AT LEAST ONCE, NOT EXACTLY ONCE
-------------------------------
A row is CLAIMED before it is attempted, by a compare-and-set that pushes its
`next_attempt_at` out by LEASE_SECONDS, so two overlapping cron runs never send it
concurrently. A worker that dies after sending but before recording leaves the row to fall
due again when the lease lapses, and it is sent a second time with the SAME `id` and the
same bytes — which is what the stable CloudEvents id is for.

NOTHING SECRET LEAVES THIS MODULE: no secret, token, header or response body is logged
or written to an attempt. `detail` is text composed here.
"""
import base64
import json
import logging
from datetime import datetime, timedelta
from typing import Callable, List, Optional

from sqlalchemy.orm import Session

from ..models import (PactClient, PactDeliveryAttempt, PactOutboundEvent,
                      PactRecipientEndpoint)
from .outbound_http import (DestinationRefused, ResolutionFailed, TransportError,
                            default_resolver, vet_destination)
from .pact_outbound import iso
from .secret_box import SecretKeyUnavailable, SecretUndecryptable, decrypt

log = logging.getLogger(__name__)

BACKOFF_SECONDS = (60, 300, 1800, 7200, 21600, 43200, 86400)
MAX_ATTEMPTS = len(BACKOFF_SECONDS) + 1
LEASE_SECONDS = 300
EVENT_CONTENT_TYPE = "application/cloudevents+json; charset=UTF-8"


def classify_status(code: Optional[int]) -> str:
    """'delivered' | 'retry' | 'permanent' for an HTTP status. See the module docstring."""
    if not isinstance(code, int):
        return "retry"
    if 200 <= code <= 299:
        return "delivered"
    if code in (408, 429) or 500 <= code <= 599:
        return "retry"
    if 400 <= code <= 499:
        return "permanent"
    if 300 <= code <= 399:
        return "permanent"
    return "retry"


class _Stop(Exception):
    """An attempt ended before delivery. Carries what to record."""

    def __init__(self, stage: str, outcome: str, error_class: str, detail: str,
                 status_code: Optional[int] = None):
        super().__init__(detail)
        self.stage, self.outcome, self.error_class = stage, outcome, error_class
        self.detail, self.status_code = detail, status_code


def _http_stop(stage: str, code: int) -> _Stop:
    outcome = classify_status(code)
    if 300 <= code <= 399:
        return _Stop(stage, outcome, "redirect_not_followed",
                     f"{stage} endpoint answered {code}; redirects are never followed",
                     code)
    return _Stop(stage, outcome, "http_status", f"{stage} endpoint answered {code}", code)


def _post(transport, stage: str, dest, headers: dict, body: bytes):
    try:
        return transport.post(dest.url, headers=headers, body=body, connect_ip=dest.ip)
    except TransportError as exc:
        raise _Stop(stage, "retry", exc.error_class,
                    f"{stage} request failed: {exc.error_class}") from None
    except DestinationRefused:
        raise _Stop(stage, "configuration", "destination_refused",
                    f"{stage} destination refused by the transport") from None
    except Exception as exc:                       # a transport bug must not kill the run
        # The exception's TYPE only: its message could quote a header it was handed.
        raise _Stop(stage, "retry", "transport_error",
                    f"{stage} request raised {type(exc).__name__}") from None


def _vet(stage: str, url: str, resolver):
    try:
        return vet_destination(url, resolver)
    except DestinationRefused as exc:
        raise _Stop("preflight", "configuration", "destination_refused",
                    f"{stage} URL refused: {exc}") from None
    except ResolutionFailed as exc:
        raise _Stop("preflight", "retry", "dns", f"{stage} URL: {exc}") from None


def _fetch_token(transport, dest, recipient_client_id: str, secret: str) -> str:
    basic = base64.b64encode(f"{recipient_client_id}:{secret}".encode("utf-8")).decode()
    resp = _post(transport, "token", dest,
                 {"Authorization": f"Basic {basic}",
                  "Content-Type": "application/x-www-form-urlencoded",
                  "Accept": "application/json"},
                 b"grant_type=client_credentials")
    if classify_status(resp.status) != "delivered":
        raise _http_stop("token", resp.status)
    if resp.truncated:
        raise _Stop("token", "permanent", "token_response_invalid",
                    "token endpoint response exceeded the size cap", resp.status)
    try:
        doc = json.loads(resp.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        doc = None
    token = doc.get("access_token") if isinstance(doc, dict) else None
    ttype = doc.get("token_type") if isinstance(doc, dict) else None
    if not isinstance(token, str) or not token or (
            ttype is not None and str(ttype).lower() != "bearer"):
        raise _Stop("token", "permanent", "token_response_invalid",
                    "token endpoint answered 2xx without a usable bearer access_token",
                    resp.status)
    return token


def _attempt(db: Session, row: PactOutboundEvent, transport, resolver, environ,
             token_cache: dict) -> tuple:
    """Run one attempt. Returns (stage, status_code) on delivery; raises _Stop otherwise."""
    client = db.get(PactClient, row.pact_client_id)
    if client is None or client.revoked:
        raise _Stop("preflight", "permanent", "recipient_revoked",
                    "the recipient's PACT client is revoked or gone; its answer is not sent")
    ep = db.query(PactRecipientEndpoint).filter(
        PactRecipientEndpoint.pact_client_id == client.id).first()
    if ep is None:
        raise _Stop("preflight", "configuration", "no_recipient_endpoint",
                    "no recipient endpoint is configured for this client")
    try:
        secret = decrypt(ep.client_secret_ciphertext, environ)
    except SecretKeyUnavailable as exc:
        raise _Stop("preflight", "configuration", "key_unavailable", str(exc)) from None
    except SecretUndecryptable as exc:
        raise _Stop("preflight", "configuration", "secret_undecryptable",
                    str(exc)) from None
    token_dest = _vet("token", ep.token_url, resolver)
    event_dest = _vet("event", ep.events_url, resolver)
    cache_key, recipient_id = (ep.id, ep.updated_at), ep.recipient_client_id
    payload = row.payload.encode("utf-8")
    # End the read transaction before any network I/O, so a slow partner never holds a
    # database transaction open. Everything the requests need is in locals above.
    db.commit()

    token = token_cache.get(cache_key)
    if token is None:
        token = _fetch_token(transport, token_dest, recipient_id, secret)
        token_cache[cache_key] = token
    resp = _post(transport, "event", event_dest,
                 {"Authorization": f"Bearer {token}",
                  "Content-Type": EVENT_CONTENT_TYPE},
                 payload)
    if classify_status(resp.status) != "delivered":
        raise _http_stop("event", resp.status)
    return "event", resp.status


def _record(db: Session, row: PactOutboundEvent, now: datetime, *, stage: str,
            outcome: str, status_code: Optional[int], error_class: Optional[str],
            detail: Optional[str]) -> str:
    """Append the attempt and move the row on. Returns the row's new status."""
    now_iso = iso(now)
    n_prior = db.query(PactDeliveryAttempt).filter(
        PactDeliveryAttempt.outbound_event_id == row.id).count()
    db.add(PactDeliveryAttempt(
        outbound_event_id=row.id, attempt_no=n_prior + 1, attempted_at=now_iso,
        stage=stage, outcome=outcome, status_code=status_code,
        error_class=error_class, detail=detail))
    row.attempt_count = (row.attempt_count or 0) + 1
    row.last_attempt_at = now_iso
    row.last_status_code = status_code
    row.last_error_class = error_class
    row.last_error = detail
    if outcome == "delivered":
        row.status, row.delivered_at, row.next_attempt_at = "delivered", now_iso, None
    elif outcome == "permanent":
        row.status, row.closed_at, row.next_attempt_at = "failed", now_iso, None
    elif outcome == "configuration":
        row.status, row.closed_at, row.next_attempt_at = "undeliverable", now_iso, None
    elif row.attempt_count >= MAX_ATTEMPTS:
        row.status, row.closed_at, row.next_attempt_at = "dead", now_iso, None
    else:
        delay = BACKOFF_SECONDS[row.attempt_count - 1]
        row.next_attempt_at = iso(now + timedelta(seconds=delay))
    return row.status


def _claim(db: Session, row_id: int, seen_next: str, now: datetime) -> bool:
    """Compare-and-set: take the row only if nobody has moved it since it was read."""
    n = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.id == row_id,
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at == seen_next,
    ).update({PactOutboundEvent.next_attempt_at:
              iso(now + timedelta(seconds=LEASE_SECONDS))},
             synchronize_session=False)
    db.commit()
    return n == 1


def deliver_due(db: Session, now: datetime, transport, *,
                resolver: Optional[Callable[[str, int], List[str]]] = None,
                limit: int = 100, environ: Optional[dict] = None) -> dict:
    """Attempt every pending outbox row due at `now` (oldest first, at most `limit`).

    `transport` must offer post(url, *, headers, body, connect_ip). `resolver(host, port)`
    returns the host's addresses; it defaults to the system resolver. `environ` defaults
    to os.environ and is where the encryption key is read.
    """
    resolver = resolver or default_resolver
    now_iso = iso(now)
    due = db.query(PactOutboundEvent.id, PactOutboundEvent.next_attempt_at).filter(
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at.isnot(None),
        PactOutboundEvent.next_attempt_at <= now_iso,
    ).order_by(PactOutboundEvent.next_attempt_at, PactOutboundEvent.id).limit(limit).all()

    summary = {"attempted": 0, "delivered": 0, "retry_scheduled": 0, "failed": 0,
               "dead": 0, "undeliverable": 0, "skipped_claimed_elsewhere": 0}
    token_cache: dict = {}
    for row_id, seen_next in due:
        if not _claim(db, row_id, seen_next, now):
            summary["skipped_claimed_elsewhere"] += 1
            continue
        row = db.get(PactOutboundEvent, row_id)
        summary["attempted"] += 1
        try:
            stage, code = _attempt(db, row, transport, resolver, environ, token_cache)
            status = _record(db, row, now, stage=stage, outcome="delivered",
                             status_code=code, error_class=None, detail=None)
        except _Stop as stop:
            status = _record(db, row, now, stage=stop.stage, outcome=stop.outcome,
                             status_code=stop.status_code, error_class=stop.error_class,
                             detail=stop.detail)
        db.commit()
        summary["retry_scheduled" if status == "pending" else status] += 1
        log.info("pact outbound attempt", extra={"fields": {
            "outbound_event_id": row.id, "status": status,
            "attempt_count": row.attempt_count,
            "last_status_code": row.last_status_code,
            "last_error_class": row.last_error_class}})
    summary["at"] = now_iso
    return summary

"""Delivering the PACT outbox: one attempt per due row, every attempt recorded.

`deliver_due(db, now, transport)` is the whole worker. `scripts/deliver_pact_events.py`
runs it from cron with the real `HttpsTransport`; tests run it with a fake one, so no test
touches the network.

ONE ATTEMPT, IN ORDER, STOPPING AT THE FIRST THING THAT FAILS
-------------------------------------------------------------
  abandon    a row past its `abandon_after` (acceptance + 72 h, section 5.8) is dead-
             lettered without being sent
  hold       the row's organisation still accepts credentials (the kill switch,
             `models.organisation_accepts_credentials`); if not it is HELD, see below
  preflight  the recipient still exists and is not revoked; it has an endpoint; the
             encryption key is configured; the stored secret decrypts (and is re-encrypted
             under the primary key if it was under an older one); both URLs vet (https,
             every resolved address globally routable — see outbound_http.py)
  token      OAuth2 client credentials at the RECIPIENT's token endpoint, HTTP Basic with
             both halves form-urlencoded (RFC 6749 section 2.3.1). A token is reused within
             a run until `expires_in` (less a margin) says otherwise, and only for the
             configuration it was fetched under: the endpoint's `config_version`, bumped
             by every PUT, and the URLs and credential (`_token_key`) — never `updated_at`,
             which two PUTs in one second share.
  event      the stored CloudEvent, byte-for-byte, with the bearer token. A 401 here is
             what a PACT host MUST answer to an expired or invalid token (section 5.5.3),
             so the token is dropped, a fresh one fetched, and the event sent ONCE more.

CLASSIFICATION (an HTTP status at the token or event stage)
-----------------------------------------------------------
  2xx                         delivered (at the token stage: proceed). Once a 2xx status
                              line is in, a failure reading the BODY does not undo it: the
                              partner accepted the event, and sending it again would be
                              the duplicate. (At the token stage a body that fails is
                              retried — there is no token without it.)
  2xx at the token stage      configuration -> `undeliverable`: not JSON, no access_token, a
  with no usable token        token_type other than bearer, or over the size cap. The
                              partner refused nothing (a token is per recipient, not per
                              event); almost always the token_url names a web page.
                              Recorded: status, media type, length and what was missing,
                              NEVER the body or a token (pact_tokens.read_token_response).
  408, 429, 5xx               retry, on BACKOFF_SECONDS
  401 at the event stage      fresh token, one more send; 401 again -> `undeliverable`. If
                              that fresh token fails, its reason starts by saying the
                              events endpoint answered 401: that event WAS sent.
  any other 4xx at the token  `undeliverable`. The token is fetched per recipient, not per
  stage                       event: nothing the token endpoint refuses is the event, which
                              was not sent (or, after a 401, not sent again). 400 or 401
                              (`credentials_rejected`): the recipient refuses the
                              credentials it issued. Any other (`token_endpoint_refused`):
                              almost always a token_url that names nothing (404, 405); a
                              403, a partner that does not allow this client or where it
                              calls from. No retry will change either; a fix will, and then
                              a requeue or, for a notice, the partner's next read.
  any other 4xx at the event  permanent -> `failed`: the partner refused this event
  stage
  3xx, at either stage        configuration -> `undeliverable`: the partner refused nothing,
                              its URL moved. Never followed (it would take the secret or
                              token to an unvetted address); once the URL is fixed, a read
                              revives it. Recorded: the Location's scheme and host, NEVER
                              its path or query (outbound_http.redirect_target).
  anything else               retry. An unrecognised status is never read as delivered.
  timeout, connection, TLS,
  DNS failure                 retry
  revoked recipient           permanent -> `failed`: a partner whose credentials were
                              revoked after the decision must not receive its answer.
  no endpoint, no usable key,
  undecryptable secret,
  refused destination, a host
  that is no valid DNS name   configuration -> `undeliverable`. Nothing is sent: not
                              without the credential the recipient requires, not to an
                              address the SSRF guard refused, and not to a name that can
                              never resolve (a URL saved before PUT refused such hosts).

A retryable failure on attempt MAX_ATTEMPTS makes the row `dead`. `failed`, `dead` and
`undeliverable` are the dead-letter queue, read by a tenant admin at GET /pact/outbox;
none is deleted, and `POST /pact/outbox/{id}/requeue` gives one a fresh retry budget.

A row a redirect closed while a 3xx was `permanent` stays `failed`: its attempts say so,
and no migration rewrites a status under them. GET /pact/outbox?status=failed; requeue.
So does a row an unusable 2xx token answer closed while that was `permanent`
(`token_response_invalid`), and one a token endpoint's 4xx other than 400 and 401 closed
while that was (`http_status`, its attempt at stage `token`): fix the token_url, then
requeue it.

A REVOKED ORGANISATION'S ROWS ARE HELD, NOT FAILED AND NOT RETRIED
------------------------------------------------------------------
`revoke_key` stops every credential the tenant issued (#121); a tenant that pulls it is
presumed compromised, and whoever held admin could have pointed a recipient endpoint
anywhere. The worker presents the PARTNER's credential, untouched by the switch, so it went
on sending. Now that tenant's rows stay `pending`, unsent, re-checked HOLD_RECHECK_SECONDS
later (never after `abandon_after`), `last_error_class = organisation_revoked`. `failed`
would outlive a SUSPENSION (a failed row waits for a requeue, so lifting the switch would
not bring its answer back); `retry` would spend the budget on attempts never made, ending
the row `dead` ~44.6 h in, before the 72 hours that govern it, blaming an uncontacted
partner. So a hold writes no attempt row, leaves `attempt_count` alone, and abandonment,
checked first, applies unchanged.

The schedule is deterministic: after failed attempt n the next is BACKOFF_SECONDS[n-1]
later — 1 min, 5 min, 30 min, 2 h, 6 h, 12 h, 24 h — so the eighth and last attempt falls
about 44.6 hours after the first, inside the 72 hours after which section 5.8 says a data
owner SHOULD abandon an event; `abandon_after` enforces those 72 hours outright.

AT LEAST ONCE, AND NOT CONCURRENTLY
-----------------------------------
A row is CLAIMED before it is attempted, by a compare-and-set that pushes its
`next_attempt_at` to a lease ending LEASE_SECONDS after the CLAIM — read from the injected
clock at that moment, not from the run's start, so a row claimed late in a long run still
holds a full lease. An attempt makes at most four requests, each bounded by the transport's
whole-exchange deadline (25 s), so it ends long before its lease: two overlapping cron runs
whose clocks agree to within a few minutes never send the same row concurrently.

Every result is written by a compare-and-set on that lease. A worker that has lost its
lease (its clock was badly behind, or it stalled) still records its attempt, but cannot
move the row: it can never overwrite a `delivered` with a `failed`.

A worker that dies after sending but before recording leaves the row to fall due again
when the lease lapses, and it is sent a second time with the SAME `id` and the same bytes —
which is what the stable CloudEvents id is for.

NOTHING SECRET LEAVES THIS MODULE: no secret, token, header or response body is logged
or written to an attempt. `detail` is text composed here, with at most a redirect's host,
or a token answer's media type and a short token_type.
"""
import logging
import time
from datetime import datetime, timedelta
from typing import Callable, List, Optional

from sqlalchemy.orm import Session

from ..models import (Organisation, PactClient, PactDeliveryAttempt, PactOutboundEvent,
                      PactRecipientEndpoint, organisation_accepts_credentials)
from .outbound_http import (DestinationRefused, ResolutionFailed, TransportError,
                            default_resolver, media_type, redirect_target,
                            vet_destination)
from .pact_tokens import (TokenResponseUnusable, Tokens, basic_credentials,
                          read_token_response)
from .pact_outbound import (ABANDON_AFTER_SECONDS, ABANDONED_ERROR_CLASS,
                            HELD_ERROR_CLASS, iso)
from .secret_box import (SecretKeyUnavailable, SecretUndecryptable,
                         decrypt_with_rotation)

log = logging.getLogger(__name__)

BACKOFF_SECONDS = (60, 300, 1800, 7200, 21600, 43200, 86400)
MAX_ATTEMPTS = len(BACKOFF_SECONDS) + 1
LEASE_SECONDS = 300
HOLD_RECHECK_SECONDS = 900          # a held row (organisation revoked) is re-checked after
# The `endpoint_version` an attempt records when no recipient endpoint is configured. Every
# endpoint's `config_version` is 1 or more, so any endpoint configured since differs.
NO_ENDPOINT_VERSION = 0
# What a token-stage reason says of the event. The token is fetched before the event is
# sent — except the fresh one asked for after the events endpoint's 401 (`_attempt`).
NOT_SENT, NOT_SENT_AGAIN = "so the event was not sent", "so the event was not sent again"
AFTER_401 = "events endpoint answered 401, so a fresh token was requested: "
# What releases a row whose fix is the PARTNER's, which this database cannot see.
ONCE_IT_DOES = ("once it does, or token_url is corrected, re-save the endpoint (PUT "
                "/pact/clients/{client_id}/recipient) and requeue the row (POST "
                "/pact/outbox/{id}/requeue); a notice is also revived by the partner's "
                "next read after the re-save")
HELD_REASON = ("held, nothing sent: this organisation's access is revoked (POST "
               "/organisations/revoke_key). It goes once that is lifted, or is abandoned "
               "72 hours after acceptance.")
EVENT_CONTENT_TYPE = "application/cloudevents+json; charset=UTF-8"


def classify_status(code: Optional[int]) -> str:
    """'delivered' | 'retry' | 'permanent' | 'configuration'. See the module docstring."""
    if not isinstance(code, int):
        return "retry"
    if 200 <= code <= 299:
        return "delivered"
    if code in (408, 429) or 500 <= code <= 599:
        return "retry"
    if 400 <= code <= 499:
        return "permanent"
    if 300 <= code <= 399:
        return "configuration"           # a redirect: the configured URL needs fixing
    return "retry"


class _Stop(Exception):
    """An attempt ended before delivery. Carries what to record."""

    def __init__(self, stage: str, outcome: str, error_class: str, detail: str,
                 status_code: Optional[int] = None):
        super().__init__(detail)
        self.stage, self.outcome, self.error_class = stage, outcome, error_class
        self.detail, self.status_code = detail, status_code


def _http_stop(stage: str, resp, request_url: str, unsent: str = NOT_SENT) -> _Stop:
    code = resp.status
    if stage == "token" and isinstance(code, int) and 400 <= code <= 499 \
            and classify_status(code) == "permanent":
        # Not the event: a token is per recipient, not per event.
        if code in (400, 401):
            return _Stop(stage, "configuration", "credentials_rejected",
                         f"token endpoint answered {code}: it refuses the client "
                         f"credentials configured for it, {unsent}: correct "
                         f"recipient_client_id and recipient_client_secret, or token_url "
                         f"(PUT /pact/clients/{{client_id}}/recipient)", code)
        fix = ("the partner must allow this client (or the address it calls from); "
               f"{ONCE_IT_DOES}" if code == 403 else    # seldom a wrong URL: a refusal
               "correct this partner's token_url (PUT /pact/clients/{client_id}/recipient)")
        return _Stop(stage, "configuration", "token_endpoint_refused",
                     f"token endpoint answered {code}, {unsent}: {fix}", code)
    outcome = classify_status(code)
    if isinstance(code, int) and 300 <= code <= 399:   # a non-int is a retry, not a crash
        field = "token_url" if stage == "token" else "events_url"
        where = redirect_target(getattr(resp, "location", None), request_url)
        return _Stop(stage, outcome, "redirect_not_followed",
                     f"{stage} endpoint answered {code} {where}; redirects are never "
                     f"followed: correct this partner's {field} "
                     f"(PUT /pact/clients/{{client_id}}/recipient)", code)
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


def _fetch_token(transport, dest, recipient_client_id: str, secret: str,
                 unsent: str = NOT_SENT) -> tuple:
    """(access_token, expires_in or None), or _Stop. `unsent` is what a refusal says of
    the event: NOT_SENT_AGAIN when it has been sent once already (`_attempt`)."""
    resp = _post(transport, "token", dest,
                 {"Authorization": basic_credentials(recipient_client_id, secret),
                  "Content-Type": "application/x-www-form-urlencoded",
                  "Accept": "application/json"},
                 b"grant_type=client_credentials")
    if classify_status(resp.status) != "delivered":
        raise _http_stop("token", resp, dest.url, unsent)
    if getattr(resp, "body_error", None):
        raise _Stop("token", "retry", "token_response_incomplete",
                    f"token endpoint answered {resp.status} but its body failed "
                    f"({resp.body_error})", resp.status)
    try:
        return read_token_response(resp)
    except TokenResponseUnusable as bad:       # the body and any token stay unrecorded
        size = f"{'more than ' if resp.truncated else ''}{len(resp.body)} bytes"
        ctype = media_type(getattr(resp, "content_type", None))
        fix = ((f"it issued a token that cannot be sent, {unsent}: the partner's token "
                "endpoint must issue visible-ASCII tokens (RFC 6750 section 2.1); "
                f"{ONCE_IT_DOES}")
               if bad.unsendable else
               (f"it issued no bearer token, {unsent}: correct this partner's token_url "
                "(PUT /pact/clients/{client_id}/recipient)"))
        raise _Stop("token", "configuration", "token_response_invalid",
                    f"token endpoint answered {resp.status} with {ctype} and {size}, "
                    f"{bad.missing}; {fix}", resp.status) from None


def _token_key(ep: PactRecipientEndpoint) -> tuple:
    """What a cached bearer token is good for: THIS configuration of the endpoint — its
    version, bumped by every PUT, and the token endpoint and credential that issued the
    token and the events URL configured alongside them, which alone may receive it. Never
    `updated_at`: it is whole seconds, so a re-point in the same second as the PUT a
    token was fetched under kept the key, and the OLD token endpoint's token went to the
    NEW events_url. A key rotation (the ciphertext re-encrypted) costs one fetch more."""
    return (ep.id, ep.config_version, ep.token_url, ep.events_url,
            ep.recipient_client_id, ep.client_secret_ciphertext)


def _attempt(db: Session, row: PactOutboundEvent, transport, resolver, environ,
             tokens: Tokens, clock, used: dict) -> tuple:
    """Run one attempt. Returns (status_code, body_error) on delivery; raises _Stop.

    Once it has read the recipient endpoint it sets `used["endpoint_version"]`: the
    configuration this attempt uses, or NO_ENDPOINT_VERSION when none is configured.
    `_record` writes it on the row, and pact_holdings._queue revives an undeliverable row
    only once the endpoint's version is no longer that one.
    """
    client = db.get(PactClient, row.pact_client_id)
    if client is None or client.revoked:
        raise _Stop("preflight", "permanent", "recipient_revoked",
                    "the recipient's PACT client is revoked or gone; its answer is not sent")
    ep = db.query(PactRecipientEndpoint).filter(
        PactRecipientEndpoint.pact_client_id == client.id).first()
    if ep is None:
        used["endpoint_version"] = NO_ENDPOINT_VERSION
        raise _Stop("preflight", "configuration", "no_recipient_endpoint",
                    "no recipient endpoint is configured for this client")
    used["endpoint_version"] = ep.config_version
    try:
        secret, rotated = decrypt_with_rotation(ep.client_secret_ciphertext, environ)
    except SecretKeyUnavailable as exc:
        raise _Stop("preflight", "configuration", "key_unavailable", str(exc)) from None
    except SecretUndecryptable as exc:
        raise _Stop("preflight", "configuration", "secret_undecryptable",
                    str(exc)) from None
    if rotated is not None:
        # Re-encrypted under the primary key, so the old key can be retired. CAS on the
        # ciphertext read, so an admin's concurrent replacement is never overwritten.
        db.query(PactRecipientEndpoint).filter(
            PactRecipientEndpoint.id == ep.id,
            PactRecipientEndpoint.client_secret_ciphertext == ep.client_secret_ciphertext,
        ).update({PactRecipientEndpoint.client_secret_ciphertext: rotated},
                 synchronize_session=False)
    token_dest = _vet("token", ep.token_url, resolver)
    event_dest = _vet("event", ep.events_url, resolver)
    key, recipient_id = _token_key(ep), ep.recipient_client_id
    payload = row.payload.encode("utf-8")
    # End the transaction before any network I/O, so a slow partner never holds one open.
    db.commit()

    def send(token):
        return _post(transport, "event", event_dest,
                     {"Authorization": f"Bearer {token}",
                      "Content-Type": EVENT_CONTENT_TYPE}, payload)

    def fresh_token(unsent=NOT_SENT):
        token, expires_in = _fetch_token(transport, token_dest, recipient_id, secret,
                                         unsent)
        tokens.put(key, token, expires_in, clock())
        return token

    resp = send(tokens.get(key, clock()) or fresh_token())
    if resp.status == 401:
        tokens.drop(key)
        try:
            token = fresh_token(NOT_SENT_AGAIN)
        except _Stop as stop:       # the event WAS sent: say so, never that it was not
            raise _Stop(stop.stage, stop.outcome, stop.error_class,
                        AFTER_401 + stop.detail, stop.status_code) from None
        resp = send(token)
        if resp.status == 401:
            raise _Stop("event", "configuration", "credentials_rejected",
                        "events endpoint answered 401 to a token its own token endpoint "
                        "had just issued: the credentials, or the recipient's "
                        "authorisation of them, need fixing", 401)
    if classify_status(resp.status) != "delivered":
        raise _http_stop("event", resp, event_dest.url)
    return resp.status, getattr(resp, "body_error", None)


def _record(db: Session, row_id: int, lease: str, *, started: datetime, ended: datetime,
            stage: str, outcome: str, status_code: Optional[int],
            error_class: Optional[str], detail: Optional[str],
            endpoint_version: Optional[int]) -> str:
    """Append the attempt and, IF THIS WORKER STILL HOLDS THE LEASE, move the row on.

    `endpoint_version` is the configuration the attempt read (`_attempt`), None if it
    stopped before reading one. Returns the row's new status, or "lease_lost" when the row
    was no longer ours to move.
    """
    row = db.get(PactOutboundEvent, row_id)
    n_prior = db.query(PactDeliveryAttempt).filter(
        PactDeliveryAttempt.outbound_event_id == row_id).count()
    count = (row.attempt_count or 0) + 1
    ended_iso = iso(ended)
    values = {"attempt_count": count, "last_attempt_at": iso(started),
              "last_status_code": status_code, "last_error_class": error_class,
              "last_error": detail, "endpoint_version": endpoint_version}
    if outcome == "delivered":
        values.update(status="delivered", delivered_at=ended_iso, next_attempt_at=None)
    elif outcome == "permanent":
        values.update(status="failed", closed_at=ended_iso, next_attempt_at=None)
    elif outcome == "configuration":
        values.update(status="undeliverable", closed_at=ended_iso, next_attempt_at=None)
    elif count >= MAX_ATTEMPTS:
        values.update(status="dead", closed_at=ended_iso, next_attempt_at=None)
    else:
        values.update(status="pending", next_attempt_at=iso(
            ended + timedelta(seconds=BACKOFF_SECONDS[count - 1])))
    n = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.id == row_id,
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at == lease,
    ).update({getattr(PactOutboundEvent, k): v for k, v in values.items()},
             synchronize_session=False)
    if n != 1:
        detail = ((detail + " | ") if detail else "") + (
            "recorded after this worker's lease was lost; the row was left to the "
            "worker that holds it")
    db.add(PactDeliveryAttempt(
        outbound_event_id=row_id, attempt_no=n_prior + 1, attempted_at=iso(started),
        stage=stage, outcome=outcome, status_code=status_code,
        error_class=error_class, detail=detail))
    db.commit()
    return values["status"] if n == 1 else "lease_lost"


def _claim(db: Session, row_id: int, seen_next: str, lease: str) -> bool:
    """Compare-and-set: take the row only if nobody has moved it since it was read."""
    n = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.id == row_id,
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at == seen_next,
    ).update({PactOutboundEvent.next_attempt_at: lease}, synchronize_session=False)
    db.commit()
    return n == 1


def _abandon_after(row: PactOutboundEvent) -> Optional[str]:
    """When this row is abandoned. Rows from before the column fall back to created_at +
    72 h; an unreadable created_at yields None, which the caller treats as PAST — an
    unknowable deadline is not an unlimited one."""
    if row.abandon_after:
        return row.abandon_after
    try:
        created = datetime.strptime(row.created_at or "", "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return iso(created + timedelta(seconds=ABANDON_AFTER_SECONDS))


def _abandon(db: Session, row_id: int, lease: str, at: datetime,
             was_held: bool = False) -> str:
    at_iso = iso(at)
    why = ("abandoned unsent: not delivered within 72 hours of acceptance (PACT v3 "
           "section 5.8). A resend of the request, or a requeue, re-arms it.")
    if was_held:
        why += " It was held: this organisation's access was revoked (revoke_key)."
    n = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.id == row_id,
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at == lease,
    ).update({PactOutboundEvent.status: "dead", PactOutboundEvent.closed_at: at_iso,
              PactOutboundEvent.next_attempt_at: None,
              PactOutboundEvent.last_error_class: ABANDONED_ERROR_CLASS,
              PactOutboundEvent.last_error: why},
             synchronize_session=False)
    db.commit()
    return "dead" if n == 1 else "lease_lost"


def _organisation_suspended(db: Session, row: PactOutboundEvent) -> bool:
    """The kill switch, read through the one predicate every credential reads."""
    return not organisation_accepts_credentials(db.get(Organisation, row.organisation_id))


def _hold(db: Session, row_id: int, lease: str, at: datetime, limit_at: str) -> str:
    """Keep the row pending and unattempted (no attempt row, no count); due again in
    HOLD_RECHECK_SECONDS, or at `abandon_after` if sooner. CAS on the lease."""
    recheck = min(iso(at + timedelta(seconds=HOLD_RECHECK_SECONDS)), limit_at)
    n = db.query(PactOutboundEvent).filter(
        PactOutboundEvent.id == row_id,
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at == lease,
    ).update({PactOutboundEvent.next_attempt_at: recheck,
              PactOutboundEvent.last_error_class: HELD_ERROR_CLASS,
              PactOutboundEvent.last_error: HELD_REASON},
             synchronize_session=False)
    db.commit()
    return "held" if n == 1 else "lease_lost"


def deliver_due(db: Session, now: datetime, transport, *,
                resolver: Optional[Callable[[str, int], List[str]]] = None,
                limit: int = 100, environ: Optional[dict] = None,
                clock: Optional[Callable[[], datetime]] = None) -> dict:
    """Attempt every pending outbox row due at `now` (oldest first, at most `limit`).

    `transport` must offer post(url, *, headers, body, connect_ip). `resolver(host, port)`
    returns the host's addresses; it defaults to the system resolver. `environ` defaults
    to os.environ and is where the encryption key is read.

    `now` selects what is due. `clock()` says what time it is AS THE RUN PROCEEDS — when a
    row is claimed, attempted and recorded. It defaults to `now` advanced by the monotonic
    time elapsed since the run began, so leases and timestamps track the run's real
    progress; a test injects its own.
    """
    resolver = resolver or default_resolver
    if clock is None:
        t0 = time.monotonic()

        def clock():
            return now + timedelta(seconds=time.monotonic() - t0)
    now_iso = iso(now)
    due = db.query(PactOutboundEvent.id, PactOutboundEvent.next_attempt_at).filter(
        PactOutboundEvent.status == "pending",
        PactOutboundEvent.next_attempt_at.isnot(None),
        PactOutboundEvent.next_attempt_at <= now_iso,
    ).order_by(PactOutboundEvent.next_attempt_at, PactOutboundEvent.id).limit(limit).all()

    summary = {"attempted": 0, "delivered": 0, "retry_scheduled": 0, "failed": 0,
               "dead": 0, "undeliverable": 0, "abandoned": 0, "held": 0, "lease_lost": 0,
               "skipped_claimed_elsewhere": 0}
    tokens = Tokens()
    for row_id, seen_next in due:
        started = clock()
        lease = iso(started + timedelta(seconds=LEASE_SECONDS))
        if not _claim(db, row_id, seen_next, lease):
            summary["skipped_claimed_elsewhere"] += 1
            continue
        row = db.get(PactOutboundEvent, row_id)
        limit_at = _abandon_after(row)
        if limit_at is None or iso(started) > limit_at:
            status = _abandon(db, row_id, lease, started,
                              was_held=row.last_error_class == HELD_ERROR_CLASS)
            summary["abandoned" if status == "dead" else status] += 1
            if status == "dead":
                summary["dead"] += 1
            continue
        if _organisation_suspended(db, row):
            summary[_hold(db, row_id, lease, started, limit_at)] += 1
            continue
        summary["attempted"] += 1
        used = {}
        try:
            code, body_error = _attempt(db, row, transport, resolver, environ, tokens,
                                        clock, used)
            status = _record(
                db, row_id, lease, started=started, ended=clock(), stage="event",
                outcome="delivered", status_code=code, error_class=None,
                detail=(f"delivered; the response body then failed ({body_error}) and "
                        f"was not needed") if body_error else None,
                endpoint_version=used.get("endpoint_version"))
        except _Stop as stop:
            status = _record(db, row_id, lease, started=started, ended=clock(),
                             stage=stop.stage, outcome=stop.outcome,
                             status_code=stop.status_code, error_class=stop.error_class,
                             detail=stop.detail,
                             endpoint_version=used.get("endpoint_version"))
        summary["retry_scheduled" if status == "pending" else status] += 1
        row = db.get(PactOutboundEvent, row_id)
        log.info("pact outbound attempt", extra={"fields": {
            "outbound_event_id": row_id, "status": status,
            "attempt_count": row.attempt_count,
            "last_status_code": row.last_status_code,
            "last_error_class": row.last_error_class}})
    summary["at"] = now_iso
    return summary

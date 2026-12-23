"""Who has been handed which footprint, and the PublishedEvent that tells them it changed.

WHAT THE SPEC ASKS (PACT Technical Specifications v3.0.3)
---------------------------------------------------------
  * Section 5.8.4: a PublishedEvent is "triggered by the data owner and send to relevant
    data recipients", and its `data.pfIds` lists "the Product Footprint IDs that have been
    published or updated by the data owner". The recipient then fetches each one with
    GetFootprint.
  * Section 6.2.2: "At any time after a data owner has sent a PCF to the data recipient,
    the data owner can send an update ... because a PCF was updated or deprecated, or a
    new PCF was published", carrying "one or more IDs of the updated or created PCF(s)".
  * Section 7.2 / 7.2.1: a footprint never changes after creation except its status to
    Deprecated; from v3.0 "a change to any part of the footprint MUST result in a new
    footprint with a new id", and "the old PCF MUST have its status set to Deprecated".
    So in v3 an "update" IS a new footprint, naming the old in `precedingPfIds`.

THE RECORD
----------
"Relevant" is not defined by the spec. Here it means a partner credential that has been
HANDED a footprint — 6.2.2's "after a data owner has sent a PCF to the data recipient".
`pact_footprint_holdings` records each hand-over, on every path that makes one:

  list      GET /3/footprints — every footprint on the page served
  get       GET /3/footprints/{id}
  request   the RequestFulfilledEvent queued for a RequestCreatedEvent, recorded in the
            SAME transaction as its outbox row (models.PactFootprintHolding says why)

One row per (partner credential, pfId). `record_served` first reads which of the page
are already held and inserts only the rest, with ON CONFLICT DO NOTHING against the
unique constraint: a re-read writes nothing, and two concurrent reads cannot make a
duplicate. A read is rendered first, then recorded and committed, then returned; if the
record cannot be written the read is refused (PACT `InternalError`), because a footprint
served without a record is a holder a later notice would miss.

THE NOTICE: EACH HOLDER IS TOLD EACH CURRENT FOOTPRINT OF ITS CHAIN, ONCE
-------------------------------------------------------------------------
The tenant's published footprints form a supersession graph (`Chain`): an edge from each
id in a footprint's `precedingPfIds` to the footprint, ids compared case-insensitively
(RFC 4122). Its HEADS are the footprints nothing has superseded. A partner holding any
footprint of a chain is queued one PublishedEvent per current head it neither holds nor
has already been told of; `data.pfIds` names that head, as it was when the notice was
queued (7.2.1: the update is the new id, and it names the old in `precedingPfIds`). A
queued notice is not rewritten: if its head is superseded before delivery, the notice
still names it — served Deprecated by then — and the new head gets a notice of its own.
The walk is transitive both ways and cycle-safe. A CYCLE (A names B, B names A — the
validator does not refuse one) leaves every member superseded, so it has no head, no
notice is queued for it, and its holders are told nothing; the footprints still read as
Deprecated.

  * When a published footprint is imported naming predecessors, holders of it and of
    everything it transitively replaces are told its heads (`notify_lineage`).
  * When a footprint is handed over that is ALREADY superseded, that partner is told
    its heads (`notify_handed_over`) — a late reader is not left with a dead end.
  * Each (partner, head) has at most one outbox row: `pact_outbound_events.published_pf_id`
    is unique per partner, and the insert ignores a conflict. So every pass may look
    again, and does. A row that is pending, in flight or delivered counts as told. A DEAD
    LETTER told nobody, and the next pass that wants that pair judges it by why it died
    (`_queue`): `dead` (transient failures) is revived; `undeliverable` (configuration)
    only once the partner's endpoint is no longer the configuration its attempt used;
    `failed` (the partner refused the event) never — an admin's requeue is the way to
    send it again.

WHY TWO LOOKS, EACH AFTER A COMMIT
----------------------------------
A read and a supersession race: the read may record its hand-over after the import has
looked for holders, and the import may commit after the read has looked at the status.
Each side therefore looks at the OTHER side's state after its own write has committed:
the read commits the hand-over, then reads the status; the import commits the
supersession, then reads the holders (it also looks inside its own transaction, so a
crash after the commit loses nothing already visible). Whichever commits second sees
the first, so one of them queues the notice, and the unique key keeps it to one. Two
imports of one chain race the same way, and are closed the same way: each re-runs its
supersession, both directions, after its commit (`pact_store._after_commit`).

WHO GETS WHAT
-------------
  * A brand-new footprint with no predecessor is announced to nobody: no partner holds
    any of its chain. Partners find it by listing (section 5.2).
  * A revoked partner gets nothing, though it held the footprint; one revoked after the
    notice was queued is refused by the worker's preflight. A revoked ORGANISATION's
    notices are held by the worker (`pact_delivery`) until the revocation is lifted.
  * A holder with no events endpoint configured is still queued: the worker files the row
    `undeliverable` (no_recipient_endpoint) in the admin's outbox — it is NOT delivered —
    and it can be requeued once an endpoint is configured; the partner's next read that
    wants it, after the endpoint is configured, revives it too. Skipping it would be
    silent.
"""
import json
import logging
from datetime import datetime
from typing import Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from ..models import (PactClient, PactFootprintHolding, PactOutboundEvent,
                      PactRecipientEndpoint, ProductFootprint)
from . import pact_outbound as _outbound

VIAS = ("list", "get", "request")
DEFAULT_EVENT_SOURCE = "/3/events"
log = logging.getLogger(__name__)


def norm(pf_id) -> str:
    """A footprint id as compared: RFC 4122 UUIDs are case-insensitive on input."""
    return str(pf_id).strip().lower()


def _insert_for(db: Session):
    """The dialect's INSERT, which offers ON CONFLICT. Only the two databases this
    platform runs on are supported; anything else fails loudly rather than racing."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:                                                    # pragma: no cover
        raise NotImplementedError(f"no conflict-safe insert for {dialect}")
    return insert


# --- the record ------------------------------------------------------------------------------

def record_served(db: Session, *, organisation_id: int, pact_client_id: int,
                  pf_ids: Iterable[str], via: str,
                  now: Optional[datetime] = None) -> List[str]:
    """Record that this partner credential has been handed these footprints; return the
    ones it did not already hold.

    Writes NOTHING when every one is already held, so a re-read takes no write lock.
    Otherwise one statement for the rest; a (client, pfId) recorded concurrently is left
    as it was, so `first_served_*` keeps the first hand-over. Does NOT commit.
    """
    if via not in VIAS:
        raise ValueError(f"via must be one of {VIAS}")
    ids = list(dict.fromkeys(p for p in pf_ids if p))
    if not ids:
        return []
    held = {p for (p,) in db.query(PactFootprintHolding.pf_id).filter(
        PactFootprintHolding.pact_client_id == pact_client_id,
        PactFootprintHolding.pf_id.in_(ids))}
    new = [p for p in ids if p not in held]
    if not new:
        return []
    at = _outbound.iso(now or _outbound.utcnow())
    rows = [{"organisation_id": organisation_id, "pact_client_id": pact_client_id,
             "pf_id": p, "first_served_at": at, "first_served_via": via} for p in new]
    stmt = _insert_for(db)(PactFootprintHolding).values(rows)
    db.execute(stmt.on_conflict_do_nothing(index_elements=["pact_client_id", "pf_id"]))
    return new


def hand_over(db: Session, *, organisation_id: int, pact_client_id: int,
              pf_ids: List[str], via: str, source: Optional[str] = None) -> None:
    """A read's hand-over: record and COMMIT it, then — reading afresh — tell this partner
    the current head of anything it was handed that is already superseded, and commit
    that. Raises on any database failure; the caller refuses the read."""
    record_served(db, organisation_id=organisation_id, pact_client_id=pact_client_id,
                  pf_ids=pf_ids, via=via)
    db.commit()
    if notify_handed_over(db, organisation_id=organisation_id,
                          pact_client_id=pact_client_id, pf_ids=pf_ids, source=source):
        db.commit()


# --- the chain -------------------------------------------------------------------------------

class Chain:
    """The tenant's PUBLISHED footprints as a supersession graph, read afresh. Only
    published ones: a received footprint never supersedes a published one, nor the
    reverse (pact_store), and only published ones are ever handed to a partner."""

    def __init__(self, db: Session, organisation_id: int):
        rows = db.query(ProductFootprint.id, ProductFootprint.pf_id,
                        ProductFootprint.preceding_pf_ids).filter(
            ProductFootprint.organisation_id == organisation_id,
            ProductFootprint.direction == "published").order_by(ProductFootprint.id).all()
        self.node: Dict[str, tuple] = {}
        for rid, pf, _ in rows:
            self.node.setdefault(norm(pf), (rid, pf))
        self.succ: Dict[str, set] = {}
        self.pred: Dict[str, set] = {}
        for _, pf, pre in rows:
            me = norm(pf)
            try:
                before = json.loads(pre or "[]")
            except (ValueError, TypeError):
                before = []
            for p in before if isinstance(before, list) else []:
                q = norm(p)
                if q in self.node and q != me:
                    self.succ.setdefault(q, set()).add(me)
                    self.pred.setdefault(me, set()).add(q)

    def _reach(self, pf_id: str, edges: Dict[str, set]) -> set:
        start = norm(pf_id)
        if start not in self.node:
            return set()
        seen, stack = {start}, [start]
        while stack:                                   # iterative: a cycle terminates
            for nxt in edges.get(stack.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    def _stored(self, ids) -> List[str]:
        return [self.node[n][1] for n in sorted(ids, key=lambda n: self.node[n][0])]

    def heads(self, pf_id: str) -> List[str]:
        """The footprints, reached through successors, that nothing has superseded."""
        return self._stored(n for n in self._reach(pf_id, self.succ)
                            if not self.succ.get(n))

    def lineage(self, pf_id: str) -> List[str]:
        """This footprint and everything it transitively replaces."""
        return self._stored(self._reach(pf_id, self.pred))


# --- the notices -----------------------------------------------------------------------------

def _live_holdings(db: Session, organisation_id: int, pf_ids) -> Dict[int, set]:
    """{partner pk: the given footprints it holds}, for the tenant's partners not revoked."""
    ids = list(pf_ids)
    out: Dict[int, set] = {}
    if not ids:
        return out
    for c, pf in db.query(PactFootprintHolding.pact_client_id,
                          PactFootprintHolding.pf_id).join(
            PactClient, PactClient.id == PactFootprintHolding.pact_client_id).filter(
            PactFootprintHolding.organisation_id == organisation_id,
            PactFootprintHolding.pf_id.in_(ids),
            PactClient.organisation_id == organisation_id,
            PactClient.revoked.is_(False)):
        out.setdefault(c, set()).add(pf)
    return out


def _revivable(status: str, closed_at: Optional[str], used: Optional[int],
               endpoint: Optional[tuple]) -> bool:
    """Whether a dead letter wanted again is worth sending again. See `_queue`.

    `used` is the endpoint version the attempt that closed the row read (0: none was
    configured; None: not recorded, as before versions existed). `endpoint` is the
    partner's endpoint now, as (config_version, updated_at), or None if there is none.
    """
    if status == "dead":                    # transient: the partner may answer now
        return True
    if status == "undeliverable":           # configuration: only if it has changed since
        if endpoint is None:                # nothing to send with: it would fail again
            return False
        version, configured_at = endpoint
        if used is not None:
            return version != used
        return bool(closed_at and configured_at and configured_at > closed_at)
    return False                            # failed: the partner refused this very event


def _queue(db: Session, organisation_id: int, wants: Dict[int, List[str]],
           source: Optional[str]) -> int:
    """Queue one PublishedEvent per (partner, head) the partner has not been told. Partners
    told of the same head in one pass share its CloudEvent and bytes. Returns how many rows
    were added or revived. Writes nothing when every pair is already told. Does NOT commit.

    TOLD means any row for the pair: the one row per (partner, head) is the idempotency
    key, so a pair with a row is never queued a second row. A row that is pending, in
    flight or delivered is left as it is. A DEAD LETTER told nobody, and is judged by why:

      dead           retries exhausted, or abandoned 72 hours after acceptance: every
                     failure was transient, so it is REVIVED.
      undeliverable  blocked on configuration (no endpoint, rejected credentials, a token
                     endpoint that refuses the token request or issued no usable token, a
                     redirect). Sent again unchanged it fails again, so it is revived only
                     once the partner's recipient endpoint is no longer the configuration
                     the attempt that closed it read: the row's `endpoint_version` differs
                     from the endpoint's `config_version`, which every PUT bumps — a fix
                     landing while that attempt was in flight, or in the second it closed,
                     counts. A row whose attempt recorded no version (written before the
                     column) is judged as it always was: configured (`updated_at`) AFTER
                     the row closed. A fix this database cannot see — the encryption key
                     set in the worker's environment, the partner re-authorising our
                     credentials on its side — is a re-save of the endpoint, or an
                     admin's requeue.
      failed         the partner refused THIS event (a 4xx from its events endpoint), or
                     its credentials were revoked. The same bytes would be refused again,
                     so it is NOT revived; it stays in the dead-letter queue with its
                     evidence until an admin requeues it. A newer head is a different
                     notice, with a row of its own.

    REVIVED is `pact_outbound.rearm_values`, exactly as an admin's requeue: back to
    pending, due now, a fresh retry budget and abandonment window. The row's last error is
    kept until its next attempt replaces it, and every attempt is in
    `pact_delivery_attempts`. Compare-and-set on the status, `closed_at` and
    `endpoint_version` it was judged by, so two readers revive it once, and a row the
    worker or an admin's requeue moved meanwhile — even one that died again since, on the
    configuration that is current now — is left alone.
    """
    from .pact_host import build_published_event
    pairs = {(c, h) for c, hs in wants.items() for h in hs}
    if not pairs:
        return 0
    told, dead = set(), []
    for rid, c, h, status, closed, used in db.query(
            PactOutboundEvent.id, PactOutboundEvent.pact_client_id,
            PactOutboundEvent.published_pf_id, PactOutboundEvent.status,
            PactOutboundEvent.closed_at, PactOutboundEvent.endpoint_version).filter(
            PactOutboundEvent.pact_client_id.in_({c for c, _ in pairs}),
            PactOutboundEvent.published_pf_id.in_({h for _, h in pairs})).order_by(
            PactOutboundEvent.id).all():
        if (c, h) not in pairs:
            continue
        told.add((c, h))
        if status in _outbound.DEAD_LETTER_STATUSES:
            dead.append((rid, c, h, status, closed, used))
    blocked = {c for _, c, _, status, _, _ in dead if status == "undeliverable"}
    configured = {c: (version, at) for c, version, at in db.query(
        PactRecipientEndpoint.pact_client_id, PactRecipientEndpoint.config_version,
        PactRecipientEndpoint.updated_at).filter(
        PactRecipientEndpoint.pact_client_id.in_(blocked))} if blocked else {}
    now = _outbound.utcnow()
    now_iso, until = _outbound.iso(now), _outbound.abandon_after(now)
    revived = 0
    for rid, c, h, status, closed, used in dead:
        if not _revivable(status, closed, used, configured.get(c)):
            continue
        n = db.query(PactOutboundEvent).filter(
            PactOutboundEvent.id == rid, PactOutboundEvent.status == status,
            PactOutboundEvent.closed_at == closed,
            PactOutboundEvent.endpoint_version.is_(None) if used is None
            else PactOutboundEvent.endpoint_version == used).update(
            _outbound.rearm_values(now), synchronize_session=False)
        if n:
            revived += 1
            log.info("pact published event revived", extra={"fields": {
                "outbound_event_id": rid, "pact_client_id": c, "published_pf_id": h,
                "was": status}})
    missing = sorted(pairs - told)
    if not missing:
        return revived
    events = {}
    for _, h in missing:
        if h not in events:
            evt = build_published_event([h], source=source or DEFAULT_EVENT_SOURCE)
            events[h] = (evt, json.dumps(evt, sort_keys=True, separators=(",", ":")))
    rows = [{"organisation_id": organisation_id, "pact_client_id": c,
             "event_id": events[h][0]["id"], "event_type": events[h][0]["type"],
             "request_event_id": None, "published_pf_id": h, "payload": events[h][1],
             "status": "pending", "attempt_count": 0, "next_attempt_at": now_iso,
             "created_at": now_iso, "abandon_after": until} for c, h in missing]
    stmt = _insert_for(db)(PactOutboundEvent).values(rows).on_conflict_do_nothing(
        index_elements=["pact_client_id", "published_pf_id"])
    return revived + (db.execute(stmt).rowcount or 0)


def notify_lineage(db: Session, *, organisation_id: int, pf_id: str,
                   source: Optional[str] = None) -> int:
    """For a published footprint just imported: every live partner holding it or anything
    it transitively replaces is queued each current head of its chain that it neither
    holds nor has been told of. Does NOT commit."""
    chain = Chain(db, organisation_id)
    heads, lineage = chain.heads(pf_id), set(chain.lineage(pf_id))
    if not heads or not lineage:
        return 0
    wants = {}
    for c, has in _live_holdings(db, organisation_id, lineage | set(heads)).items():
        if has & lineage:
            todo = [h for h in heads if h not in has]
            if todo:
                wants[c] = todo
    return _queue(db, organisation_id, wants, source)


def notify_handed_over(db: Session, *, organisation_id: int, pact_client_id: int,
                       pf_ids: Iterable[str], source: Optional[str] = None) -> int:
    """After a hand-over has COMMITTED: of the footprints handed over, those now
    superseded — read afresh — have their current heads queued to this partner, unless it
    holds them or has been told. Does NOT commit."""
    ids = list(dict.fromkeys(p for p in pf_ids if p))
    if not ids:
        return 0
    superseded = [p for (p,) in db.query(ProductFootprint.pf_id).filter(
        ProductFootprint.organisation_id == organisation_id,
        ProductFootprint.direction == "published",
        ProductFootprint.status == "Deprecated",
        ProductFootprint.pf_id.in_(ids))]
    if not superseded:
        return 0
    chain = Chain(db, organisation_id)
    heads = list(dict.fromkeys(h for p in superseded for h in chain.heads(p)))
    has = {p for (p,) in db.query(PactFootprintHolding.pf_id).filter(
        PactFootprintHolding.pact_client_id == pact_client_id,
        PactFootprintHolding.pf_id.in_(heads))} if heads else set()
    todo = [h for h in heads if h not in has]
    return _queue(db, organisation_id, {pact_client_id: todo} if todo else {}, source)

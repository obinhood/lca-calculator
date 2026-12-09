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
  * Section 7.2.1: from v3.0 "a change to any part of the footprint MUST result in a new
    footprint with a new id"; the old id SHOULD go in `precedingPfIds` and the old PCF
    MUST be marked Deprecated. So in v3 an "update" IS a new footprint.

WHAT IS BUILT
-------------
"Relevant" is not defined by the spec. Here it means a partner that has been HANDED a
footprint the new one replaces — 6.2.2's "after a data owner has sent a PCF to the data
recipient". That needs a record of hand-overs, which did not exist: `GET /3/footprints`
served everything to every client and logged nothing. `pact_footprint_holdings` is that
record, written by `record_served` on all three paths that hand a footprint over:

  list      GET /3/footprints — every footprint on the page served
  get       GET /3/footprints/{id}
  request   the RequestFulfilledEvent queued for a RequestCreatedEvent, recorded in the
            SAME transaction as its outbox row (see models.PactFootprintHolding for why at
            queueing rather than at delivery)

One row per (partner credential, pfId), inserted with ON CONFLICT DO NOTHING against the
unique constraint: a page is ONE statement, a re-read writes nothing new, and two
concurrent reads cannot make a duplicate. Recording happens before the response is
returned; if it fails, the read fails, because a footprint served without a record is a
holder that would later be silently missed.

When a PUBLISHED footprint is imported naming held footprints in `precedingPfIds`
(`pact_store.import_footprint`, the only place this platform supersedes one), every
holder of any of them is sent ONE PublishedEvent, queued in the import's own transaction
through the ordinary outbox: same CloudEvents envelope, same worker, retry schedule,
72-hour abandonment and recipient-endpoint configuration as a request's answer.

  * `pfIds` is the NEW footprint (7.2.1: the update is the new id). The superseded id is
    not listed: it did not change except in status, and the new document names it in
    `precedingPfIds`, which is how 7.2.1 says a recipient tracks back. If the new
    footprint arrived already superseded (an out-of-order import), its published
    successors are listed too, so a holder is not pointed at a superseded footprint alone.
    A received successor is not listed: it is not served, so it could not be fetched.
  * A holder is told of the NEXT change only if it is handed the new footprint (by
    fetching it, as 5.8.4 expects) or the next one names what it holds in
    `precedingPfIds`: the record is of hand-overs, not of notices.
  * A brand-new footprint with no predecessor is announced to nobody: no partner holds
    it, so none is "relevant" on this record. Partners find it by listing (section 5.2).
  * A revoked partner gets nothing, though it held the footprint; one revoked after the
    event was queued is refused by the worker's preflight. A revoked ORGANISATION's events
    are held by the worker (`pact_delivery`) until the revocation is lifted.
  * A holder with no events endpoint configured is still queued: the worker files the row
    `undeliverable` (no_recipient_endpoint) in the admin's outbox, which can be requeued
    once an endpoint is configured. Skipping it would be a silent miss.
"""
import json
from datetime import datetime
from typing import Iterable, List, Optional

from sqlalchemy.orm import Session

from ..models import PactClient, PactFootprintHolding, PactOutboundEvent
from . import pact_outbound as _outbound

VIAS = ("list", "get", "request")
DEFAULT_EVENT_SOURCE = "/3/events"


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


def record_served(db: Session, *, organisation_id: int, pact_client_id: int,
                  pf_ids: Iterable[str], via: str,
                  now: Optional[datetime] = None) -> None:
    """Record that this partner credential has been handed these footprints.

    One statement for the whole set; a (client, pfId) already recorded is left as it was,
    so `first_served_*` keeps the first hand-over. Does NOT commit: the caller's
    transaction decides, so the request path records with its outbox row.
    """
    if via not in VIAS:
        raise ValueError(f"via must be one of {VIAS}")
    ids = list(dict.fromkeys(p for p in pf_ids if p))
    if not ids:
        return
    at = _outbound.iso(now or _outbound.utcnow())
    rows = [{"organisation_id": organisation_id, "pact_client_id": pact_client_id,
             "pf_id": p, "first_served_at": at, "first_served_via": via} for p in ids]
    stmt = _insert_for(db)(PactFootprintHolding).values(rows)
    db.execute(stmt.on_conflict_do_nothing(index_elements=["pact_client_id", "pf_id"]))


def live_holders(db: Session, organisation_id: int, pf_ids: Iterable[str]) -> List[PactClient]:
    """The tenant's partners, not revoked, that have been handed any of `pf_ids`."""
    ids = list(pf_ids)
    if not ids:
        return []
    return db.query(PactClient).join(
        PactFootprintHolding, PactFootprintHolding.pact_client_id == PactClient.id
    ).filter(
        PactFootprintHolding.organisation_id == organisation_id,
        PactFootprintHolding.pf_id.in_(ids),
        PactClient.organisation_id == organisation_id,
        PactClient.revoked.is_(False),
    ).distinct().order_by(PactClient.id).all()


def enqueue_published(db: Session, *, organisation_id: int, pf_ids: List[str],
                      superseded_pf_ids: Iterable[str],
                      source: Optional[str] = None) -> int:
    """Queue one PublishedEvent naming `pf_ids` to every live holder of any footprint in
    `superseded_pf_ids`. Returns how many were queued. Does NOT commit: the import that
    superseded them commits the event with the footprint, so neither exists without the
    other."""
    from .pact_host import build_published_event
    targets = live_holders(db, organisation_id, superseded_pf_ids)
    if not targets:
        return 0
    evt = build_published_event(pf_ids, source=source or DEFAULT_EVENT_SOURCE)
    payload = json.dumps(evt, sort_keys=True, separators=(",", ":"))
    now = _outbound.utcnow()
    now_iso = _outbound.iso(now)
    for client in targets:
        db.add(PactOutboundEvent(
            organisation_id=organisation_id, pact_client_id=client.id,
            event_id=evt["id"], event_type=evt["type"], request_event_id=None,
            payload=payload, status="pending", attempt_count=0,
            next_attempt_at=now_iso, created_at=now_iso,
            abandon_after=_outbound.abandon_after(now)))
    return len(targets)

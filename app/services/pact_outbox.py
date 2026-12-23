"""The PACT outbox as a tenant admin reads it: GET /pact/outbox.

Each outbound event with every delivery attempt it has had, and the counts by state.
The rows themselves, and what changes them, are pact_outbound's; this only shows them.
"""
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import PactClient, PactDeliveryAttempt, PactOutboundEvent
from .pact_outbound import (ABANDONED_ERROR_CLASS, DEAD_LETTER_STATUSES,
                            HELD_ERROR_CLASS, STATUSES)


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

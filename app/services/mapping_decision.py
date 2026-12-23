"""A reviewer's binding decision, written onto the binding it was made against.

POST /mappings/{id}/approve and /override read the line, decide, then write, and a
decision another request commits in between is one the writer never saw. Written over
it, an approval undid a person's committed override and left an approved row carrying
that override's basis: scored as the override, journalled as an approval on the
suggestion's basis. So each write names the binding it read, as the PACT release's does
(pact_withdrawal.release_withdrawn_bindings), and a write that did not take is refused
(409), never retried: the decision was made about a binding the line no longer has.

``override_basis`` is what an override leaves in ``mapping_basis``.
"""
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ..models import ActivityRecord
from .pact_withdrawal import WITHDRAWN_BASIS

#: The columns a binding decision is made against: every one the journal records.
BINDING = ("factor_id", "suggested_factor_id", "mapping_status", "mapping_basis",
           "mapping_confidence")
#: Marks the basis of a suggestion an override set aside (``override_basis``).
REJECTED = "rejected:"


def write_decision(db: Session, a: ActivityRecord, refuse, **values) -> None:
    """Write ``values`` onto ``a`` only while its binding is still the one this request
    read, else roll back and ``refuse`` (409), saying where the line stands now.

    Call it before changing any attribute of ``a``: what ``a`` holds is what was read. On
    success ``a`` carries the written values as committed state, so the journal entry
    written next reads exactly what the row now holds.
    """
    aid = a.id
    took = db.execute(
        update(ActivityRecord)
        .where(ActivityRecord.id == aid,
               *(getattr(ActivityRecord, c).is_not_distinct_from(getattr(a, c))
                 for c in BINDING))
        .values(**values)
        .execution_options(synchronize_session=False)).rowcount
    if took == 1:
        for column, value in values.items():
            set_committed_value(a, column, value)
        db.expire(a, ["factor", "suggested_factor"])
        return
    db.rollback()
    now = db.execute(select(ActivityRecord.mapping_status, ActivityRecord.factor_id)
                     .where(ActivityRecord.id == aid)).first()
    if now is None:
        refuse(404, "activity not found for this organisation")
    status, fid = now
    refuse(409, f"activity {aid} was not written: another decision on it committed after "
                "this request read it, so this one was made about a binding the line no "
                f"longer has. It is now {status}, "
                + (f"bound to factor {fid}" if fid is not None else "with no factor bound")
                + f"; read its journal (GET /mappings/audit?activity_id={aid}) and decide "
                  "on it as it stands.",
           activity_id=aid, mapping_status=status, factor_id=fid)


def override_basis(a: ActivityRecord, factor_id: int) -> Optional[str]:
    """The ``mapping_basis`` an override binding ``factor_id`` leaves on ``a``.

    A basis says how the factor it was written for matched: the suggestion while the line
    awaits review, the bound factor once bound, and the suggestion again once an override
    has set it aside as 'rejected:<basis>'. It describes the new binding only when the
    reviewer binds that very factor, which then scores as approving it (or, for a line
    already on it, as before). Bound away from the suggestion, it is kept only as the
    record of what was rejected, which dq scores as a human decision and which an override
    back to that suggestion restores: a detour through another factor cannot score the
    suggestion better than approving it. Any other basis describes a factor the line has
    left, and none is kept. A withdrawn footprint's basis says why the line was queued,
    not how any factor matched.
    """
    basis = a.mapping_basis
    if not basis or basis == WITHDRAWN_BASIS:
        return None
    if basis.startswith(REJECTED):
        basis, described = basis[len(REJECTED):], a.suggested_factor_id
    elif a.mapping_status == "needs_review":
        described = a.suggested_factor_id
    else:
        described = a.factor_id
    if described is None:
        return None
    if described == factor_id:
        return basis
    return REJECTED + basis if described == a.suggested_factor_id else None

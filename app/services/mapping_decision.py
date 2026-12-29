"""What a reviewer's binding decision leaves in ``mapping_basis``, and what is said of it.

POST /mappings/{id}/approve and /override read the line under the lock their write takes
(main._get_own_activity(to_decide=True), mapping_pass.read_to_decide), so a decision
another request commits meanwhile is one this request waits for and then reads: the
decision is made on the line as it is, never written over one it did not see. What is
left to decide is the basis: ``override_basis`` is what an override leaves in it.

``binding_warnings`` is what the response says when the next run will refuse the line.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityRecord, EmissionFactor
from .calc import scope_of
from .pact_withdrawal import WITHDRAWN_BASES
from .resolver_rules import run_may_refuse, run_refusal

#: Marks the basis of a suggestion an override set aside (``override_basis``).
REJECTED = "rejected:"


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
    left, and none is kept. A withdrawn footprint's basis (either of WITHDRAWN_BASES) says
    why the line was queued, not how any factor matched.
    """
    basis = a.mapping_basis
    if not basis or basis in WITHDRAWN_BASES:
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


#: Warnings one response prints; `activities_warned` counts them all.
MAX_WARNINGS = 50


def _refused_by_the_run(db: Session, activities: list) -> list:
    """[(activity id, why)] for each activity whose bound factor cannot price it, in the
    run's own words (resolver_rules.run_refusal). Reads the binding and the scope as the
    request leaves them, before it commits."""
    ids = {a.factor_id for a in activities if a.factor_id is not None}
    bound = {f.id: f for f in db.query(EmissionFactor).filter(
        EmissionFactor.id.in_(ids), run_may_refuse())} if ids else {}
    said = [(a.id, run_refusal(a, scope_of(a.scope, a.category)[0], bound[a.factor_id]))
            for a in activities if a.factor_id in bound]
    return sorted((aid, why) for aid, why in said if why)


def binding_warnings(db: Session, activity: ActivityRecord) -> list:
    """What the response to binding one line says of it: [] when a run can price it.

    A contractual factor (a supplier's rate, a PACT footprint) cannot price location-based
    Scope 2, and the run refuses the line. An override, an approval and a PACT bind each
    answered 200 with nothing said, so the preparer met it as a data error and a missing
    figure. A warning and not a refusal: the line's scope can be declared later.

    Nor can a factor whose stored method is none of the four, in any scope: said here the
    same way, and the run leaves the line out until another factor is bound."""
    return [why for _aid, why in _refused_by_the_run(db, [activity])]


def bulk_binding_warnings(db: Session, activities: list) -> dict:
    """`binding_warnings` for a request over many lines, each named. POST /activities/scope
    is the mirror case: Scope 2 declared over lines already bound to a supplier's rate."""
    said = _refused_by_the_run(db, activities)
    return {"warnings": [f"activity {aid}: {why}" for aid, why in said[:MAX_WARNINGS]],
            "activities_warned": len(said)}

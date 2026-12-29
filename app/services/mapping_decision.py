"""What a reviewer's binding decision leaves in ``mapping_basis``, and what is said of it.

POST /mappings/{id}/approve and /override read the line under the lock their write takes
(main._get_own_activity(to_decide=True), mapping_pass.read_to_decide), so a decision
another request commits meanwhile is one this request waits for and then reads: the
decision is made on the line as it is, never written over one it did not see. What is
left to decide is the basis: ``override_basis`` is what an override leaves in it.

``binding_warnings`` is what the response says when the next run will refuse the line.
``bulk_binding_warnings`` also names the lines a declaration leaves on a factor the
automatic mapping bound and would now leave for a person to review.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityRecord, EmissionFactor
from .calc import scope_of
from .pact_withdrawal import WITHDRAWN_BASES
from .resolver import proposed_state
from .resolver_rules import activity_year, run_may_refuse, run_refusal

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


def _unreviewed(db: Session, activities: list) -> list:
    """[(activity, why)] for each line on a factor the automatic mapping bound and, as the
    line now is, would not bind to it: a person's review was skipped.

    A Global factor binds by itself to a GB line of Scope 3 and is only suggested for one of
    Scope 2. Declared Scope 2 after it was bound, 1,000 kWh kept a Global 0.5 kg/kWh and was
    priced at 500 kg with nothing said.

    ASKED OF THE FACTOR HELD, not whether today's catalogue would pick the same one. That
    also changes when a newer edition loads, which leaves the old figure true of its own
    year (pact_withdrawal), and when a line on the grid average is declared Scope 3 while
    the catalogue holds some supplier's rate, which the average may stand beside. Neither
    skipped a review, and the call to print for them would price a 2025 line with the 2026
    factor, or a purchase with a supplier nobody said it came from.

    ONE QUESTION FOR ALL LINES ALIKE in what the resolver reads of them, so a declaration
    over a file costs by its distinct lines. All but the description: it only ever leads to
    a suggestion (resolver.CONFIDENCE), and nearly every line has its own."""
    asked, found = {}, []
    for a in activities:
        if a.mapping_status != "auto" or a.factor_id is None:
            continue                    # a person decided it, or nothing is bound
        scope = scope_of(a.scope, a.category)[0]
        alike = (a.organisation_id, a.factor_id, scope, a.category, a.subcategory, a.geo,
                 a.unit, activity_year(a))
        if alike not in asked:
            asked[alike] = _not_bound_now(db, a, scope)
        if asked[alike] is not None:
            found.append((a, asked[alike]))
    return found


def _not_bound_now(db: Session, activity: ActivityRecord, scope: str) -> Optional[str]:
    """Why the automatic mapping would not bind the factor `activity` holds to it now, or
    None when it would."""
    state, action = proposed_state(db, activity, only=activity.factor_id)
    if action == "auto_mapped":
        return None
    why = f"For a Scope {scope} line the automatic mapping would not bind it"
    if action == "suggested" and state["mapping_basis"].startswith("global_geo_sensitive"):
        why += (": a grid's rate depends on where it is, so a Global factor is only "
                "suggested, for a person to review")
    return why


def _review_warning(db: Session, activity: ActivityRecord, why: str) -> str:
    """What is said of one line of `_unreviewed`, with the call that puts it right: binding
    the factor the automatic mapping would bind now, or else confirming the one held."""
    held, call = db.get(EmissionFactor, activity.factor_id), f"/mappings/{activity.id}/override"
    new, action = proposed_state(db, activity)
    if action == "auto_mapped":
        better = db.get(EmissionFactor, new["factor_id"])
        remedy = (f"It would bind factor {better.id} ({better.geography}) instead: "
                  f"POST {call}?factor_id={better.id}.")
    else:
        remedy = (f"If it is right for this line, confirm it: POST {call}?factor_id={held.id}. "
                  f"If not, bind the right one with the same call.")
    return (f"factor {held.id} ({held.geography}) was bound automatically and no one has "
            f"reviewed it. {why}. It stays bound, and the next run uses it. {remedy} Then "
            f"recompute.")


def bulk_binding_warnings(db: Session, activities: list) -> dict:
    """`binding_warnings` for a request over many lines, each named. POST /activities/scope
    is the mirror case: Scope 2 declared over lines already bound to a supplier's rate, or
    to a factor that as Scope 2 waits for a review (`_unreviewed`). A line the run refuses
    is named for that alone. All are counted, and only those named are written out: the
    call to print is a search of the catalogue for each."""
    refused = dict(_refused_by_the_run(db, activities))
    unreviewed = {a.id: (a, why) for a, why in _unreviewed(
        db, [a for a in activities if a.id not in refused])}
    ids = sorted([*refused, *unreviewed])
    return {"warnings": [
                f"activity {i}: " + (refused[i] if i in refused
                                     else _review_warning(db, *unreviewed[i]))
                for i in ids[:MAX_WARNINGS]],
            "activities_warned": len(ids)}

"""What a supplier's withdrawal does to the lines resting on its footprint.

`pact_factor.withdrawn_footprint` is the rule: a PACT footprint its author has superseded
(Deprecated), or one this tenant does not hold, prices nothing new, and every path that
binds asks it. This module handles what was bound BEFORE the withdrawal.
"""
from sqlalchemy.orm import Session

from ..models import EmissionFactor
from .pact_factor import PACT_FACTOR_SOURCE, _held_and_active, withdrawn_footprint

# The mapping_basis of an activity released for review, so the queue says why it is there.
WITHDRAWN_BASIS = "pact_footprint_withdrawn"


def reproposable():
    """SQL over ActivityRecord: a row the automatic mapping passes may re-propose.

    Not one released by `release_withdrawn_bindings`. The binding it lost was a person's
    assertion that this purchase IS the supplier's product; the next upload's pass would
    replace it with whatever happened to match — an industry average, at basis exact — and
    empty the queue the release put it in. It waits for a person, as the bind did.
    """
    from ..models import ActivityRecord
    return ActivityRecord.mapping_basis.is_distinct_from(WITHDRAWN_BASIS)


def release_withdrawn_bindings(db: Session, organisation_id: int) -> list:
    """Unbind every activity of this tenant that still rests on a withdrawn PACT figure.

    Each goes to the review queue — factor and suggestion cleared, `needs_review`, basis
    WITHDRAWN_BASIS — and the journal records it: action `unmapped`, actor `engine`, the
    footprint and its successor in the note. Returns
    ``[{activity_id, factor_id, pf_id}]``. Idempotent. Does NOT commit: the caller commits
    it with what it rests on — the supersession that caused it, or the run it precedes —
    so a refused run releases nothing.

    WHY RELEASE, when a catalogue factor superseded through `supersedes_id` stays bound: a
    newer catalogue vintage leaves the old figure true of its own year, while a supplier's
    superseding PCF withdraws its predecessor, which is why it is not materialised either.
    Leaving the line bound would make every later run report the withdrawn figure as
    best-pedigree, 100% primary data; flagging it inside the run would need a PACT branch
    in the calculation engine, which this module exists not to have. Released, the line is
    one the next run counts as unmapped — an exclusion it reports, never a silent figure —
    and the person who bound it rebinds it to the correction.
    """
    from ..models import ActivityRecord, factor_visible_to
    from .mapping_audit import record as _audit
    withdrawn_factors = db.query(EmissionFactor.id).filter(
        EmissionFactor.source == PACT_FACTOR_SOURCE,
        factor_visible_to(organisation_id), ~_held_and_active())
    acts = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.factor_id.in_(withdrawn_factors)).order_by(ActivityRecord.id).all()
    why, released = {}, []
    for a in acts:
        fid = a.factor_id
        if fid not in why:
            why[fid] = withdrawn_footprint(db, db.get(EmissionFactor, fid))
        w = why[fid]
        if w is None:                 # the two forms of the rule agree; never unbind on doubt
            continue
        before = a.mapping_status
        a.factor_id = a.suggested_factor_id = None
        a.mapping_status, a.mapping_basis, a.mapping_confidence = (
            "needs_review", WITHDRAWN_BASIS, None)
        _audit(db, a, "unmapped", from_factor_id=fid, from_status=before, actor="engine",
               note=f"binding released for review: {w['reason']}", commit=False)
        released.append({"activity_id": a.id, "factor_id": fid, "pf_id": w["pf_id"]})
    if released:
        db.flush()
        # The FK columns are cleared; a relationship loaded earlier in this session would
        # still hand the run the withdrawn factor object.
        for a in acts:
            db.expire(a, ["factor", "suggested_factor"])
    return released

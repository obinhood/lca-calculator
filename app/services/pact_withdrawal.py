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


# What a released line becomes: written by the release's conditional UPDATE, then set on
# the loaded object as committed state, so the journal and a run in the same session read
# what was written without reading it back.
_RELEASED = {"factor_id": None, "suggested_factor_id": None, "mapping_status": "needs_review",
             "mapping_basis": WITHDRAWN_BASIS, "mapping_confidence": None}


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

    ONE CONDITIONAL WRITE PER LINE. The lines are read, then written, and between the two a
    person can rebind one (POST /mappings/{id}/override) or a concurrent release — another
    run's, or an import's — can get there first. So each write names what it read,
    ``UPDATE ... WHERE id = ? AND factor_id = ? AND mapping_status IS ?``, and only a write
    that took is journalled. Written unconditionally, the release undid a person's committed
    decision and journalled a transition from a factor the line had already left, and two
    releases racing journalled one release twice. A line that moved is not chased: it moved
    by a decision made after this look, and the next look sees wherever it went.
    """
    from sqlalchemy import update
    from sqlalchemy.orm.attributes import set_committed_value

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
        fid, before = a.factor_id, a.mapping_status
        if fid not in why:
            why[fid] = withdrawn_footprint(db, db.get(EmissionFactor, fid))
        w = why[fid]
        took = 0
        if w is not None:             # the two forms of the rule agree; never unbind on doubt
            took = db.execute(
                update(ActivityRecord)
                .where(ActivityRecord.id == a.id, ActivityRecord.factor_id == fid,
                       ActivityRecord.mapping_status.is_not_distinct_from(before))
                .values(**_RELEASED)
                .execution_options(synchronize_session=False)).rowcount
        if took != 1:
            # Not released here, or it moved since it was read: whoever reads it next in
            # this session (the run this release precedes) reads it as it is now.
            db.expire(a)
            continue
        for column, value in _RELEASED.items():
            set_committed_value(a, column, value)
        # The FK columns are cleared; a relationship loaded earlier in this session would
        # still hand the run the withdrawn factor object.
        db.expire(a, ["factor", "suggested_factor"])
        _audit(db, a, "unmapped", from_factor_id=fid, from_status=before, actor="engine",
               note=f"binding released for review: {w['reason']}", commit=False)
        released.append({"activity_id": a.id, "factor_id": fid, "pf_id": w["pf_id"]})
    return released

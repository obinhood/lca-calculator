"""What a supplier's withdrawal does to the lines and the runs resting on its footprint.

`pact_factor.withdrawn_footprint` is the rule: a PACT footprint its author has superseded
(Deprecated), or one this tenant does not hold, prices nothing new. Every path that binds
asks it, under its own write. This module handles the rest.

THE RELEASE (`release_withdrawn_bindings`). A line bound while its footprint was Active is
unbound for review and journalled: once the correction's import has committed, and again
before every run. A voided line is in no run and no queue, so it keeps the binding it had.

THE RUN'S LAST LOOK (`compute_current`). The release before a run cannot see a binding that
commits after it looked and before the run reads its activities: a writer that looked while
the footprint was Active and wrote after the correction committed. So every run is computed
under a look taken as it commits. If a line it priced rests on a footprint withdrawn by
then, nothing is committed, and the release and the run are done again. Deprecated is
terminal, so a footprint still Active at that look was Active when the run read the line:
whatever a run commits, its supplier stood behind when the run priced it. The look also asks
whether each footprint a line priced is valid for the line's activity, as the run read it
and as it stands (`pact_expiry.lines_outside_validity`): an activity's dates can move after
the release looked. And whether an activity the run covers was voided since it read them
(`activity_void.voided_meanwhile`): a void says no run counts the row from then on, and one
computing meanwhile committed the row's figure after the void had answered. calc.py stays
free of PACT: the look is a commit hook set on the session, around the call, by this module.
"""
import json
from contextlib import contextmanager

from sqlalchemy import event, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ..models import (ActivityRecord, CalculationRun, EmissionFactor, EmissionLineItem,
                      factor_visible_to)
from .activity_void import live, voided_ids, voided_meanwhile
from .pact_factor import PACT_FACTOR_SOURCE, _held_and_active, withdrawn_footprint

# The mapping_basis of an activity released for review, so the queue says why it is there:
# a binding a person made (bound, approved or overrode), which waits for a person...
WITHDRAWN_BASIS = "pact_footprint_withdrawn"
# ...or one the automatic mapping made, which no person decided.
WITHDRAWN_AUTO_BASIS = "pact_footprint_withdrawn_auto"
WITHDRAWN_BASES = (WITHDRAWN_BASIS, WITHDRAWN_AUTO_BASIS)


def reproposable():
    """SQL over ActivityRecord: a row the automatic mapping passes may re-propose.

    Not one released by `release_withdrawn_bindings` from a person's binding. That binding
    was a person's assertion that this purchase IS the supplier's product; the next
    upload's pass would replace it with whatever happened to match — an industry average,
    at basis exact — and empty the queue the release put it in. It waits for a person, as
    the bind did. A binding the pass itself made is released under WITHDRAWN_AUTO_BASIS and
    IS re-proposed: no person decided it, and the pass may bind an exact reference factor in
    its place. Never the correction's factor: since uploads stopped binding footprints, a
    footprint prices only what its buyer binds. Until the pass can bind it, it stays as
    released (resolver.proposed_state).
    """
    return ActivityRecord.mapping_basis.is_distinct_from(WITHDRAWN_BASIS)


def _released_basis(status) -> str:
    """The basis a line bound under `status` is released with. Only "auto" is the pass's own
    binding. "approved" and "overridden" are a person's, and any other status (a row
    written before statuses said who bound it) is not known to be the pass's: it waits."""
    return WITHDRAWN_AUTO_BASIS if status == "auto" else WITHDRAWN_BASIS


def nothing_to_approve(activity: ActivityRecord) -> str:
    """Why POST /mappings/{id}/approve refuses a line awaiting review with no suggestion,
    and what to do instead. The release leaves exactly that state, and the refusal used to
    say "not awaiting review" of a line sitting in the review queue."""
    aid = activity.id
    if activity.mapping_basis in WITHDRAWN_BASES:
        again = (" It was bound automatically, so the next upload's mapping pass binds it "
                 "again on an exact match to a reference factor. It never binds a "
                 "footprint's factor: the current footprint's is bound only by request."
                 if activity.mapping_basis == WITHDRAWN_AUTO_BASIS else "")
        return (f"activity {aid} is awaiting review with no suggestion to approve: its "
                f"binding was released because the PACT footprint it rested on was "
                f"withdrawn by its supplier, or is not valid for the activity's date "
                f"(GET /mappings/audit?activity_id={aid} names the footprint, and what "
                f"replaced it or when it ceased to be valid). Bind it to the current "
                f"footprint's factor (POST /pact/factors/{{factor_id}}/bind) or choose a "
                f"factor (POST /mappings/{aid}/override).{again}")
    return (f"activity {aid} is awaiting review with no suggestion to approve: choose a "
            f"factor (POST /mappings/{aid}/override).")


def _withdrawn_factors(organisation_id: int):
    """SQL: the PACT factors this tenant may bind whose footprint is withdrawn. The SQL form
    of `withdrawn_footprint`, which confirms each before anything acts on it."""
    return select(EmissionFactor.id).where(
        EmissionFactor.source == PACT_FACTOR_SOURCE,
        factor_visible_to(organisation_id), ~_held_and_active())


# What a released line becomes, with its basis (`_released_basis`): written by the
# release's conditional UPDATE, then set on the loaded object as committed state, so the
# journal and a run in the same session read what was written without reading it back.
_RELEASED = {"factor_id": None, "suggested_factor_id": None, "mapping_status": "needs_review",
             "mapping_confidence": None}


def release_withdrawn_bindings(db: Session, organisation_id: int) -> list:
    """Unbind every activity of this tenant that still rests on a withdrawn PACT figure.

    Each goes to the review queue — factor and suggestion cleared, `needs_review`, basis
    WITHDRAWN_BASIS, or WITHDRAWN_AUTO_BASIS for a binding the automatic mapping made — and
    the journal records it: action `unmapped`, actor `engine`, the footprint and its
    successor in the note. Returns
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
    acts = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id, live(),
        ActivityRecord.factor_id.in_(_withdrawn_factors(organisation_id))
    ).order_by(ActivityRecord.id).all()
    why, released = {}, []
    for a in acts:
        fid, before = a.factor_id, a.mapping_status
        if fid not in why:
            why[fid] = withdrawn_footprint(db, db.get(EmissionFactor, fid))
        w = why[fid]
        if w is None:                 # the two forms of the rule agree; never unbind on doubt
            db.expire(a)
            continue
        if release_binding(db, a, fid, before, w["reason"]):
            released.append({"activity_id": a.id, "factor_id": fid, "pf_id": w["pf_id"]})
    return released


def release_binding(db: Session, a: ActivityRecord, fid: int, before, why: str) -> bool:
    """Release one line, read bound to factor `fid` under status `before`, for review: the
    one conditional write described above, journalled with `why` only if it took. The one
    release of a line resting on a PACT figure it may not be priced by: withdrawn here, or
    not valid for its date (`pact_expiry.release_expired_bindings`)."""
    from .mapping_audit import record as _audit
    values = {**_RELEASED, "mapping_basis": _released_basis(before)}
    took = db.execute(
        update(ActivityRecord)
        .where(ActivityRecord.id == a.id, live(), ActivityRecord.factor_id == fid,
               ActivityRecord.mapping_status.is_not_distinct_from(before))
        .values(**values)
        .execution_options(synchronize_session=False)).rowcount
    if took != 1:
        # It moved since it was read: whoever reads it next in this session (the run this
        # release precedes) reads it as it is now.
        db.expire(a)
        return False
    for column, value in values.items():
        set_committed_value(a, column, value)
    # The FK columns are cleared; a relationship loaded earlier in this session would
    # still hand the run the released factor object.
    db.expire(a, ["factor", "suggested_factor"])
    again = (" Bound automatically, so the next mapping pass binds it again on an exact "
             "match to a reference factor; a footprint's factor is bound only by request."
             if values["mapping_basis"] == WITHDRAWN_AUTO_BASIS else "")
    _audit(db, a, "unmapped", from_factor_id=fid, from_status=before, actor="engine",
           note=f"binding released for review: {why}{again}", commit=False)
    return True


# --- the run's last look ---------------------------------------------------------------

# How many times a run is computed again before it gives up: each retry needs a supplier
# withdrawal to land inside the previous attempt, so a third is already a pathology.
ATTEMPTS = 3


class WithdrawnMeanwhile(Exception):
    """Lines of the run rest on footprints withdrawn while it computed (`withdrawn`, holding
    `withdrawn_footprint`'s answer for each), or not valid for an activity a line priced
    (`outside_validity`, holding `pact_expiry.outside_validity`'s answer for each); or
    activities it covers were voided while it computed (`voided`, their ids)."""

    def __init__(self, withdrawn: list, outside_validity: list = (), voided: list = ()):
        self.withdrawn, self.outside_validity = withdrawn, list(outside_validity)
        self.voided = list(voided)
        moved = ([f"a supplier withdrew {', '.join(w['pf_id'] for w in withdrawn)}"]
                 if withdrawn else []) + ([
            f"lines on {', '.join(sorted({o['pf_id'] for o in self.outside_validity}))} came "
            f"to rest outside the footprint's validity"] if self.outside_validity else [])
        if self.voided:
            n, named = len(self.voided), ", ".join(map(str, self.voided[:20]))
            named += f" and {n - 20} more" if n > 20 else ""
            moved_and = moved + [f"activity {named} was voided" if n == 1 else
                                 f"activities {named} were voided"]
            super().__init__(
                f"{' and '.join(moved_and)} while this run was computing, on each of "
                f"{ATTEMPTS} attempts, and the run had read {'it' if n == 1 else 'them'}: "
                f"nothing was written. Run it again: a voided activity is in no run"
                + (", and a line whose footprint may no longer price it is released for "
                   "review before the run computes." if moved else "."))
            return
        super().__init__(
            f"{' and '.join(moved)} while this run was computing, on each of {ATTEMPTS} "
            f"attempts, and the run had priced it: nothing was written. Run it again: lines "
            f"resting on a withdrawn footprint, or on one not valid for their date, are "
            f"released for review before the run computes.")

    @property
    def context(self) -> dict:
        """What a 503 for this carries: every list its message can name. The two endpoints
        that refuse with it wrote their own, and POST /demo/seed's left out
        `outside_validity`."""
        return {"withdrawn": self.withdrawn, "outside_validity": self.outside_validity,
                "voided": self.voided}


def _withdrawn_lines(db: Session, organisation_id: int, run_ids: list) -> list:
    """`withdrawn_footprint`'s answer for every factor a line of these runs was priced by
    whose footprint is withdrawn now, or [] if there is none.

    Read from the lines themselves (the factor id each froze), because the activity may
    have been released since the run read it: its binding now says nothing about what the
    run priced. Parsed only when the tenant has a withdrawn PACT factor at all.
    """
    withdrawn = set(db.scalars(_withdrawn_factors(organisation_id)))
    if not withdrawn:
        return []
    priced = set()
    for (details,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id.in_(run_ids)):
        fid = json.loads(details).get("factor_id")
        if fid in withdrawn:
            priced.add(fid)
    found = (withdrawn_footprint(db, db.get(EmissionFactor, fid)) for fid in sorted(priced))
    return [w for w in found if w is not None]


@contextmanager
def _last_look(db: Session, organisation_id: int):
    """While open, committing `db` with a run whose lines rest on a withdrawn footprint, or
    on one not valid for a line's activity, or that covers an activity voided since this was
    opened, raises WithdrawnMeanwhile instead, and compute_co2e rolls the run back."""
    runs, voided_before = [], voided_ids(db, organisation_id)

    def persisted(session, obj):
        if isinstance(obj, CalculationRun):
            runs.append(obj.id)

    def look(session):
        from .pact_expiry import lines_outside_validity
        if runs:
            session.flush()
            found = _withdrawn_lines(session, organisation_id, runs)
            outside = lines_outside_validity(session, organisation_id, runs)
            voided = voided_meanwhile(session, organisation_id, voided_before, runs)
            if found or outside or voided:
                raise WithdrawnMeanwhile(found, outside, voided)

    event.listen(db, "pending_to_persistent", persisted)
    event.listen(db, "before_commit", look)
    try:
        yield
    finally:
        event.remove(db, "pending_to_persistent", persisted)
        event.remove(db, "before_commit", look)


def compute_current(db: Session, organisation_id: int, **kwargs) -> CalculationRun:
    """`calc.compute_co2e`, so that no line of the run rests on a withdrawn PACT figure, or
    on one not valid for the line's date (`pact_expiry.release_expired_bindings`).

    Each attempt first waits for an unfinished load of the sample data (on PostgreSQL:
    demo_sample.wait_for_a_load), so that it reads what the load committed: a run that
    read before the sample was there priced none of it, and was committed after it as
    the newest run. A rollback releases what the wait holds, so each attempt waits again.

    The release runs first, uncommitted: it commits with the run, or not at all. The run
    is computed under the last look; a run that priced a figure withdrawn meanwhile, or one
    a line came to rest outside the validity of, or that read an activity voided meanwhile,
    is discarded whole by compute_co2e's rollback, release included, and both are done again.
    After ATTEMPTS such runs it raises WithdrawnMeanwhile, and nothing has been written. A
    run that wrote a line on an activity erased since it read it (the foreign key's
    IntegrityError) is discarded and done again the same way; if the last attempt meets one
    too, that error is raised. Anything else compute_co2e raises (a ReportingPeriodError)
    reaches the caller as before, with the release uncommitted for the caller to roll back.
    """
    from .calc import compute_co2e
    from .demo_sample import wait_for_a_load
    from .pact_expiry import release_expired_bindings
    for _ in range(ATTEMPTS):
        wait_for_a_load(db, organisation_id)
        release_withdrawn_bindings(db, organisation_id)
        # And lines resting on a footprint not valid for their date (services/pact_expiry).
        release_expired_bindings(db, organisation_id)
        try:
            with _last_look(db, organisation_id):
                return compute_co2e(db, organisation_id, **kwargs)
        except WithdrawnMeanwhile as exc:
            last = exc
        except IntegrityError as exc:
            # An activity the run read was erased (DELETE /activities/{id}) before it wrote
            # the activity's line: the foreign key refused the line, and the request
            # answered 500. compute_co2e rolled the attempt back whole; it is computed again
            # from what is committed now.
            last = exc
    if isinstance(last, IntegrityError):    # the last attempt met one as well
        raise last
    raise WithdrawnMeanwhile(last.withdrawn, last.outside_validity, last.voided)

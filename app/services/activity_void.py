"""An activity entered by mistake is voided: it stays stored and listed, and no run counts it.

Until this there was no way to correct a mistyped quantity once a run had read it. A row
typed 100,000 kWh for 10,000 was in the run's 16,997 kg; DELETE /activities/{id}?reason=
correction answered 200 and only erased its text, because a filed run froze the row; and
with the right row uploaded beside it the next run said 18,697 kg, where 1,700 kg is right.

THE CORRECTION IS TWO STEPS: void the wrong row (POST /activities/{id}/void), upload the
right one. No quantity is edited in place, so every figure a run froze still has the row it
was computed from. The void is stamped on the row (voided_at, void_reason, voided_actor,
voided_actor_user_id), as on a removal or a credit (services/carbon_register.py), and is
final.

ONE PREDICATE. `live()` is what every reader of the inventory AS IT STANDS filters by: a
run's set (calc.activities_in_scope), the screens, the review queue, the mapping passes,
the bulk declarations. Three kinds of reader do not, on purpose. One that joins a FILED
run's lines to their activities by id (SECR energy, lineage, the evidence pack) must still
find the row. One that shows or erases what is stored (the lists, the export, an erasure,
retention) covers a voided row as any other. And a journal keeps what it recorded.

RACES. The void takes the organisation's lock and then the row, as an erasure does
(lifecycle.erase_activity), so an upload, a screen, an erasure or a second void waits for
it. The row's is FOR UPDATE on PostgreSQL: it waits for a mapping decision on the row, and
for a run that has written a line on it, which it can then name. A run that read the row
before the void committed and has not committed itself looks again as it does
(`pact_withdrawal.compute_current`) and is computed again without it.
"""
import json
from typing import Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ActivityFinding, ActivityRecord, CalculationRun, ReportingPeriod
from .declared_again import declared_again

VIEW = ("id", "date", "category", "subcategory", "description", "quantity", "unit", "geo",
        "source_file", "voided_at", "void_reason", "voided_actor", "voided_actor_user_id")

# Ids a query names at a time: under SQLite's oldest variable limit.
_BATCH = 500


def live():
    """SQL over ActivityRecord: the row is part of the inventory as it stands."""
    return ActivityRecord.voided_at.is_(None)


# --- a voided row named by a request ----------------------------------------------------

def refuse_voided(db: Session, organisation_id: int, ids: Iterable[int]) -> None:
    """RegisterRefused (409) if any activity of `ids` is voided, naming each: a mapping or a
    declaration on it would answer 200 and change no run."""
    from .carbon_register import RegisterRefused
    ids, voided = sorted(set(ids)), []
    for i in range(0, len(ids), _BATCH):
        voided += db.scalars(select(ActivityRecord.id).where(
            ActivityRecord.organisation_id == organisation_id,
            ActivityRecord.id.in_(ids[i:i + _BATCH]), ~live()).order_by(ActivityRecord.id))
    if voided:
        db.rollback()               # whatever lock the caller decided under is let go
        raise RegisterRefused(409, (
            f"voided activity: {voided[:50]} — a void is final and no run counts the row, so "
            f"nothing was updated. Upload the right row (POST /activities/upload_csv) and "
            f"use its id"), activity_ids=voided[:50], voided=len(voided))


# --- the void ---------------------------------------------------------------------------

def void_activity(db: Session, organisation_id: int, activity_id: int, *,
                  reason: Optional[str], actor: str, actor_user_id: Optional[int]) -> dict:
    """Void one activity. 404 for an id that is not this organisation's, 400 without a
    reason, 409 for one voided already."""
    from ..database import lock_organisation
    from .calc import _utcnow_iso
    from .carbon_register import RegisterRefused, _final, _view, valid_reason, void_stamp
    from .erasure_record import held_by, may_have_left_out
    from .lifecycle import runs_freezing_activity
    from .tenant_ids import own_row

    def gone():
        return RegisterRefused(404, "activity not found for this organisation")
    if own_row(db, organisation_id, ActivityRecord, activity_id) is None:
        raise gone()
    why = valid_reason(reason, "activity")
    lock_organisation(db, organisation_id)
    row = db.query(ActivityRecord).filter(ActivityRecord.id == activity_id)
    a = row.populate_existing().with_for_update().one_or_none()
    if a is None:                   # erased while this waited
        db.rollback()
        raise gone()
    # Stamped under the lock: a run whose line on this row the lock waited for was computed
    # before this moment, which is how `voided_since` tells the two apart.
    took = row.filter(live()).update(
        void_stamp(ActivityRecord, {}, why, actor, actor_user_id, _utcnow_iso()),
        synchronize_session=False)
    if took != 1:
        db.rollback()
        raise _final("activity", db.get(ActivityRecord, activity_id))
    settled = _settle_findings(db, organisation_id, activity_id)
    db.commit()
    froze, may_have = map(sorted, held_by(runs_freezing_activity(db, activity_id)))
    again = declared_again([a])
    unsure = {"runs_that_may_have_left_it_out": may_have} if may_have else {}
    return {"voided": True, "activity": _view(a, VIEW),
            "runs_that_froze_it": froze, **unsure,
            "findings_superseded": settled,
            "note": ("The row stays stored and listed, voided, and no run counts it from now "
                     "on. Each run that froze it keeps its figures and no longer matches the "
                     "current data, so it reads as stale until it is computed again (POST "
                     "/calculate/run); so does a run that counted the row as unmapped, which "
                     "records no activity and is not listed here. To correct the row, upload "
                     "the right one (POST /activities/upload_csv), in a file of its own: the "
                     "other rows of the file this one came in still count."
                     + (f" Then {again}." if again else "")
                     + (f" Not listed as having frozen it: {may_have_left_out(may_have)}. "
                        f"One that did reads as stale too." if may_have else ""))}


def _settle_findings(db: Session, organisation_id: int, activity_id: int) -> List[int]:
    """Bring the screening register to what the void left, as the next screen would: each
    live finding naming the row is superseded, and kept (ISAE 3410 para 69), when its defect
    went with the row. A negative quantity went on blocking every run until somebody
    screened again. Returns the ids superseded. Uncommitted, under the organisation's lock,
    which a screen takes too.

    A finding on one row goes with it. One on several says something about them together, so
    it goes when fewer than two are left; a group of three copies with two still counted is
    still a duplicate, and is costed over those two."""
    from .screening import _effect_kg
    from .screening_rules import finding_effect
    superseded = []
    for f in db.query(ActivityFinding).filter(
            ActivityFinding.organisation_id == organisation_id,
            ActivityFinding.status != "superseded").order_by(ActivityFinding.id):
        named = json.loads(f.related_activity_ids) if f.related_activity_ids \
            else [f.activity_id]
        if activity_id not in named:
            continue
        left = db.query(ActivityRecord).filter(ActivityRecord.id.in_(named), live()).all()
        if len(left) < min(len(named), 2):
            f.status = "superseded"
            superseded.append(f.id)
            continue
        f.estimated_effect_kg, unquantifiable = finding_effect(
            f.check_code, [_effect_kg(db, a) for a in left])
        f.effect_quantifiable = not unquantifiable
    db.flush()
    return superseded


# --- what a run sees of a void ----------------------------------------------------------

def voided_ids(db: Session, organisation_id: int) -> set:
    """The organisation's voided activities as they are stored now, read past the session."""
    return set(db.scalars(select(ActivityRecord.id).where(
        ActivityRecord.organisation_id == organisation_id, ~live())))


def _period(db: Session, run: CalculationRun) -> Optional[ReportingPeriod]:
    return (db.get(ReportingPeriod, run.reporting_period_id)
            if run.reporting_period_id is not None else None)


def voided_meanwhile(db: Session, organisation_id: int, before: set, run_ids: list) -> list:
    """The activities voided since `before` (`voided_ids`, read before these runs read their
    activities) that a run of `run_ids` covers: each may be in its figures."""
    from .calc import covered_by
    new = voided_ids(db, organisation_id) - before
    if not new:
        return []
    rows = db.query(ActivityRecord).filter(ActivityRecord.organisation_id == organisation_id,
                                           ActivityRecord.id.in_(new)).all()
    runs = db.query(CalculationRun).filter(CalculationRun.id.in_(run_ids)).all()
    return sorted({a.id for run in runs for a in covered_by(rows, _period(db, run))})


def voided_since(db: Session, run: CalculationRun) -> List[ActivityRecord]:
    """The activities `run` covers that were voided after it was computed, in id order."""
    from .calc import covered_by, parse_instant
    computed = parse_instant(run.created_at)
    if computed is None:
        return []
    rows = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == run.organisation_id, ~live()).order_by(
        ActivityRecord.id).all()
    return covered_by([a for a in rows if (parse_instant(a.voided_at) or computed) > computed],
                      _period(db, run))

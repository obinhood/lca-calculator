"""What must be put right before a recomputation says anything else than the run it replaces.

"Fix the excluded activities and recompute" and "resolve unmapped/errored activities" named
no activity and no call, and the recomputation alone repeated the refusal: 500 kWh with no
factor were left out of the new run as they were of the old. Each step here says which rows
stand in the way NOW, not when the run was computed, with a call the API accepts for each,
and is None once nothing does: the recomputation itself is then all that is left
(`run_integrity.recompute_remedy`, whose `first` these are).
"""
from typing import Optional

from sqlalchemy.orm import Session

from .remedies import (_CORRECTED, BIND, BIND_ONE, VOID, VOID_REMOVAL, _first, _rest, named,
                       period_of, steps)

UPLOAD = "POST /activities/upload_csv"
_VOID_AND_UPLOAD = f"void each ({VOID}) and upload the right one ({UPLOAD})"


def _next_scope(db: Session, run) -> tuple:
    """(the period whose dates the run's next computation covers, the activities it covers).
    Over a frozen period with no other open yet, the dates are the frozen one's."""
    from ..models import ReportingPeriod
    from .calc import activities_in_scope
    from .run_integrity import next_period
    period = next_period(db, run) or (
        db.get(ReportingPeriod, run.reporting_period_id)
        if run.reporting_period_id is not None else None)
    return period, activities_in_scope(db, run.organisation_id, period)


def _dates(period) -> tuple:
    from .calc import _parse_iso_date
    return ((_parse_iso_date(period.start_date), _parse_iso_date(period.end_date))
            if period is not None else (None, None))


def _excluded(db: Session, a, period, gwp_set: str):
    """The LineExcluded a run of `period` would leave `a` out for as it is now, or None."""
    from .calc import LineExcluded, coverage_overlap, price_line, pricing_date
    share, covered = coverage_overlap(a, *_dates(period))
    try:
        price_line(db, a, a.quantity * share if a.quantity is not None else None,
                   pricing_date(a, covered)[0], gwp_set, period)
    except LineExcluded as exc:
        return exc
    return None


def _reference(db: Session, a, period) -> tuple:
    from .calc import _parse_iso_date, coverage_overlap, pricing_date
    from .spend import missing_reference
    _share, covered = coverage_overlap(a, *_dates(period))
    day = _parse_iso_date(pricing_date(a, covered)[0])
    return tuple(missing_reference(db, a.unit or "", day.year, a.factor.unit or "",
                                   a.factor.base_year))


def _put_right(fix: str, bucket: str, why: str, ids: str, load: tuple = ()) -> str:
    if bucket == "unmapped":
        return f"for activities {ids}, which have no factor, {BIND}"
    if fix == "factor":
        return f"for activities {ids} ({why}), bind a factor that can price each ({BIND_ONE})"
    if fix == "day":
        return (f"for activities {ids}, which have no day that can be read, state the days each "
                f"covers (POST /activities/coverage_window?activity_ids=&coverage_start="
                f"&coverage_end=), or {_VOID_AND_UPLOAD}")
    if fix == "reference":
        return (f"for activities {ids} ({why}), have the operator load what is not on file "
                f"({', '.join(load)}), or, if the unit is no currency, {_VOID_AND_UPLOAD}")
    other = f", or bind a factor its unit converts to ({BIND_ONE})" if fix == "unit" else ""
    return f"for activities {ids} ({why}), {_VOID_AND_UPLOAD}{other}"


def _of_one_vintage(db: Session, period, acts: list, gwp_set: str) -> Optional[str]:
    """The other GWP set a run of `acts` leaves none of them out under, or None. A catalogue
    published under AR5 alone has no AR6 factor to bind."""
    theirs = {(a.factor.gwp_set or "").upper() for a in acts if a.factor} - {"", gwp_set}
    if len(theirs) != 1:
        return None
    (other,) = theirs
    return None if any(_excluded(db, a, period, other) for a in acts) else other


def left_out(db: Session, run) -> Optional[str]:
    """For a run that left activities out: those its next computation would leave out too."""
    period, acts = _next_scope(db, run)
    groups = {}
    for a in acts:
        exc = _excluded(db, a, period, run.gwp_set)
        if exc is not None:
            # A refusal's first sentence says what is wrong; the rest is a remedy of its own.
            why = (exc.error or "").split(". ")[0]
            load = _reference(db, a, period) if exc.fix == "reference" else ()
            groups.setdefault((exc.fix, exc.bucket, why, load), []).append(a.id)
    if not groups:
        return None
    said = "; ".join(_put_right(fix, bucket, why, named(ids), load) for (
        fix, bucket, why, load), ids in list(groups.items())[:_CORRECTED])
    if any(bucket == "gwp_mismatch" for _, bucket, *_ in groups):
        other = _of_one_vintage(db, period, acts, run.gwp_set)
        said += (f", or compute under the set they are all stated in, gwp_set={other} in place "
                 f"of {run.gwp_set} below" if other else "")
    return said + _rest(max(len(groups) - _CORRECTED, 0), "; ")


def no_data(db: Session, run) -> Optional[str]:
    """For a run over no activity: there is still none for its next computation to cover."""
    period, acts = _next_scope(db, run)
    if acts:
        return None
    return f"upload {'the period' if period else 'the organisation'}'s activity data ({UPLOAD})"


def zeros(db: Session, run) -> Optional[str]:
    """For a run whose every quantity was zero: those that still are, while all are."""
    acts = _next_scope(db, run)[1]
    if any(a.quantity != 0 for a in acts):
        return None
    return steps(no_data(db, run) or f"for activities {named(a.id for a in acts)}, "
                                     f"{_VOID_AND_UPLOAD}")


# --- the removals statement --------------------------------------------------------------

def _removals_next(db: Session, run) -> tuple:
    """(the live removals of the run's own period, those of the period its next computation
    goes to, that period): the same ones while its own is open."""
    from ..models import RemovalRecord
    from .run_integrity import next_period
    there = next_period(db, run)
    q = db.query(RemovalRecord).filter(
        RemovalRecord.organisation_id == run.organisation_id,
        RemovalRecord.voided_at.is_(None)).order_by(RemovalRecord.id)
    if run.reporting_period_id is None:
        return q.all(), q.all(), None
    own, next_ = (q.filter(RemovalRecord.reporting_period_id == p).all()
                  for p in (run.reporting_period_id, there.id if there else None))
    return own, next_ if there is not None else [], there


def removals_again(db: Session, run) -> Optional[str]:
    """A removal is recorded in one period. A frozen period's are in no run of the period
    opened in its place until they are recorded there."""
    own, there, _ = _removals_next(db, run)
    if there or not own:
        return None
    return (f"record its removals {named(r.id for r in own)} again in the new "
            f"period (POST /removals with {period_of(db, run)})")


def removals_in_reach(db: Session, run) -> Optional[str]:
    """For a run whose cut-off, its period's end, left out every removal: a day in the period
    for one at least. No call takes another cut-off, so the days are what is wrong, or the
    period they were recorded in."""
    from ..models import ReportingPeriod
    from .dates import stored_day
    from .entity_withdrawal import void_order
    from .removals import counted_by_as_of
    own, next_, there = _removals_next(db, run)
    if run.reporting_period_id is None or not (next_ or own):
        return None
    end = stored_day((there or db.get(ReportingPeriod, run.reporting_period_id)).end_date)
    if counted_by_as_of(next_, end)[0]:
        return None
    dated = f"(POST /removals with {period_of(db, run)} and an as_of_date up to {end})"
    if not next_:
        return f"record its removals {named(r.id for r in own)} again in the new period {dated}"
    ids, order = void_order(db, run.organisation_id, [r.id for r in next_],
                            others_are="not of this period")
    shown, left = _first(ids)
    return (f"void removals {', '.join(shown)}{_rest(left)} ({VOID_REMOVAL}{order or ''}) and "
            f"record each again with the day it was made {dated}, or in the reporting period "
            f"that day is in")

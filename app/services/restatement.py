"""What a restated year keeps of the filed year it restates.

A frozen reporting period takes no new run, so a filed year is restated in another period
over exactly the same dates (`run_integrity.recompute_call`). Its activities are there, by
their dates. What was recorded against the filed period itself was not.

CREDITS FOLLOW. 18.316 t with 10 t retired against it was 8.316 t short as filed and 18.316 t
short restated, and nothing could be done about it: a retired credit is not retired again and
its serial is not registered twice (409 both). A restatement is the same claim for the same
days, as a recomputation within one period is, so it counts the credits retired for the year
it restates (`restated_periods`, asked by `neutrality.claim_credits`). The other way round it
does not: what is retired for the restatement leaves the filed year's claim as it was filed.
"""
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import CalculationRun, ReportingPeriod
from .run_integrity import _periods_of_its_dates


def restated_periods(db: Session, run) -> list:
    """The ids of the frozen periods the run's own period restates: those of the organisation
    over exactly its dates whose last run came before its own last run.

    The order of the runs says which of two is the restatement, as it does for a
    recomputation (`run_integrity.base_period_recomputation`), and not the order the periods
    were opened in: a filed run is sent to the latest open period of its dates, which may be
    the older of the two. A frozen period has had its last run, so between two filed years the
    answer never changes, and never both ways: no two claims count each other's credits."""
    own = (db.get(ReportingPeriod, run.reporting_period_id)
           if run.reporting_period_id is not None else None)
    frozen = [] if own is None else [p.id for p in _periods_of_its_dates(db, own)
                                     if p.frozen and p.id != own.id]
    if not frozen:
        return []
    last = dict(db.query(CalculationRun.reporting_period_id, func.max(CalculationRun.id)).filter(
        CalculationRun.organisation_id == run.organisation_id,
        CalculationRun.reporting_period_id.in_([own.id, *frozen])).group_by(
        CalculationRun.reporting_period_id).all())
    return [p for p in frozen if last.get(p, 0) < last.get(own.id, run.id)]


def credits_from_restated_periods(db: Session, run, credits: list) -> list:
    """Of the credits a claim over `run` counts, those retired against a run of a period it
    restates: by period, with the runs and the credits, so a reader can find them there."""
    period_of = dict(db.query(CalculationRun.id, CalculationRun.reporting_period_id).filter(
        CalculationRun.id.in_({c.applied_to_run_id for c in credits})).all())
    theirs = {}
    for c in credits:
        if period_of[c.applied_to_run_id] != run.reporting_period_id:
            theirs.setdefault(period_of[c.applied_to_run_id], []).append(c)
    return [{"reporting_period_id": p,
             "run_ids": sorted({c.applied_to_run_id for c in cs}),
             "credit_ids": [c.id for c in cs],
             "quantity_tco2e": round(sum(c.quantity_tco2e for c in cs), 6)}
            for p, cs in sorted(theirs.items())]

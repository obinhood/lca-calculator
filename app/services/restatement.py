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

HOURLY CERTIFICATES FOLLOW, by the same rule (`hourly_inputs._certificates_by_hour`). A day of
2,600 kWh with 100 kWh of certificates retired for it was 3.8462% matched as filed and 0%
restated, and retiring, withdrawing and registering them again were each 409.

REMOVALS ARE CARRIED, by a call and never on their own (services/restated_removals.py).

WHICH YEAR RESTATES WHICH is settled when a year is filed (`freeze`, `restated_periods`), so
nothing done later moves what a filed one answers.
"""
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import CalculationRun, ReportingPeriod
from . import calc
from .run_integrity import _periods_of_its_dates


def freeze(db: Session, period) -> dict:
    """File the period: it takes no new run from now on, and `frozen_at` says since when. A
    second freeze changes nothing, and gives no time to one frozen before times were recorded.

    Which of two filed years restates the other is read from the two times, and must never
    change once both are filed. So the time is taken with the organisation's lock held, which
    puts two freezes in one order, and is later than that of every period filed over the same
    dates, whatever the clock says."""
    from ..database import lock_organisation
    lock_organisation(db, period.organisation_id)
    db.refresh(period)                        # as another freeze may have left it meanwhile
    if not period.frozen:
        now = _instant(calc.utcnow())
        last = max((p.frozen_at for p in _periods_of_its_dates(db, period) if p.frozen_at),
                   default="")
        if now <= last:
            now = _instant(datetime.fromisoformat(last) + timedelta(microseconds=1))
        period.frozen, period.frozen_at = True, now
    db.commit()
    return {"id": period.id, "frozen": True, "frozen_at": period.frozen_at}


def _instant(when: datetime) -> str:
    """One spelling, to the microsecond, so that the order of two as text is that in time."""
    return when.isoformat(timespec="microseconds")


def _filed(db: Session, period) -> list:
    """[(when it was filed, period)] of the frozen periods over the dates of `period`, itself
    among them, the latest first. Those frozen before the time was recorded (`frozen_at` NULL)
    come before any whose time is known, in the order of their last runs, 0 for one with none;
    two of one moment go by id."""
    frozen = [p for p in _periods_of_its_dates(db, period) if p.frozen]
    last = dict(db.query(CalculationRun.reporting_period_id, func.max(CalculationRun.id)).filter(
        CalculationRun.reporting_period_id.in_([p.id for p in frozen])).group_by(
        CalculationRun.reporting_period_id).all()) if frozen else {}
    return sorted((((1, p.frozen_at, p.id) if p.frozen_at else (0, "", last.get(p.id, 0)), p)
                   for p in frozen), key=lambda x: (x[0], x[1].id), reverse=True)


def filed_periods(db: Session, period) -> list:
    """The frozen periods over the dates of `period`, itself among them, the latest filed
    first: what a period opened over them now restates."""
    return [p for _, p in _filed(db, period)]


def restated_periods(db: Session, period_id: Optional[int]) -> list:
    """The ids of the frozen periods that period `period_id` restates, the latest filed first:
    those of its organisation over exactly its dates that were frozen before it was, and all of
    them while it is open.

    So what a filed year answers is settled when it is filed: whatever is frozen later comes
    after it, and it counts nothing of that. Between two frozen before the time was recorded
    the one whose last run is the later restates the other, as was the rule for all: a frozen
    period takes no run, so that never changes either. Where one of the two has no run neither
    does: nothing says which was first."""
    own = db.get(ReportingPeriod, period_id) if period_id is not None else None
    if own is None:
        return []
    filed = _filed(db, own)
    if own.frozen:
        mine = next(when for when, p in filed if p.id == own.id)
        filed = [(when, p) for when, p in filed if when < mine and (own.frozen_at or when[2])]
    return [p.id for _, p in filed]


def counts_there_too(db: Session, held_for: Optional[int], period_id: Optional[int],
                     how: str) -> str:
    """What the refusal to retire again, for period `period_id`, what is retired for period
    `held_for` goes on to say when the first restates the second: that it counts there already,
    `how`. "" otherwise: it does not."""
    if held_for not in restated_periods(db, period_id):
        return ""
    return (f". Reporting period {period_id} restates period {held_for}, which is frozen, so "
            f"{how}: there is nothing to do")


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

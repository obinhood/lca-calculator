"""Whether a comparative's reporting period is the one IMMEDIATELY preceding the current one.

A prior-period comparative (ESRS 1 para 78 for E1-6, the SECR prior-year figures) states
the PRECEDING period beside the current one and publishes the difference as a
year-on-year change. `reports.comparative._pairing_problem` refused a pair that was the
same run, the same period or the wrong way round, and accepted any earlier period: FY24
supplied for an FY26 report computed as "the prior year" with FY25 on file, so a
two-year change was published as one year's. The candidate list built on the same check
offered FY24 and said nothing about FY25 when FY25's run was stale or partial.

A period is ON FILE here when it holds a finished run of the organisation. A period that
was defined but never computed is not counted: whether it holds an inventory is not
known from its definition alone.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun, ReportingPeriod
from .calc import _parse_iso_date
from .run_integrity import FINISHED_STATUSES


def periods_between(db: Session, organisation_id: int, earlier: ReportingPeriod,
                    later: ReportingPeriod) -> list:
    """The organisation's periods on file that lie wholly after `earlier` ends and
    before `later` begins, earliest first. [] when either window cannot be read: their
    order is then `period_comparable`'s answer to give."""
    a_end = _parse_iso_date(earlier.end_date or "")
    b_start = _parse_iso_date(later.start_date or "")
    if a_end is None or b_start is None:
        return []
    rows = (db.query(ReportingPeriod)
            .join(CalculationRun, CalculationRun.reporting_period_id == ReportingPeriod.id)
            .filter(ReportingPeriod.organisation_id == organisation_id,
                    CalculationRun.organisation_id == organisation_id,
                    CalculationRun.status.in_(FINISHED_STATUSES),
                    ReportingPeriod.id.notin_((earlier.id, later.id)))
            .distinct().all())
    out = []
    for p in rows:
        start, end = _parse_iso_date(p.start_date or ""), _parse_iso_date(p.end_date or "")
        if start is not None and end is not None and a_end < start and end < b_start:
            out.append((start, p))
    return [p for _, p in sorted(out, key=lambda x: (x[0], x[1].id))]


def intervening_period_problem(db: Session, organisation_id: int,
                               prior_period: ReportingPeriod,
                               run_period: ReportingPeriod) -> Optional[str]:
    """Why `prior_period` is not the period immediately preceding `run_period`, or None."""
    between = periods_between(db, organisation_id, prior_period, run_period)
    if not between:
        return None
    last = between[-1]
    latest = (db.query(CalculationRun.id)
              .filter(CalculationRun.organisation_id == organisation_id,
                      CalculationRun.reporting_period_id == last.id,
                      CalculationRun.status.in_(FINISHED_STATUSES))
              .order_by(CalculationRun.id.desc()).first())
    names = ", ".join(f"{p.label!r} ({p.start_date}..{p.end_date})" for p in between)
    return (f"the comparative period {prior_period.label!r} ({prior_period.start_date}.."
            f"{prior_period.end_date}) is not the period immediately preceding the "
            f"reporting period {run_period.label!r}: {names} lies between them with a "
            f"completed run on file, so the change would be published as year on year "
            f"while it spans {len(between) + 1} periods. Supply a run of {last.label!r} "
            f"as comparative_run_id (its latest completed run is #{latest[0]})")

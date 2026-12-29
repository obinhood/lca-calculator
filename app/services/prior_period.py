"""Whether the period a run is compared WITH lies before the one it is compared from, and for a
comparative whether it is the one IMMEDIATELY preceding it.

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
from .comparability import run_period
from .run_integrity import FINISHED_STATUSES


def not_earlier(db: Session, earlier: CalculationRun, run: CalculationRun, *, label_a: str,
                label_b: str, measures: str, published: str,
                unchanged: str = "no change") -> Optional[str]:
    """Why `earlier` is not a run of days before those of `run`, or None.

    NOT a re-derivation of any gate in `cross_run_gates`, and deliberately kept out of it:
    that function answers "can these two totals be subtracted?", which is SYMMETRIC — swap
    the arguments and every one of its answers is unchanged. A change over time is
    DIRECTIONAL. Three things can be wrong about a pair that every symmetric gate accepts:

    * The two runs are the same run. The delta is zero, and a zero delta is not "no
      comparative available" — it is a published claim that emissions did not change.
    * The two runs share one reporting period. Same zero, same false claim; their
      difference measures recomputation, not a year.
    * The first is the LATER period, or the two overlap (another period over the same days
      among them). Both totals are right, both windows are the same length, every gate
      passes — and the sign is backwards, so a rise is published as a fall.

    None where the days of either are not known (a run of no period, dates that are not
    ISO): `period_comparable` refuses such a pair, and gives that reason.

    `measures` is what the difference is said to be, `published` how it is taken, and
    `unchanged` how a zero would read.
    """
    if earlier.id == run.id:
        return (f"the {label_a} run and the {label_b} run are the same run "
                f"(#{run.id}) — subtracting a run from itself yields a zero that would "
                f"be published as '{unchanged}'")
    if (earlier.reporting_period_id is not None
            and earlier.reporting_period_id == run.reporting_period_id):
        return (f"the {label_a} run (#{earlier.id}) and the {label_b} run (#{run.id}) are "
                f"scoped to the SAME reporting period "
                f"(id {run.reporting_period_id}) — the two cover one window, not a "
                f"current and a prior one, so their difference measures recomputation "
                f"rather than {measures}")
    p_a, p_b = run_period(db, earlier), run_period(db, run)
    if p_a is None or p_b is None:
        return None
    a_end = _parse_iso_date(p_a.end_date or "")
    b_start = _parse_iso_date(p_b.start_date or "")
    if a_end is None or b_start is None:
        return None
    if a_end >= b_start:
        return (f"the {label_a} period {p_a.label!r} "
                f"({p_a.start_date}..{p_a.end_date}) does not end before the "
                f"{label_b} period {p_b.label!r} "
                f"({p_b.start_date}..{p_b.end_date}) begins — it is not a PRIOR "
                f"period. The change is published as {published}, so a "
                f"later or overlapping period reports a rise as a fall, with both "
                f"totals correct and every comparability gate passed")
    return None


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

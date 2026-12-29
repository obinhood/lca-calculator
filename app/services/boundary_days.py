"""On which days of a run's reporting period an entity was inside the boundary.

effective_from and effective_to say when an entity is inside, both days included, open where
not stated. A run froze them for every entity declared, so a subsidiary bought in June 2026 is
in the rows of the 2025 run: listed, holding nothing, and no part of 2025. Three rules turn on
that, and each used to read the days as so much text:

- what is ASKED of a run's entities. Nothing of one inside on no day, unless the run counted
  lines of it (`outside`);
- whether the boundary was EDITED since a run froze it (`as_declared`): a day that moves
  outside the run's period changes nothing the run states;
- whether two runs are of ONE boundary (`compare`): the same declared days put a plant sold on
  31 December in the first year and not in the next, and its emissions with it.

A run of no period has no days to hold an entity to: there the days compare as declared.
"""
from typing import Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

THROUGHOUT = (None, None)


def facts(e) -> tuple:
    """What decides an entity's share and its accounting group, less its days."""
    return (e.accounting_category, e.equity_share_pct, e.financial_control,
            e.joint_financial_control, e.operational_control,
            e.in_consolidated_accounting_group)


def period_days(db: Session, run) -> tuple:
    """The first and the last day of the run's period; (None, None) for a run of none."""
    from ..models import ReportingPeriod
    from .calc import _parse_iso_date
    p = (db.get(ReportingPeriod, run.reporting_period_id)
         if run.reporting_period_id is not None else None)
    return ((None, None) if p is None
            else (_parse_iso_date(p.start_date), _parse_iso_date(p.end_date)))


def days_inside(e, start, end) -> Optional[tuple]:
    """(first, last) day `e` is inside between `start` and `end`, each None where it does not
    cut them short, so THROUGHOUT is inside on all of them. None: on no day."""
    # The parser a declaration is checked with: it takes 20260601 too, and keeps it so.
    from .calc import _parse_iso_date
    first, last = _parse_iso_date(e.effective_from), _parse_iso_date(e.effective_to)
    if (first and end and first > end) or (last and start and last < start):
        return None
    return (None if first and start and first <= start else first,
            None if last and end and last >= end else last)


def frozen_entities(db: Session, run) -> list:
    """The rows a run froze, less the organisation's own."""
    from ..models import RunEntityBoundary
    return db.query(RunEntityBoundary).filter(
        RunEntityBoundary.run_id == run.id,
        RunEntityBoundary.entity_key != "self").order_by(RunEntityBoundary.id).all()


def outside(db: Session, run, rows: Iterable) -> list:
    """Those of a run's frozen `rows` that were inside on no day of its period."""
    start, end = period_days(db, run)
    return [r for r in rows if r.entity_key != "self" and days_inside(r, start, end) is None]


def counted_outside(rows: list) -> str:
    return (f"entities {sorted(r.entity_name for r in rows)} were inside the boundary on no "
            f"day of the reporting period, and {sum(r.line_count for r in rows)} line(s) of "
            f"theirs are counted in this run")


def for_part_of(db: Session, run, rows: Iterable) -> List[str]:
    """A blocker for each of `rows` inside for only part of the run's period."""
    start, end = period_days(db, run)
    if start is None and end is None:
        return []
    return [f"entity {r.entity_name} was inside the boundary for only part of the reporting "
            f"period — the engine does not time-slice a share within a period; split the "
            f"reporting period" for r in rows if days_inside(r, start, end) != THROUGHOUT]


def as_declared(db: Session, run, live: Iterable) -> bool:
    """Whether the entities declared now (`live`) are, over the run's period, the ones it
    froze. One inside on no day of it is left out, unless the run counted lines of it."""
    start, end = period_days(db, run)
    rows = [r for r in frozen_entities(db, run) if r.entity_id is not None]
    counted = {r.entity_id for r in rows if r.line_count}

    def over(entities, name):
        found = {getattr(e, name): (facts(e), days_inside(e, start, end)) for e in entities}
        return {i: v for i, v in found.items() if v[1] is not None or i in counted}
    return over(rows, "entity_id") == over(live, "id")


def _counts(row) -> bool:
    return row is not None and row.line_count > 0 and row.share_factor > 0


def compare(db: Session, run_a, run_b) -> Tuple[bool, List[str]]:
    """How the entities of two runs differ: (one was restated, or is missing from a run that
    computing again would put it in; the names of those that JOINED OR LEFT between the two).

    The second is what computing again cannot clear: the entity was inside for more of one
    period than of the other, and one of the runs counted it. One that neither counted moves
    no total. An entity counted outside its days is in that total, so there it is inside."""
    a, b = ({r.entity_key: r for r in frozen_entities(db, run)} for run in (run_a, run_b))
    if run_a.reporting_period_id is None or run_b.reporting_period_id is None:
        def declared(rows):
            return {k: (facts(r), r.effective_from, r.effective_to) for k, r in rows.items()}
        return declared(a) != declared(b), []
    span_a, span_b = period_days(db, run_a), period_days(db, run_b)
    restated, moved = False, set()
    for key in {**a, **b}:
        x, y = a.get(key), b.get(key)
        # A run computed before the entity was declared would find it on the days it has now.
        in_a, in_b = (THROUGHOUT if mine is not None and mine.line_count and days is None
                      else days for mine, days in ((x, days_inside(x or y, *span_a)),
                                                   (y, days_inside(y or x, *span_b))))
        if in_a != in_b:
            if _counts(x) or _counts(y):
                moved.add((x or y).entity_name)
        elif in_a is not None and (x is None or y is None or facts(x) != facts(y)):
            restated = True
    return restated, sorted(moved)

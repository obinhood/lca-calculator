"""On which days of a run's reporting period an entity was inside the boundary.

effective_from and effective_to say when an entity is inside, both days included, open where
not stated. A run froze them for every entity declared, so a subsidiary bought in June 2026 is
in the rows of the 2025 run: listed, holding nothing, and no part of 2025. Three rules turn on
that, and each used to read the days as so much text:

- what is ASKED of a run's entities. Nothing of one inside on no day, unless the run counted
  something of it all the same (`counted_outside`), which no claim may rest on (`refusal`);
- whether the boundary was EDITED since a run froze it (`as_declared`): a day that moves
  outside the run's period changes nothing the run states;
- whether two runs are of ONE boundary (`compare`): the same declared days put a plant sold on
  31 December in the first year and not in the next, and its emissions with it.

A run of no period has no days to hold an entity to: there the days compare as declared.
"""
from typing import Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

THROUGHOUT = (None, None)
#: What a run holds of an entity it counted though it was inside on no day of the period:
#: neither a part of the period nor nothing.
COUNTED = ("counted outside its days",)
DAYS_CHECK = "entities_counted_on_their_days"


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


def _removals(db: Session, run) -> dict:
    """entity id -> how many removal records of its the run counted, as it froze them. A
    removal is no line, and an entity's share weights it as it does a line."""
    from ..models import RunRemovalLine
    from .frozen import parse_detail
    held = [(parse_detail(d).get("consolidation") or {}).get("entity_id") for (d,) in
            db.query(RunRemovalLine.details).filter(RunRemovalLine.run_id == run.id)]
    return {i: held.count(i) for i in set(held) - {None}}


def counted_outside(db: Session, run, rows: Iterable) -> list:
    """Those of `outside` the run counted lines or removals of all the same."""
    apart = outside(db, run, rows)
    removals = _removals(db, run) if apart else {}
    return [r for r in apart if r.line_count or r.entity_id in removals]


def says(db: Session, run, rows: list) -> str:
    """What `counted_outside` found, in words that only what the run froze decides."""
    removals = _removals(db, run)
    held = ((sum(r.line_count for r in rows), "line(s)"),
            (sum(removals.get(r.entity_id, 0) for r in rows), "removal record(s)"))
    return (f"entities {sorted(r.entity_name for r in rows)} were inside the boundary on no "
            f"day of the reporting period, and {' and '.join(f'{n} {w}' for n, w in held if n)}"
            f" of theirs are counted in this run")


def refusal(db: Session, run) -> Optional[str]:
    """Why no claim may rest on a run that counted an entity outside its days, with the calls
    that clear it, or None. One late bill made a plant sold the year before "inside" the
    year, and the sale a cut of a third, on target."""
    rows = counted_outside(db, run, frozen_entities(db, run))
    if not rows:
        return None
    from .boundary import _boundary_gate
    from .remedies import Recompute, place_in_time
    return says(db, run, rows) + ". " + Recompute(db, run, _boundary_gate)(
        "outside", place_in_time(db, run, [r.entity_id for r in rows]))


def readiness_check(db: Session, run) -> tuple:
    """`refusal` as a check of the readiness list: (name, passed, criterion, detail). The
    detail is what the run froze, since the evidence pack stamps it."""
    rows = counted_outside(db, run, frozen_entities(db, run))
    return (DAYS_CHECK, not rows,
            "GHG Protocol Ch. 3 — nothing is counted of an entity in a period it was no part of",
            (f"{says(db, run, rows)}: correct their days (POST /entities/{{entity_id}}/correct) "
             f"or void what was counted (POST /activities/{{activity_id}}/void, POST "
             f"/removals/{{removal_id}}/void), and compute the run again"
             ) if rows else "none counted outside its days")


def for_part_of(db: Session, run, rows: Iterable) -> List[str]:
    """A blocker for each of `rows` inside for only part of the run's period. A side the
    period leaves open is cut short by no day: it states no first day to have missed."""
    start, end = period_days(db, run)

    def cut(first, last):
        return (start and first) or (end and last)
    return [f"entity {r.entity_name} was inside the boundary for only part of the reporting "
            f"period — the engine does not time-slice a share within a period; split the "
            f"reporting period" for r in rows if cut(*days_inside(r, start, end))]


def as_declared(db: Session, run, live: Iterable) -> bool:
    """Whether the entities declared now (`live`) are, over the run's period, the ones it
    froze. One inside on no day of it is left out, unless the run counted something of it."""
    start, end = period_days(db, run)
    rows = [r for r in frozen_entities(db, run) if r.entity_id is not None]
    counted = {r.entity_id for r in counted_outside(db, run, rows)}

    def over(entities, name):
        found = {getattr(e, name): (facts(e), days_inside(e, start, end)) for e in entities}
        return {i: v for i, v in found.items() if v[1] is not None or i in counted}
    return over(rows, "entity_id") == over(live, "id")


def _counts(row) -> bool:
    return row is not None and row.line_count > 0 and row.share_factor > 0


def compare(db: Session, run_a, run_b) -> Tuple[bool, List[str]]:
    """How the entities of two runs differ: (one was restated, or is missing from a run that
    computing again would put it in; the names of those that JOINED OR LEFT between the two).

    The second is what computing again cannot clear: on the days the LATER run froze, the
    entity was still inside for more of one period than of the other, and one of the runs
    counted it. Where those days are the same in both, the earlier run is only behind. One
    that neither counted moves no total."""
    a, b = ({r.entity_key: r for r in frozen_entities(db, run)} for run in (run_a, run_b))
    if run_a.reporting_period_id is None or run_b.reporting_period_id is None:
        def declared(rows):
            return {k: (facts(r), r.effective_from, r.effective_to) for k, r in rows.items()}
        return declared(a) != declared(b), []
    span_a, span_b = period_days(db, run_a), period_days(db, run_b)
    restated, moved = False, set()
    for key in {**a, **b}:
        x, y = a.get(key), b.get(key)

        def held(on_a, on_b) -> tuple:
            """(what run A holds, what run B holds, whether that is the same)"""
            one, other = (COUNTED if days is None and mine is not None and mine.line_count
                          else days for mine, days in ((x, days_inside(on_a, *span_a)),
                                                       (y, days_inside(on_b, *span_b))))
            # The same part of two overlapping years is more of the one than of the other.
            return one, other, one == other and (
                span_a == span_b or one in (None, THROUGHOUT, COUNTED))
        # A run computed before the entity was declared would find it on the days it has now.
        in_a, in_b, same = held(x or y, y or x)
        last = y if run_b.id > run_a.id else x              # None: withdrawn between the two
        if not same and (_counts(x) or _counts(y)):
            if last is None or span_a == span_b or held(last, last)[2]:
                restated = True
            else:
                moved.add((x or y).entity_name)
        # Moved or not, a run is behind that holds it otherwise than the later one states it.
        restated = restated or any(
            days is not None and (row is None or last is None or facts(row) != facts(last))
            for row, days in ((x, in_a), (y, in_b)))
    return restated, sorted(moved)

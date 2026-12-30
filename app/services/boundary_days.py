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

A company bought in July is part of half the year. Its share is one figure for the period, so
what is counted of it has to be of the days it was inside: a run freezes how much is not
(`off_days`), and that is refused, not the year. A run computed before it was asked says so.

A run of no period has no days to compare: there two boundaries compare as declared. What it
counts is asked about all the same, as past the side of a period that is left open: it reaches
back, or on, to days an entity bought or sold since was not inside.
"""
from typing import Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

THROUGHOUT = (None, None)
#: What a run holds of an entity it counted though it was inside on no day of the period:
#: neither a part of the period nor nothing.
COUNTED = ("counted outside its days",)
DAYS_CHECK = "entities_counted_on_their_days"
NOT_ASKED = ("the run was computed before it was asked whether all it counts of such an entity "
             "falls on the days the entity was inside")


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


def cut_short(e, start, end) -> Optional[tuple]:
    """`days_inside` of one that was not inside on every day a run of the period may count;
    None for any other. A side left open holds every day, so any day declared there cuts it."""
    days = days_inside(e, start, end)
    return days if days and any(days) else None


def _missed(e, start, end) -> bool:
    """Whether it was outside on a day the period STATES: on a side left open none is, and a
    run says nothing of the one that all it counts is of the right days."""
    first, last = cut_short(e, start, end) or THROUGHOUT
    return bool((start and first) or (end and last))


def consumed(a) -> tuple:
    """(first, last) day the activity `a` was consumed on: its window, or else its date. What
    of a window lies past an end of the period is not counted, and need not be cut off here:
    an entity cut short on that side was not inside on the period's own first, or last, day."""
    from .calc import _parse_iso_date, window_declared
    return tuple(map(_parse_iso_date, (a.coverage_start, a.coverage_end) if window_declared(a)
                     else (a.date, a.date)))


def off_days(e, span: tuple, start, end) -> Optional[bool]:
    """Whether what is counted over `span` (first, last day) is, in whole or part, of days
    `e` was not inside; None where that is not asked, of one inside throughout or on no day. A
    day nobody stated is not shown to be one of its days."""
    days = cut_short(e, start, end) if e is not None else None
    if days is None:
        return None
    (first, last), (one, other) = days, span
    return (one is None or other is None or bool(first and one < first)
            or bool(last and other > last))


def says(db: Session, run, rows: list) -> str:
    """What `counted_outside` found, in words that only what the run froze decides."""
    removals = _removals(db, run)
    held = ((sum(r.line_count for r in rows), "line(s)"),
            (sum(removals.get(r.entity_id, 0) for r in rows), "removal record(s)"))
    return (f"entities {sorted(r.entity_name for r in rows)} were inside the boundary on no "
            f"day of the reporting period, and {' and '.join(f'{n} {w}' for n, w in held if n)}"
            f" of theirs are counted in this run")


def _part(run_days: tuple, rows: list) -> str:
    """The entities of `rows` and the days each was inside for."""
    whole = "the reporting period" if any(run_days) else "the time the run covers"

    def of(r):
        first, last = cut_short(r, *run_days)
        return " ".join([r.entity_name, *([f"from {first}"] if first else []),
                         *([f"to {last}"] if last else [])])
    return (f"entities {sorted(r.entity_name for r in rows)} were inside the boundary for only "
            f"part of {whole} ({', '.join(sorted(map(of, rows)))})")


def refusals(db: Session, run, rows: Iterable) -> List[tuple]:
    """(key, what is wrong, the ending it was filed with, the rows it is about) for what a run
    counts of its frozen `rows` that is not shown to be of the days they were inside."""
    rows = list(rows)
    days, counted = period_days(db, run), counted_outside(db, run, rows)
    part = [r for r in rows if r.entity_key != "self" and cut_short(r, *days)]
    out = [("outside", says(db, run, counted), "", counted)] if counted else []
    # Filed one by one, and refused over the whole year, until a run froze `off_days_count`.
    out += [("part", f"entity {r.entity_name} was inside the boundary for only part of the "
                     f"reporting period", " — the engine does not time-slice a share within a "
                     "period; split the reporting period", [r])
            for r in part if r.off_days_count is None and _missed(r, *days)]
    if off := [r for r in part if r.off_days_count]:
        out.append(("part", f"{_part(days, off)}, and {sum(r.off_days_count for r in off)} of "
                            f"the activities and removals counted of theirs fall on other "
                            f"days, or state none", "", off))
    return out


def remedy(db: Session, run, again, key: str, rows: list) -> str:
    """The calls that clear one of `refusals`; `again` is the gate's `remedies.Recompute`."""
    from .remedies import place_in_time
    clear = again(key, place_in_time(db, run, [r.entity_id for r in rows]))
    return (f"{NOT_ASKED[0].upper()}{NOT_ASKED[1:]}. {clear}"
            if key == "part" and rows[0].off_days_count is None else clear)


def unplaced(db: Session, run) -> List[tuple]:
    """What a claim over the run's total would rest on: `refusals`, less those about an entity
    that moves no total, having nothing counted of it or a share of 0, and with every one that
    was not asked about, which a filed disclosure is silent on where the period is open."""
    rows, days = [r for r in frozen_entities(db, run) if r.share_factor], period_days(db, run)
    unasked = [r for r in rows if r.off_days_count is None and cut_short(r, *days)]
    removals = _removals(db, run) if unasked else {}
    unasked = [r for r in unasked if r.line_count or r.entity_id in removals]
    return ([f for f in refusals(db, run, rows)
             if f[0] != "part" or f[3][0].off_days_count is not None]
            + ([("part", _part(days, unasked), "", unasked)] if unasked else []))


def unsaid(db: Session, run, blockers: Iterable[str]) -> List[str]:
    """Those of its boundary gate's served `blockers` that a refused claim over the run does
    not state already, once for all the entities it is about."""
    stated = {r.id for _, _, _, rows in unplaced(db, run) for r in rows}
    twice = tuple(text for _, text, _, rows in refusals(db, run, frozen_entities(db, run))
                  if stated.issuperset(r.id for r in rows))
    return [b for b in blockers if not b.startswith(twice)]


def refusal(db: Session, run) -> Optional[str]:
    """Why no claim may rest on a run that counted an entity outside its days, with the calls
    that clear it, or None. One late bill made a plant sold the year before "inside" the
    year, and the sale a cut of a third, on target."""
    from .boundary import _boundary_gate
    from .remedies import Recompute
    again = Recompute(db, run, _boundary_gate)
    return "; ".join(f"{text}. {remedy(db, run, again, key, rows)}"
                     for key, text, _, rows in unplaced(db, run)) or None


def on_part(db: Session, run, rows: Iterable) -> List[str]:
    """What a run says of an entity inside for part of its period, and counted on those days."""
    days = period_days(db, run)
    held = [r for r in rows if r.off_days_count == 0 and _missed(r, *days)]
    removals = _removals(db, run) if held else {}
    return [f"{_part(days, [r])}: all that is counted of it falls on those days, by the days "
            f"it covers, or by its date where it states none"
            for r in held if r.line_count or r.entity_id in removals]


_ON_THEIR_DAYS = ("GHG Protocol Ch. 3 — nothing is counted of an entity in a period it was no "
                  "part of")


def readiness_check(db: Session, run, *, as_computed: bool = False) -> tuple:
    """`refusal` as a check of the readiness list: (name, passed, criterion, detail).
    `as_computed`: the detail in the words the evidence pack stamps, over what the run froze,
    which name no call; a run that was not asked is failed for that, which its stamp leaves out
    (evidence_pack._as_computed)."""
    found = unplaced(db, run)
    if found and not as_computed:
        return (DAYS_CHECK, False, _ON_THEIR_DAYS, refusal(db, run))
    asked = [text for key, text, _, rows in found
             if key != "part" or rows[0].off_days_count is not None]
    return (DAYS_CHECK, not found,
            _ON_THEIR_DAYS,
            (f"{'; '.join(asked)}: correct their days (POST /entities/{{entity_id}}/correct) "
             f"or void what was counted (POST /activities/{{activity_id}}/void, POST "
             f"/removals/{{removal_id}}/void), and compute the run again"
             ) if asked else f"{found[0][1]}, and {NOT_ASKED}: compute it again" if found
            else "none counted outside its days")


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


def joined_or_left(db: Session, run_a, run_b, *, label_a: str, label_b: str) -> Tuple[str, str]:
    """(who `compare` found to have moved, the way out where they did not, but the days stated
    for them are mistyped), each as words. A plant held throughout and told to have left at the
    end of the first year was answered "Computing either run again does not change that", beside
    the refusal of the run itself to correct the day and compute it again, which cleared both.
    Both are computed under the set of the second, the run the report is of (`pair_remedies`)."""
    from .remedies import correct_days
    from .run_calls import recompute_call, set_of
    from .scope2_steps import priced_at_a_rate, stated_again

    def again(run, label: str) -> str:
        first = stated_again(db, run, set_of(run_b), priced_at_a_rate(db, run))
        return (f"{first}, then " if first else "") + recompute_call(
            db, run, what=f"{label} run", gwp_set=set_of(run_b))
    who = compare(db, run_a, run_b)[1]
    days = correct_days(i for _, i in who if i is not None)
    return (f"entities {[name for name, _ in who]} joined or left the organisational boundary",
            f"If they are wrong, correct them {days}, "
            f"{again(run_a, label_a)}, and {again(run_b, label_b)}")


def compare(db: Session, run_a, run_b) -> Tuple[bool, List[tuple]]:
    """How the entities of two runs differ: (one was restated, or is missing from a run that
    computing again would put it in; (name, id) of those that JOINED OR LEFT between the two).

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
                moved.add(((x or y).entity_name, (x or y).entity_id))
        # Moved or not, a run is behind that holds it otherwise than the later one states it.
        restated = restated or any(
            days is not None and (row is None or last is None or facts(row) != facts(last))
            for row, days in ((x, in_a), (y, in_b)))
    return restated, sorted(moved, key=lambda who: (who[0], who[1] or 0))

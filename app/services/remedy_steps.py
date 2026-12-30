"""What must be put right before a recomputation says anything else than the run it replaces.

"Fix the excluded activities and recompute" and "resolve unmapped/errored activities" named
no activity and no call, and the recomputation alone repeated the refusal: 500 kWh with no
factor were left out of the new run as they were of the old. Each step here says which rows
stand in the way NOW, not when the run was computed, with a call the API accepts for each,
and is None once nothing does: the recomputation itself is then all that is left
(`run_integrity.recompute_remedy`, whose `first` these are).
"""
from typing import Optional
from urllib.parse import quote

from sqlalchemy import exists, func, or_
from sqlalchemy.orm import Session

from .declared_again import BIND_ONE, UPLOAD, void_and_upload
from .remedies import (_CORRECTED, BIND, VOID_REMOVAL, Recompute, _counted, _first, _rest,
                       named, period_end, period_of, steps)
from .run_calls import next_dates, next_period, own_cut_off, set_of

# Rows a text reads: until it has this many to name, more than the ids one call carries; no
# more than this once it has any; and in any case no more than this. A page of the app waits
# for it: over 20,000 activities, a tenth of them left out, pricing all of them took GET
# /results/summary from 2.2 to 3.7 s.
_ENOUGH, _LOOKED_AT, _AT_MOST = 1000, 5000, 20_000


def _next_scope(db: Session, run, *where) -> tuple:
    """(the period whose dates the run's next computation covers, what decides the price of
    each activity it covers)."""
    from ..models import ActivityRecord as A
    from .calc import activities_in_scope
    period = next_dates(db, run)
    return period, activities_in_scope(db, run.organisation_id, period, where=where, read=(
        A.id, A.factor_id, A.quantity, A.scope, A.category, A.geo, A.date, A.coverage_start,
        A.coverage_end))


def _live(db: Session, ids) -> list:
    """Those of the activities `ids`, 500 at most, that are not voided, as they are stored now."""
    from ..models import ActivityRecord
    from .activity_void import live
    return db.query(ActivityRecord).filter(
        ActivityRecord.id.in_(ids), live()).order_by(ActivityRecord.id).all()


def _still(db: Session, run, ids, asked) -> tuple:
    """([(activity, what `asked` says of it)] for those of the activities `ids` it says
    anything of, how many of `ids` were not looked at). Of those the next computation of `run`
    covers: a row it froze a line for and that was given the days of another year since was
    named to be voided, and that took it out of the other year."""
    from .calc import covered_by
    ids, found, looked, period = list(ids), [], 0, next_dates(db, run)
    while (looked < len(ids) and len(found) < _ENOUGH
           and looked < (_LOOKED_AT if found else _AT_MOST)):
        part = ids[looked:looked + 500]     # under SQLite's oldest variable limit
        found += [(a, says) for a in covered_by(_live(db, part), period) if (says := asked(a))]
        looked += len(part)
    return found, len(ids) - looked


def _found(db: Session, run, ids, asked) -> tuple:
    """(those of the activities `ids` that `asked` is true of and one text names, the words
    that name them); ([], None) for none."""
    found, unread = _still(db, run, sorted(set(ids)), asked)
    rows = [a for a, _ in found]
    return (rows[:len(_first(a.id for a in rows)[0])],
            named((a.id for a in rows), unread) if rows else None)


def _named(db: Session, run, ids, asked) -> Optional[str]:
    return _found(db, run, ids, asked)[1]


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


def _put_right(fix: str, bucket: str, why: str, rows: list, load: tuple = (),
               ids: Optional[str] = None) -> str:
    """`ids`: the words that name `rows`, where there are more than one text names."""
    ids = ids or named(a.id for a in rows)
    rows = rows[:len(_first(a.id for a in rows)[0])]
    if bucket == "unmapped":
        return f"for activities {ids}, which have no factor, {BIND}"
    if fix == "factor":
        return f"for activities {ids} ({why}), bind a factor that can price each ({BIND_ONE})"
    if fix == "day":
        return (f"for activities {ids}, which have no day that can be read, state the days each "
                f"covers (POST /activities/coverage_window?activity_ids=&coverage_start="
                f"&coverage_end=), or {void_and_upload(rows)}")
    if fix == "reference":
        return (f"for activities {ids} ({why}), have the operator load what is not on file "
                f"({', '.join(load)}), or, if the unit is no currency, {void_and_upload(rows)}")
    other = f"bind a factor its unit converts to ({BIND_ONE}), or " if fix == "unit" else ""
    return f"for activities {ids} ({why}), {other}{void_and_upload(rows)}"


def _of_one_vintage(db: Session, run, period, refused: list) -> Optional[str]:
    """The other GWP set a run leaves none of its activities out under, or None. A catalogue
    published under AR5 alone has no AR6 factor to bind. Asked of the rows found refused, and
    of one row for each factor of the others: a set is a fact of the factor."""
    theirs = {(a.factor.gwp_set or "").upper() for a, exc in refused
              if exc.bucket == "gwp_mismatch"}
    if len(theirs) != 1:
        return None
    (other,) = theirs
    each = {r.factor_id: r.id for r in _next_scope(db, run)[1]}

    def left(a):
        return _excluded(db, a, period, other)
    return None if (any(left(a) for a, _ in refused)
                    or _still(db, run, sorted(each.values()), left)[0]) else other


def _refused(db: Session, run) -> tuple:
    """(the period, [(activity, why the run's next computation leaves it out)], how many more
    were not looked at). Of the activities it priced no line for: those it left out, and those
    recorded since. One it priced, put wrong since, is named by the run that leaves it out, as
    is one past `_AT_MOST` that were all put right: those with no factor, the likeliest to be
    left out, are looked at first."""
    from ..models import ActivityRecord, EmissionLineItem
    period, rows = _next_scope(db, run, ~exists().where(
        EmissionLineItem.run_id == run.id, EmissionLineItem.activity_id == ActivityRecord.id))
    rows.sort(key=lambda r: r.factor_id is not None)
    return (period, *_still(db, run, [r.id for r in rows],
                            lambda a: _excluded(db, a, period, set_of(run))))


def left_out(db: Session, run) -> Optional[str]:
    """For a run that left activities out: those its next computation would leave out too."""
    period, refused, more = _refused(db, run)
    groups = {}
    for a, exc in refused:
        # A refusal's first sentence says what is wrong; the rest is a remedy of its own.
        why = (exc.error or "").split(". ")[0]
        load = _reference(db, a, period) if exc.fix == "reference" else ()
        groups.setdefault((exc.fix, exc.bucket, why, load), []).append(a)
    if not groups:
        return None
    each = list(groups.items())
    said = "; ".join(_put_right(fix, bucket, why, rows, load)
                     for (fix, bucket, why, load), rows in each[:_CORRECTED])
    other = _of_one_vintage(db, run, period, refused)
    if other:
        from .scope2_steps import priced_pairs, stated_again
        lost = stated_again(db, run, other, priced_pairs(_next_scope(db, run)[1], period))
        said += (f", or compute under the set they are all stated in, gwp_set={other} in place "
                 f"of {set_of(run)} below" + (
                     f", once what is stated under {set_of(run)} alone is stated under it too: "
                     f"{lost}" if lost else ""))
    return said + _rest(sum(len(rows) for _, rows in each[_CORRECTED:]), "; ", more)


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
    rows = _counted(db, map(int, _first(a.id for a in acts)[0]), whole=True)
    return steps(no_data(db, run) or f"for activities {named(a.id for a in acts)}, "
                                     f"{void_and_upload(rows)}")


# --- the removals statement --------------------------------------------------------------

def out_of_reach(db: Session, period) -> tuple:
    """(the live removals recorded in `period` that no run of it counts, that period's last day):
    each is dated after it, or on no day that can be read."""
    from ..models import RemovalRecord
    from .calc import _parse_iso_date
    from .dates import stored_day
    from .removals import counted_by_as_of
    end = stored_day(period.end_date) if period is not None else None
    if _parse_iso_date(end) is None:
        return [], end
    records = db.query(RemovalRecord).filter(
        RemovalRecord.reporting_period_id == period.id,
        RemovalRecord.voided_at.is_(None)).order_by(RemovalRecord.id).all()
    counted = {r.id for r in counted_by_as_of(records, end)[0]}
    return [r for r in records if r.id not in counted], end


def removals_in_reach(db: Session, run) -> Optional[str]:
    """The removals of the period the run's next computation goes to that it will not count
    (`out_of_reach`). No call takes another cut-off, so the days are what is
    wrong, or the period they were recorded in. Each is named until it is put right: with 5 t
    and 7 t dated after the period, and the 7 t recorded again, nothing was said of the 5 t, and
    a statement of 7,000 kg was ready. The entity each is of is named: 10 t of a 40 % venture
    recorded again without it are all the organisation's own. What a period opened in place of a frozen one still lacks
    is asked for with the computation (`restated_removals.carry_steps`)."""
    from .entity_withdrawal import void_order
    there = next_period(db, run) if run.reporting_period_id is not None else None
    late, end = out_of_reach(db, there)
    if not late:
        return None
    ids, order = void_order(db, run.organisation_id, [r.id for r in late],
                            others_are="not of this period")
    shown, left = _first(ids)
    entities = {}
    for r in late:
        if str(r.id) in shown and r.entity_id is not None:
            entities.setdefault(r.entity_id, []).append(r.id)
    whose = "; ".join(f"entity_id={e} for {named(of)}" for e, of in sorted(entities.items()))
    return (f"void removals {', '.join(shown)}{_rest(left)} ({VOID_REMOVAL}{order or ''}) and "
            f"record each again with the day it was made and all else it states (POST /removals "
            f"with {period_of(db, run)} and an as_of_date up to {end}"
            f"{', and ' * bool(whose)}{whose}), or in the reporting period that day is in")


# --- the market-based Scope 2 figure ------------------------------------------------------

def another_category(db: Session, run, categories: dict) -> Optional[str]:
    """For the run's rows of `categories` that nothing says carry energy or none."""
    from .energy_carriers import carries_energy
    rows, ids = _found(db, run, _lines(db, run, "location"), lambda a: (
        a.category in categories and carries_energy(a.category, a.unit) is None))
    how = ", under a category this build classifies"
    return f"for activities {ids}, {void_and_upload(rows, how=how)}" if rows else None


def _holds(key: str, value: str = ""):
    """The lines whose stored details have `key`, at `value` as JSON writes it. A run of
    20,000 lines takes 0.4 s to parse, and one report can ask this for each of its texts."""
    from ..models import EmissionLineItem
    return func.coalesce(EmissionLineItem.details, "").contains(
        f'"{key}": {value}', autoescape=True)


def _lines(db: Session, run, method: str, *where) -> list:
    """The activities whose `method` line in `run` is one of `where`."""
    from ..models import EmissionLineItem
    return [aid for (aid,) in db.query(EmissionLineItem.activity_id).filter(
        EmissionLineItem.run_id == run.id, EmissionLineItem.method == method, *where)]


def _market_lines(db: Session, run, *where) -> list:
    """[(activity id, what its market-based line froze)]"""
    from ..models import EmissionLineItem
    from .frozen import parse_detail
    return [(aid, parse_detail(d)) for aid, d in db.query(
        EmissionLineItem.activity_id, EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run.id, EmissionLineItem.method == "market", *where)]


# --- the Scope 3 screen -------------------------------------------------------------------

def screen(db: Session, run) -> Optional[str]:
    """Those of the fifteen categories the screen of the run's next period decides nothing on
    still. A period not opened yet has none: the computation asks for all of it."""
    from ..models import Scope3CategoryDeclaration as Declared
    from .ghgp import CATEGORIES, PASSING_STATUSES
    period = next_period(db, run)
    if period is None:
        return None
    decided = {c for c, status in db.query(Declared.category, Declared.status).filter(
        Declared.organisation_id == run.organisation_id,
        Declared.reporting_period_id == period.id) if status in PASSING_STATUSES}
    left = [c for c in CATEGORIES if c not in decided]
    if not left:
        return None
    return (f"declare each of categories {named(left)}: included, once its activities are "
            f"uploaded, or not_applicable or not_material, with its justification (POST "
            f"/scope3/declarations?reporting_period_id={period.id}&category=&status=)")


def exposure_rates(db: Session, run, currencies, declared: str) -> Optional[str]:
    """The rates a computation today still lacks to state the exposure of the financed
    positions in the `declared` currency. It converts at the year of its cut-off: the day this
    run was asked for, where that is not its period's end. Read at the end, a year from April
    2024 cut off in December was told to load the 2025 rate, and lacked the 2024 one again."""
    from .calc import _parse_iso_date
    from .spend import _fx_rate
    day = _parse_iso_date(
        own_cut_off(db, run) or period_end(db, run) or run.financed_as_of or "")
    calls = [f"POST /reference/fx_rates?base_currency={quote(c)}&quote_currency="
             f"{quote(declared)}&year={day.year}&rate="
             for c in sorted(set(currencies)) if day and _fx_rate(db, c, declared, day.year) is None]
    return f"have the operator load each missing rate ({', '.join(calls)})" if calls else None


# --- the split between scopes -------------------------------------------------------------

def declare_scope(db: Session, run) -> Optional[str]:
    """The activities whose scope the engine would guess again."""
    from .calc import scope_of
    left = _named(db, run, _lines(db, run, "location", or_(
        _holds("scope_source", '"assumed_scope3"'), ~_holds("scope_source"))),
        lambda a: scope_of(a.scope, a.category)[1] == "assumed_scope3")
    if not left:
        return None
    return (f"declare the scope, 1, 2 or 3, of activities {left} "
            f"(POST /activities/scope?scope=&activity_ids=)")


def bought(db: Session, run, ids) -> Optional[str]:
    """Those of the activities `ids`, named as electricity, still counted as Scope 1. What one
    call cannot hold is counted after it: "activity_ids=..., and up to 500 more" is no list."""
    from .calc import scope_of
    found, unread = _still(db, run, sorted(set(ids)),
                           lambda a: scope_of(a.scope, a.category)[0] == "1")
    ids, left = _first(a.id for a, _ in found)
    return (f"if it was bought, declare it (POST /activities/scope?scope=2&activity_ids="
            f"{','.join(ids)}){_rest(left, unread=unread)}") if ids else None


def scope_again(db: Session, run, key: str = "assumed", *,
                select: Optional[str] = "run_id") -> str:
    """What clears `calc.scope_gate`'s refusal `key`."""
    from .calc import scope_gate
    return Recompute(db, run, scope_gate)(key, declare_scope(db, run), select=select)

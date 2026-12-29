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

from .remedies import (_CORRECTED, BIND, BIND_ONE, VOID, VOID_REMOVAL, Recompute, _first, _rest,
                       named, period_end, period_of, steps)
from .run_integrity import next_period

UPLOAD = "POST /activities/upload_csv"
_VOID_AND_UPLOAD = f"void each ({VOID}) and upload the right one ({UPLOAD})"


# Rows a text reads: until it has this many to name, more than the ids one call carries; no
# more than this once it has any; and in any case no more than this. A page of the app waits
# for it: over 20,000 activities, a tenth of them left out, pricing all of them took GET
# /results/summary from 2.2 to 3.7 s.
_ENOUGH, _LOOKED_AT, _AT_MOST = 1000, 5000, 20_000


def _next_scope(db: Session, run, *where) -> tuple:
    """(the period whose dates the run's next computation covers, the id, factor and quantity
    of each activity it covers). Over a frozen period with no other open yet, the dates are
    the frozen one's."""
    from ..models import ActivityRecord as A, ReportingPeriod
    from .calc import activities_in_scope
    period = next_period(db, run) or (
        db.get(ReportingPeriod, run.reporting_period_id)
        if run.reporting_period_id is not None else None)
    return period, activities_in_scope(db, run.organisation_id, period, where=where, read=(
        A.id, A.factor_id, A.quantity, A.date, A.coverage_start, A.coverage_end))


def _live(db: Session, ids) -> list:
    """Those of the activities `ids`, 500 at most, that are not voided, as they are stored now."""
    from ..models import ActivityRecord
    from .activity_void import live
    return db.query(ActivityRecord).filter(
        ActivityRecord.id.in_(ids), live()).order_by(ActivityRecord.id).all()


def _still(db: Session, ids, asked) -> tuple:
    """([(activity, what `asked` says of it)] for those of the activities `ids` it says
    anything of, how many of `ids` were not looked at)."""
    ids, found, looked = list(ids), [], 0
    while (looked < len(ids) and len(found) < _ENOUGH
           and looked < (_LOOKED_AT if found else _AT_MOST)):
        part = ids[looked:looked + 500]     # under SQLite's oldest variable limit
        found += [(a, says) for a in _live(db, part) if (says := asked(a))]
        looked += len(part)
    return found, len(ids) - looked


def _named(db: Session, ids, asked) -> Optional[str]:
    """Those of the activities `ids` that `asked` is true of, as a text names them."""
    found, unread = _still(db, sorted(set(ids)), asked)
    return named((a.id for a, _ in found), unread) if found else None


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
                    or _still(db, sorted(each.values()), left)[0]) else other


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
    return (period, *_still(db, [r.id for r in rows],
                            lambda a: _excluded(db, a, period, run.gwp_set)))


def left_out(db: Session, run) -> Optional[str]:
    """For a run that left activities out: those its next computation would leave out too."""
    period, refused, more = _refused(db, run)
    groups = {}
    for a, exc in refused:
        # A refusal's first sentence says what is wrong; the rest is a remedy of its own.
        why = (exc.error or "").split(". ")[0]
        load = _reference(db, a, period) if exc.fix == "reference" else ()
        groups.setdefault((exc.fix, exc.bucket, why, load), []).append(a.id)
    if not groups:
        return None
    each = list(groups.items())
    said = "; ".join(_put_right(fix, bucket, why, named(ids), load)
                     for (fix, bucket, why, load), ids in each[:_CORRECTED])
    other = _of_one_vintage(db, run, period, refused)
    said += (f", or compute under the set they are all stated in, gwp_set={other} in place "
             f"of {run.gwp_set} below" if other else "")
    return said + _rest(sum(len(ids) for _, ids in each[_CORRECTED:]), "; ", more)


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
    there = next_period(db, run)
    q = db.query(RemovalRecord).filter(
        RemovalRecord.organisation_id == run.organisation_id,
        RemovalRecord.voided_at.is_(None)).order_by(RemovalRecord.id)
    if run.reporting_period_id is None:
        return q.all(), q.all(), None
    own, next_ = (q.filter(RemovalRecord.reporting_period_id == p).all()
                  for p in (run.reporting_period_id, there.id if there else None))
    return own, next_ if there is not None else [], there


def removals_again(db: Session, run, dated: str = "") -> Optional[str]:
    """A removal is recorded in one period. A frozen period's are in no run of the period
    opened in its place until they are recorded there. THE sentence that says so: `dated` is
    what a caller asks of their days."""
    own, there, _ = _removals_next(db, run)
    if there or not own:
        return None
    return (f"record its removals {named(r.id for r in own)} again in the new "
            f"period (POST /removals with {period_of(db, run)}{dated})")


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
    dated = f" and an as_of_date up to {end}"
    if not next_:
        return removals_again(db, run, dated)
    ids, order = void_order(db, run.organisation_id, [r.id for r in next_],
                            others_are="not of this period")
    shown, left = _first(ids)
    return (f"void removals {', '.join(shown)}{_rest(left)} ({VOID_REMOVAL}{order or ''}) and "
            f"record each again with the day it was made (POST /removals with "
            f"{period_of(db, run)}{dated}), or in the reporting period that day is in")


# --- the market-based Scope 2 figure ------------------------------------------------------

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


def _market_in_full(db: Session, run, stated: str) -> str:
    """The market a statement of `run` is of: its key is shortened where the index cannot
    hold it, and only then are the run's lines read for the whole."""
    from .residual_mix import statement_market
    if "(SHA-256 " not in stated:
        return stated
    return next((k for k in (d.get("residual_mix_market_key") for _, d in
                             _market_lines(db, run)) if k and statement_market(k) == stated),
                stated)


def own_rate(db: Session, run, stated: str, year: int) -> Optional[str]:
    """The organisation's own rate for all the load of a market in `year`, unless it is stated."""
    from ..models import MarketInstrument, ReportingPeriod
    from .calc import _InstrumentPool, _parse_iso_date
    market = _market_in_full(db, run, stated)
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id is not None else None)
    first, last = f"{year}-01-01", f"{year}-12-31"
    if period is not None:
        days = _parse_iso_date(period.start_date), _parse_iso_date(period.end_date)
        first = max(first, days[0].isoformat()) if days[0] else first
        last = min(last, days[1].isoformat()) if days[1] else last
    pool = _InstrumentPool([], run.gwp_set)
    if any(pool._applies(i, first, market) and pool._applies(i, last, market)
           for i in db.query(MarketInstrument).filter(
               MarketInstrument.organisation_id == run.organisation_id,
               MarketInstrument.instrument_type == "residual_mix",
               MarketInstrument.coverage_kwh.is_(None))):
        return None
    return (f"state your supplier's own rate (POST /market_instruments?instrument_type="
            f"residual_mix&market={quote(market, safe='')}&gwp_set={run.gwp_set}"
            f"&kg_co2e_per_kwh=)")


def published_rate(run, market: str, year: int, *, publisher: str = "",
                   gas_basis: Optional[str] = None) -> str:
    return (f"have the operator load the published rate (POST /reference/residual_mix_rates"
            f"?market={quote(market, safe='')}&year={year}&gwp_set={run.gwp_set}"
            + (f"&gas_basis={gas_basis}" if gas_basis else "")
            + f"&kg_co2e_per_kwh=&publisher={quote(publisher)})")


def residual_rate(db: Session, run, market: str, year: int) -> Optional[str]:
    """A rate for the load of `market` in `year` no instrument covers, unless there is one
    now: published, or the organisation's own for the whole of it. An attested
    `not_published` leaves the load at the grid average, and is refused beside a claim, so
    it is no way out: only the supplier's rate is then."""
    from .residual_mix import resolve_reference_rate
    found = resolve_reference_rate(db, _market_in_full(db, run, market), year, run.gwp_set)
    own = own_rate(db, run, market, year)
    if found["rate"] is not None or own is None:
        return None
    if found["status"] == "not_published" or _market_in_full(db, run, market) != market:
        return own                          # none is published for it
    return f"{published_rate(run, market, year)}, or {own}"


def market_or_day(db: Session, run, *, market: bool) -> Optional[str]:
    """For electricity no rate can be looked up for: the lines whose activity states no market
    still (`market`), or no day that can be read."""
    from .calc import _parse_iso_date, pricing_date
    from .residual_mix import market_key
    key = "residual_mix_market_key" if market else "residual_mix_year_key"
    ids = _lines(db, run, "market", _holds(key, "null"))
    if market:
        ids = _named(db, ids, lambda a: not market_key(a.geo))
        return f"for activities {ids}, {_VOID_AND_UPLOAD}, with its geo" if ids else None
    ids = _named(db, ids, lambda a: _parse_iso_date(pricing_date(a, None)[0]) is None)
    return _put_right("day", "", "", ids) if ids else None


def priced_per_line(db: Session, run) -> Optional[str]:
    """For electricity the market-based figure of `run` could look up no rate per kWh for."""
    from .energy_carrier import ELECTRICITY, carrier
    return in_kwh(db, [
        aid for aid, d in _market_lines(db, run, ~_holds("residual_mix_version"))
        if (d.get("scope2_carrier") or carrier(d.get("activity_category"))) == ELECTRICITY])


def in_kwh(db: Session, ids) -> Optional[str]:
    """Those of the activities `ids` recorded in a unit that converts to no kWh, still."""
    from .units import UnitConversionError, convert

    def converts(a) -> bool:
        try:
            convert(1.0, a.unit, "kWh")
            return True
        except UnitConversionError:
            return False
    ids = _named(db, ids, lambda a: not converts(a))
    return f"for activities {ids}, {_VOID_AND_UPLOAD}, in kWh" if ids else None


def name_the_carrier(db: Session, ids) -> Optional[str]:
    """Those of the Scope 2 activities `ids` whose carrier nothing identifies still."""
    from .calc import scope_of
    from .energy_carrier import carrier
    left = _named(db, ids, lambda a: scope_of(a.scope, a.category)[0] == "2" and carrier(
        a.category, *((a.factor.category, a.factor.subcategory) if a.factor else ())) is None)
    if not left:
        return None
    return (f"bind each of activities {left} to a factor that names its carrier "
            f"({BIND_ONE}): an electricity factor brings the instruments and the residual mix "
            f"to it, a heat, steam or cooling one states that they do not apply")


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
    positions in the `declared` currency. It converts at the year of the run's cutoff."""
    from .calc import _parse_iso_date
    from .spend import _fx_rate
    day = _parse_iso_date(period_end(db, run) or run.financed_as_of or "")
    calls = [f"POST /reference/fx_rates?base_currency={quote(c)}&quote_currency="
             f"{quote(declared)}&year={day.year}&rate="
             for c in sorted(set(currencies)) if day and _fx_rate(db, c, declared, day.year) is None]
    return f"have the operator load each missing rate ({', '.join(calls)})" if calls else None


# --- the split between scopes -------------------------------------------------------------

def declare_scope(db: Session, run) -> Optional[str]:
    """The activities whose scope the engine would guess again."""
    from .calc import scope_of
    left = _named(db, _lines(db, run, "location", or_(
        _holds("scope_source", '"assumed_scope3"'), ~_holds("scope_source"))),
        lambda a: scope_of(a.scope, a.category)[1] == "assumed_scope3")
    if not left:
        return None
    return (f"declare the scope, 1, 2 or 3, of activities {left} "
            f"(POST /activities/scope?scope=&activity_ids=)")


def bought(db: Session, ids) -> Optional[str]:
    """Those of the activities `ids`, named as electricity, still counted as Scope 1."""
    from .calc import scope_of
    found, unread = _still(db, sorted(set(ids)),
                           lambda a: scope_of(a.scope, a.category)[0] == "1")
    ids, left = _first(a.id for a, _ in found)
    return (f"if it was bought, declare it (POST /activities/scope?scope=2&activity_ids="
            f"{','.join(ids)}{_rest(left, unread=unread)})") if ids else None


def scope_again(db: Session, run, key: str = "assumed", *,
                select: Optional[str] = "run_id") -> str:
    """What clears `calc.scope_gate`'s refusal `key`."""
    from .calc import scope_gate
    return Recompute(db, run, scope_gate)(key, declare_scope(db, run), select=select)

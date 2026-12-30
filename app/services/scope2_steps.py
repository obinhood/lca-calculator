"""What must be put right before a run prices its Scope 2 load at another rate: the steps of
`remedy_steps`, for the market-based figure.

`Rates` reads what is on file once for all the texts of one report. Each text asked for the
instruments, the published rate and the period on its own, about 8 queries a market and year:
over 3,000 markets GET /results/summary took 3.8 s for 1.8, and SECR with a comparative 16.0
for 7.7.
"""
from collections import Counter
from datetime import date
from functools import cached_property
from typing import Iterable, Optional
from urllib.parse import quote

from sqlalchemy.orm import Session

from .declared_again import BIND_ONE, void_and_upload
from .remedies import _CORRECTED, _rest, named, steps
from .remedy_steps import _found, _holds, _lines, _market_lines, _named, _put_right
from .run_calls import next_dates, set_of

_PUBLISH = "POST /reference/residual_mix_rates"
_STATE = "POST /market_instruments"


class Rates:
    """What prices the electricity of `run` no certificate covers, as a run of its period under
    `gwp_set` (its own, unless given) reads it now."""

    def __init__(self, db: Session, run, gwp_set: Optional[str] = None):
        self.db, self.run, self.gwp_set = db, run, gwp_set or set_of(run)
        self._published = {}

    @cached_property
    def _period(self) -> tuple:
        from .calc import _parse_iso_date
        p = next_dates(self.db, self.run)
        return ((_parse_iso_date(p.start_date), _parse_iso_date(p.end_date)) if p is not None
                else (None, None))

    def days(self, year: int) -> tuple:
        """(first, last) day, as ordinals, of what the period has of `year`."""
        first, last = date(year, 1, 1).toordinal(), date(year, 12, 31).toordinal()
        start, end = (d and d.toordinal() for d in self._period)
        inside = max(first, start or first), min(last, end or last)
        return inside if inside[0] <= inside[1] else (first, last)

    @cached_property
    def instruments(self) -> list:
        """The organisation's instruments a run under this set applies to a day of the period,
        each with its first and last day, as ordinals: None is open."""
        from ..models import MarketInstrument
        from .calc import _parse_iso_date
        start, end = (d and d.toordinal() for d in self._period)
        out = []
        for i in self.db.query(MarketInstrument).filter(
                MarketInstrument.organisation_id == self.run.organisation_id).order_by(
                MarketInstrument.id):
            of = [d and d.toordinal() for d in map(_parse_iso_date, (i.start_date, i.end_date))]
            if (i.gwp_set in (None, "", self.gwp_set)
                    and not (of[0] and end and of[0] > end or of[1] and start and of[1] < start)):
                out.append((i, *of))
        return out

    @cached_property
    def _own(self) -> dict:
        """{market, None for any: [(first day, last day)]} of the organisation's own rates for
        all the load no certificate covers."""
        out = {}
        for i, first, last in self.instruments:
            if i.instrument_type == "residual_mix" and i.coverage_kwh is None:
                out.setdefault(i.market.strip().upper() if i.market else None, []).append(
                    (first, last))
        return out

    def own_gaps(self, market: str, year: int, *also: "Rates") -> list:
        """The days of `year` the organisation states no rate of its own for in `market`, as
        [(first, last)]; nor in any of `also`, whose rates are to be stated here too."""
        return self._gaps(self.in_full(market), *self.days(year), *also)

    def _gaps(self, market: Optional[str], at: int, last: int, *also: "Rates") -> list:
        gaps, theirs = [], [d for r in (self, *also) for m in (None, market)
                            for d in r._own.get(m, ())]
        for start, end in sorted((s or at, min(e or last, last)) for s, e in theirs):
            if start > at:
                gaps.append((at, min(start - 1, last)))
            at = max(at, end + 1)
            if at > last:
                return gaps
        return gaps + [(at, last)]

    def lacks(self, instrument, first: Optional[int], last: Optional[int]) -> bool:
        """Whether a day of the period on which `instrument`, an own rate for all the load of
        its market, was one (`first` to `last`) has none here."""
        start, end = (d and d.toordinal() for d in self._period)
        market = instrument.market.strip().upper() if instrument.market else None
        return bool(self._gaps(market, max(first or 1, start or 1),
                               min(last or date.max.toordinal(), end or date.max.toordinal())))

    def published(self, market: str, year: int) -> dict:
        """`residual_mix.resolve_reference_rate`, over rates read once for the year."""
        from ..models import ResidualMixRate
        from .residual_mix import rate_among
        if year not in self._published:
            of = self._published[year] = {}
            for row in self.db.query(ResidualMixRate).filter(
                    ResidualMixRate.year == year).order_by(ResidualMixRate.id.desc()):
                of.setdefault(row.market, []).append(row)
        return rate_among(self._published[year].get(self.in_full(market), ()), self.gwp_set)

    @cached_property
    def _shortened(self) -> dict:
        """{the key of a statement: its market in full} for those the index cannot hold."""
        from .residual_mix import statement_market
        keys = {d.get("residual_mix_market_key") for _, d in _market_lines(self.db, self.run)}
        return {statement_market(k): k for k in keys if k}

    def in_full(self, stated: str) -> str:
        """The market a statement of the run is of: its key is shortened where the index cannot
        hold it, and only then are the run's lines read for the whole."""
        return self._shortened.get(stated, stated) if "(SHA-256 " in stated else stated


# --- a rate for the load no certificate covers ---------------------------------------------

def own_rate(rates: Rates, market: str, year: int, *also: Rates) -> Optional[str]:
    """The organisation's own rate for each day of `year` the run's period has and none is
    stated for, or None. The call says which days: printed without them, one rate of 0.40 for
    the 2024 of a year from April to March priced its 2025 too, 4,000 kg for 3,400. Nor those
    `also` has one for: stated again under this set, as the step before says (`stated_again`),
    it is on file, and the second call for it was refused (409)."""
    gaps = rates.own_gaps(market, year, *also)
    if not gaps:
        return None
    where = quote(rates.in_full(market), safe="")
    calls = [f"{_STATE}?instrument_type=residual_mix&market={where}&gwp_set={rates.gwp_set}"
             f"&start_date={date.fromordinal(first)}&end_date={date.fromordinal(last)}"
             f"&kg_co2e_per_kwh=" for first, last in gaps[:_CORRECTED]]
    return (f"state your supplier's own rate{' for each of these times' * (len(gaps) > 1)} "
            f"({'; '.join(calls)}{_rest(len(gaps) - len(calls), '; ')})")


def published_rate(rates: Rates, market: str, year: int, *, publisher: Optional[str] = "",
                   gas_basis: Optional[str] = None) -> str:
    return (f"have the operator load the published rate ({_PUBLISH}"
            f"?market={quote(market, safe='')}&year={year}&gwp_set={rates.gwp_set}"
            + (f"&gas_basis={gas_basis}" if gas_basis else "")
            + f"&kg_co2e_per_kwh=&publisher={quote(publisher or '')})")


def residual_rate(rates: Rates, market: str, year: int, *also: Rates, **stated) -> Optional[str]:
    """A rate for the load of `market` in `year` no certificate covers, unless there is one
    now: published, or the organisation's own for every day of it. An attested
    `not_published` leaves the load at the grid average, and is refused beside a claim, so
    it is no way out: only the supplier's rate is then."""
    found, own = rates.published(market, year), own_rate(rates, market, year, *also)
    if found["rate"] is not None or own is None:
        return None
    if found["status"] == "not_published" or rates.in_full(market) != market:
        return own                          # none is published for it
    return f"{published_rate(rates, market, year, **stated)}, or {own}"


# --- a run under another GWP set ------------------------------------------------------------

def priced_pairs(rows: Iterable, period) -> list:
    """[(market, year)] of the Scope 2 activities `rows`, as a run of `period` looks a rate up."""
    from .calc import _parse_iso_date, coverage_overlap, pricing_date, scope_of
    from .residual_mix import market_key
    days = (_parse_iso_date(period.start_date), _parse_iso_date(period.end_date)
            ) if period is not None else (None, None)
    pairs = set()
    for a in rows:
        if scope_of(a.scope, a.category)[0] == "2":
            day = _parse_iso_date(pricing_date(a, coverage_overlap(a, *days)[1])[0])
            if day and market_key(a.geo):
                pairs.add((market_key(a.geo), day.year))
    return sorted(pairs)


def priced_at_a_rate(db: Session, run) -> list:
    """[(market, year)] of the load the run priced at a residual mix or a rate of its own."""
    from ..models import RunResidualMixStatement as Statement
    return [(s.market_key, s.year_key) for s in db.query(Statement).filter(
        Statement.run_id == run.id).order_by(Statement.market_key, Statement.year_key)
        if s.kwh_priced_at_residual]


def stated_again(db: Session, run, gwp_set: str, pairs: Iterable) -> Optional[str]:
    """What the organisation holds, or is published, under the run's own GWP set alone, and a
    run under `gwp_set` in its place would leave out without a word: the instruments of its
    period, its supplier's own rates among them, and the published rate of each of `pairs`,
    (market, year), that no own rate goes before. None for nothing.

    10,000 kWh with a certificate for 4,000 at zero and a mix of 0.60 are 3,600 kg under AR6;
    computed under AR5 as the text said, 5,000."""
    if gwp_set == set_of(run):
        return None
    held, then = Rates(db, run), Rates(db, run, gwp_set)

    def same(i) -> tuple:
        return (i.instrument_type, i.coverage_kwh, (i.market or "").strip().upper(),
                i.start_date, i.end_date)
    there, left = Counter(same(i) for i, *_ in then.instruments), []
    for i, *days in held.instruments:
        if i.instrument_type == "residual_mix" and i.coverage_kwh is None:
            if i.gwp_set and then.lacks(i, *days):
                left.append(i.id)
        elif i.gwp_set and there[same(i)]:
            there[same(i)] -= 1
        elif i.gwp_set:
            left.append(i.id)
    rates = []
    for market, year in pairs:
        now = held.published(market, year)
        if now["rate"] is not None and held.own_gaps(market, year):
            rates.append(residual_rate(then, market, year, held, publisher=now["publisher"],
                                       gas_basis=now["gas_basis"]))
    rates = [r for r in rates if r]
    said = steps(
        left and f"state instruments {named(left)} again, each at its rate under {gwp_set} "
                 f"({_STATE} with gwp_set={gwp_set} and all else it states)", *rates[:_CORRECTED])
    return said and said + _rest(max(len(rates) - _CORRECTED, 0), "; ")


# --- the rows a rate cannot be looked up for ------------------------------------------------

def market_or_day(rates: Rates, *, market: bool) -> Optional[str]:
    """For electricity no rate can be looked up for: the lines whose activity states no market
    (`market`), which no call states of a row on file, or no day that can be read still."""
    from .calc import _parse_iso_date, pricing_date
    db, run = rates.db, rates.run
    key = "residual_mix_market_key" if market else "residual_mix_year_key"
    rows, ids = _found(db, run, _lines(db, run, "market", _holds(key, "null")), lambda a: (
        market or _parse_iso_date(pricing_date(a, None)[0]) is None))
    if not rows:
        return None
    return (f"for activities {ids}, {void_and_upload(rows, how=', with its geo')}" if market
            else _put_right("day", "", "", rows, ids=ids))


def priced_per_line(rates: Rates) -> Optional[str]:
    """For electricity the market-based figure of the run could look up no rate per kWh for."""
    from .energy_carrier import ELECTRICITY, carrier
    return in_kwh(rates.db, rates.run, [
        aid for aid, d in _market_lines(rates.db, rates.run, ~_holds("residual_mix_version"))
        if (d.get("scope2_carrier") or carrier(d.get("activity_category"))) == ELECTRICITY])


def in_kwh(db: Session, run, ids) -> Optional[str]:
    """Those of the activities `ids` recorded in a unit that converts to no kWh, still."""
    from .units import UnitConversionError, convert

    def converts(a) -> bool:
        try:
            convert(1.0, a.unit, "kWh")
            return True
        except UnitConversionError:
            return False
    rows, ids = _found(db, run, ids, lambda a: not converts(a))
    # A factor bound to the old row takes its unit, which the new one is not in.
    return (f"for activities {ids}, {void_and_upload(rows, how=', in kWh', skip=('factor',))}"
            if rows else None)


def name_the_carrier(db: Session, run, ids) -> Optional[str]:
    """Those of the Scope 2 activities `ids` whose carrier nothing identifies still."""
    from .calc import scope_of
    from .energy_carrier import carrier
    left = _named(db, run, ids, lambda a: scope_of(a.scope, a.category)[0] == "2" and carrier(
        a.category, *((a.factor.category, a.factor.subcategory) if a.factor else ())) is None)
    if not left:
        return None
    return (f"bind each of activities {left} to a factor that names its carrier "
            f"({BIND_ONE}): an electricity factor brings the instruments and the residual mix "
            f"to it, a heat, steam or cooling one states that they do not apply")


# --- many texts of one kind ---------------------------------------------------------------

# Texts of one kind that spell out one step before the next refer to the first of them.
_SPELLED_OUT = 20


def spelled_out(told: dict, key: str, step: Optional[str]) -> Optional[str]:
    """`step`; or, where `_SPELLED_OUT` texts of the kind of `key` have said it already but for
    their market, the text to read it in. `told`: what those of one gate have said."""
    kind, _, where = key.partition(" market ")
    if not step or not where:
        return step
    market = quote(where.rpartition(" / ")[0], safe="")
    said = told.setdefault((kind, step.replace(f"market={market}&", "market=&")), {})
    if said.setdefault(where, len(said)) < _SPELLED_OUT:
        return step
    return (f"do what the text on market {next(iter(said))} says to do first"
            + (f", with market={market} in its calls" if f"market={market}&" in step else ""))

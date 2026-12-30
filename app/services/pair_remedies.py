"""What makes two runs comparable that were refused as a pair: which of them is computed
again, and the call for each.

The refusals of a pair said "recompute both", or "restate the base run on one approach
first". A new run is computed under what is declared and on file NOW, so the one to compute
again is the one that is not, whichever of the two it is: a base run that already states the
boundary declared today, computed again, still differs from a current run that does not.

ONE GWP SET. Both are compared under the set of the second of them, the run the report is of.
Each was told to compute, and to load its rate, under its own: followed, the next refusal of
the same report was that the two are of different sets.
"""
from functools import cache
from typing import Callable, Optional

from sqlalchemy.orm import Session

from .remedies import _CORRECTED, _rest, steps
from .run_calls import set_of
from .run_integrity import recompute_remedy
from .scope2_steps import (Rates, market_or_day, own_rate, priced_at_a_rate, published_rate,
                           stated_again)


def _each(db: Session, runs, gwp_set: str, clears: Callable, first: Callable) -> str:
    """`runs`: (its label, the run, the request parameter it was chosen through); `first(run)`:
    what must be put right before that run is computed again; `clears(r)`: whether `r`, a later
    run of the same days, is one the pair is not refused over."""
    said = []
    for label, run, select in runs:
        step = first(run)
        said.append(f"For the {label} run #{run.id}: " + recompute_remedy(
            # While a step is left, no run on file has the fact it states.
            db, run, select=select, first=step, gwp_set=gwp_set,
            clears=lambda r, step=step: not step and clears(r)))
    return ". ".join(said)


def one_boundary(db: Session, *runs) -> str:
    """For two runs of different organisational boundaries: each that is not of the one
    declared now."""
    from .boundary import boundary_matches
    gwp_set = set_of(runs[-1][1])

    def of_it(run) -> bool:
        return boundary_matches(db, run) is True
    return _each(db, [r for r in runs if not of_it(r[1])] or runs, gwp_set, of_it,
                 lambda run: stated_again(db, run, gwp_set, priced_at_a_rate(db, run)))


def one_set(db: Session, *runs) -> str:
    """For two runs under different GWP sets: the one that is not under the second's."""
    gwp_set = set_of(runs[-1][1])
    return _each(db, [r for r in runs if r[1].gwp_set != gwp_set], gwp_set, lambda run: True,
                 lambda run: stated_again(db, run, gwp_set, priced_at_a_rate(db, run)))


# --- two ways of pricing the load no instrument covers ------------------------------------

def _statements(db: Session, run) -> list:
    from ..models import RunResidualMixStatement as Statement
    from .residual_mix import uncovered_methods
    return [s for s in db.query(Statement).filter(Statement.run_id == run.id).order_by(
        Statement.market_key, Statement.year_key) if uncovered_methods(s)]


def _one_method(statements: list, found: dict) -> dict:
    """{market: the method both runs are to price it by}, for a market they priced by several.
    An organisation's own rate is applied before a published one, so if either year has one
    the other needs one too; as it does for a year attested to have none published."""
    from .residual_mix import MARKET_UNKNOWN, OWN_RATE, uncovered_methods
    kinds, wanted = {}, {}
    for s in statements:
        kinds.setdefault(s.market_key, []).extend(sorted(uncovered_methods(s), key=str))
    for market, methods in kinds.items():
        priced = [m for m in methods if m[0] == OWN_RATE[0]]
        if market != MARKET_UNKNOWN and priced and len(set(methods)) > 1:
            absent = any(found[s.id]["status"] == "not_published" for s in statements
                         if s.market_key == market)
            wanted[market] = OWN_RATE if absent or OWN_RATE in priced else priced[-1]
    return wanted


def one_price(db: Session, *runs) -> str:
    """For two runs that priced their uncovered Scope 2 load by different methods: each that a
    computation now would price otherwise, or would once its year has the rate the other has."""
    gwp_set = set_of(runs[-1][1])
    rates = {run.id: Rates(db, run, gwp_set) for _, run, _ in runs}
    held = {run.id: _statements(db, run) for _, run, _ in runs}
    found = {s.id: rates[run].published(s.market_key, s.year_key)
             for run, of in held.items() for s in of}
    wanted = _one_method([s for of in held.values() for s in of], found)

    def behind(run) -> tuple:
        return _priced_otherwise(run, rates.get(run.id) or Rates(db, run, gwp_set),
                                 held.get(run.id) or _statements(db, run), wanted)
    todo = {run.id: behind(run) for _, run, _ in runs}

    def first(run) -> Optional[str]:
        need = list(dict.fromkeys(filter(None, (step() for step in todo[run.id][1]))))
        said = steps(stated_again(db, run, gwp_set, ()), *need[:_CORRECTED])
        return said and said + _rest(max(len(need) - _CORRECTED, 0), "; ")
    return _each(db, [r for r in runs if todo[r[1].id][0]] or runs, gwp_set,
                 lambda r: not behind(r)[0], first)


def _priced_otherwise(run, rates: Rates, statements: list, wanted: dict) -> tuple:
    """(whether a computation now would price `run` otherwise than it did, the steps it needs
    first: each to be asked for, and None where it is done). The one test of a run of the pair
    and of a later one offered in its place: offered for being later, one priced at the grid
    average repeated the refusal."""
    from .residual_mix import (MARKET_UNKNOWN, OWN_RATE, RESIDUAL_MIX_VERSION, YEAR_UNKNOWN,
                               uncovered_methods)

    @cache
    def unplaced(market: bool) -> Optional[str]:
        return market_or_day(rates, market=market)
    another = set_of(run) != rates.gwp_set
    old, todo = another or run.scope2_residual_mix_version != RESIDUAL_MIX_VERSION, []
    for s in statements:
        now, theirs = rates.published(s.market_key, s.year_key), uncovered_methods(s)
        method = wanted.get(s.market_key)
        if s.market_key == MARKET_UNKNOWN:
            old = True
            todo.append(lambda: unplaced(True))
        elif s.status == "reference_rate" and now["rate"] != s.rate_kg_co2e_per_kwh:
            old = True                      # corrected in the reference table since
        if method is None and another and s.kwh_priced_at_residual:
            # Its own rate, under the other set, is among the instruments to state again.
            method = next(m for m in theirs if m[0] == OWN_RATE[0])
            if method == OWN_RATE:
                continue
        elif method is None or theirs == {method} and not another:
            continue
        old = True
        if s.year_key == YEAR_UNKNOWN:
            todo.append(lambda: unplaced(False))
        elif method == OWN_RATE:
            # What it states under its own set is among the instruments to state again.
            todo.append(lambda s=s: own_rate(rates, s.market_key, s.year_key,
                                             *[Rates(rates.db, run)] * another))
        elif (now["publisher"], now["gas_basis"]) != method[2:]:
            todo.append(lambda s=s, m=method: published_rate(
                rates, s.market_key, s.year_key, publisher=m[2], gas_basis=m[3]))
    return old, todo

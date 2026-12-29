"""What makes two runs comparable that were refused as a pair: which of them is computed
again, and the call for each.

The refusals of a pair said "recompute both", or "restate the base run on one approach
first". A new run is computed under what is declared and on file NOW, so the one to compute
again is the one that is not, whichever of the two it is: a base run that already states the
boundary declared today, computed again, still differs from a current run that does not.
"""
from typing import Optional

from sqlalchemy.orm import Session

from .remedies import steps
from .remedy_steps import market_or_day, own_rate, published_rate
from .run_integrity import recompute_remedy


def _each(db: Session, runs, first: Optional[dict] = None) -> str:
    """`runs`: (its label, the run, the request parameter it was chosen through); `first`: run
    id -> what must be put right before that run is computed again."""
    first = first or {}
    return ". ".join(
        f"For the {label} run #{run.id}: " + recompute_remedy(
            # While a step is left, no run on file has the fact it states.
            db, run, select=select, first=first.get(run.id),
            clears=lambda r, run=run: not first.get(run.id))
        for label, run, select in runs)


def one_boundary(db: Session, *runs) -> str:
    """For two runs of different organisational boundaries: each that is not of the one
    declared now."""
    from .boundary import boundary_matches
    behind = [r for r in runs if boundary_matches(db, r[1]) is not True]
    return _each(db, behind or runs)


# --- two ways of pricing the load no instrument covers ------------------------------------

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
    from ..models import RunResidualMixStatement as Statement
    from .residual_mix import (MARKET_UNKNOWN, OWN_RATE, RESIDUAL_MIX_VERSION, YEAR_UNKNOWN,
                               resolve_reference_rate, uncovered_methods)
    held = {run.id: [s for s in db.query(Statement).filter(Statement.run_id == run.id).order_by(
        Statement.market_key, Statement.year_key) if uncovered_methods(s)] for _, run, _ in runs}
    found = {s.id: resolve_reference_rate(db, s.market_key, s.year_key, run.gwp_set)
             for _, run, _ in runs for s in held[run.id]}
    wanted = _one_method([s for of in held.values() for s in of], found)
    behind, first = [], {}
    for of in runs:
        run, todo = of[1], []
        old = run.scope2_residual_mix_version != RESIDUAL_MIX_VERSION
        for s in held[run.id]:
            now, method = found[s.id], wanted.get(s.market_key)
            if s.market_key == MARKET_UNKNOWN:
                old = True
                todo.append(market_or_day(db, run, market=True))
            elif s.status == "reference_rate" and now["rate"] != s.rate_kg_co2e_per_kwh:
                old = True                  # corrected in the reference table since
            if method is None or uncovered_methods(s) == {method}:
                continue
            old = True
            if s.year_key == YEAR_UNKNOWN:
                todo.append(market_or_day(db, run, market=False))
            elif method == OWN_RATE:
                todo.append(own_rate(db, run, s.market_key, s.year_key))
            elif (now["publisher"], now["gas_basis"]) != method[2:]:
                todo.append(published_rate(run, s.market_key, s.year_key,
                                           publisher=method[2] or "", gas_basis=method[3]))
        if old:
            behind.append(of)
            first[run.id] = steps(*dict.fromkeys(todo))
    return _each(db, behind or runs, first)

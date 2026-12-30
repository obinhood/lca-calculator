"""The separately reported biogenic CO2 pool: ONE rule, called by every reader.

ISO 14067 (6.4.9), the GHG Protocol (Corporate Standard ch. 4 and 9), GRI 305-1, ESRS E1
and CDP C6.7 all ask for the CO2 released by burning or decomposing biomass to be reported
SEPARATELY from the scopes and never netted into them. A factor carries its share as
``kg_co2_biogenic`` (kg CO2 per factor unit); calc and the product LCA sum it into a pool.

A pool is a sum, and a sum with an unknown term is unknown:

  * a factor with a finite figure adds quantity x figure (an explicit 0 is a published zero);
  * a factor of BIOGENIC ORIGIN with no figure leaves the pool NOT DETERMINED. It prices the
    use of a biomass fuel, a biofuel or a biogas, which releases biogenic CO2 nobody loaded
    a figure for, and 0.0 would state that it released none. Every reader then carries
    None and the reason, never 0.0;
  * any other factor with no figure adds nothing: its labels name no biogenic fuel.

Biogenic origin is read from the catalogue labels because the catalogue holds no other
marker of it. ``ch4_origin`` is not one: it selects the methane GWP, and the GHG Protocol's
non-fossil value prices fossil-fuel combustion too. A factor whose boundary stops upstream
(well-to-tank, T&D, cradle-to-gate) prices a fuel's supply chain, not its burning, so the
CO2 of the burn is no part of it whatever its labels say.
"""
import math
import re
from typing import List, NamedTuple, Optional, Tuple

from .frozen import parse_detail

# Fuels whose combustion CO2 is biogenic: DESNZ's own Scope 1 "Bioenergy" vocabulary
# (biofuels, biomass, biogas), the names operators load the same fuels under, and the
# fossil fuels sold blended with a biofuel ("Diesel (average biofuel blend)"), whose biofuel
# share's CO2 DESNZ also reports outside the scopes.
_BIOGENIC_FUEL = re.compile(
    r"\bbio(?:energy|mass|fuels?|gas|methane|ethanol|diesel|propane|-?lpg)\b"
    r"|\(bio\)"
    r"|\bwood[\s-]*(?:logs?|chips?|pellets?)\b"
    r"|\bstraw\b"
    r"|\blandfill gas\b"
    r"|\bhvo\b|\bhydrotreated vegetable oil\b|\bused cooking oil\b"
    r"|\bsustainable aviation fuel\b|\bsaf\b",
    re.IGNORECASE)

# Boundaries that price a fuel's supply chain and stop before it is burned.
UPSTREAM_ONLY_BOUNDARIES = frozenset({"well_to_tank", "wtt", "td_loss", "cradle_to_gate"})

# What closes the gap, step by step. A load never rewrites a factor: the figure arrives
# on a NEW version that supersedes the old one, and a line or item keeps the factor it was
# bound to, so each must be moved onto the new factor before the pool can be stated. The
# text is part of the reason the evidence pack hashes (section 1), so changing it changes
# the content_hash of every run whose pool is not determined: bump PACK_VERSION with it.
_LOAD_STEP = ("Load the factor's biogenic CO2 as a new version of it (the generic CSV column "
              "kg_co2_biogenic, or the DESNZ 'Outside of scopes' row of the same fuel and "
              "unit), which supersedes the old one")
REMEDY = (f"{_LOAD_STEP}. A line keeps the factor it is bound to, so bind each line to the "
          f"new factor (POST /mappings/{{activity_id}}/override?factor_id=<new factor id>), "
          f"then recompute (POST /calculate/run).")
LCA_REMEDY = (f"{_LOAD_STEP}. An item keeps the factor it was added with, so add the items "
              f"to a new assessment on the new factor (POST /lca/assessments, then POST "
              f"/lca/assessments/{{assessment_id}}/items?factor_id=<new factor id>).")


def is_biogenic_fuel(factor) -> bool:
    """True if ``factor`` prices the USE of a fuel whose combustion CO2 is biogenic."""
    boundary = (getattr(factor, "lca_boundary", None) or "").strip().lower()
    if boundary in UPSTREAM_ONLY_BOUNDARIES:
        return False
    return bool(_BIOGENIC_FUEL.search(f"{factor.category or ''} {factor.subcategory or ''}"))


def factor_biogenic(factor) -> Tuple[Optional[float], Optional[str]]:
    """What ``factor`` adds to the pool, per factor unit.

    (kg biogenic CO2, None) when it carries a finite figure; (None, why) when its share is
    NOT DETERMINED; (None, None) when it adds nothing.
    """
    raw = factor.kg_co2_biogenic
    if raw is not None:
        try:
            v = float(raw)
        except (TypeError, ValueError):
            v = float("nan")
        if math.isfinite(v):
            return v, None
        return None, (f"not determined: factor {factor.id} carries a biogenic CO2 figure "
                      f"that is not a finite number ({raw!r})")
    if is_biogenic_fuel(factor):
        labels = " / ".join(p for p in (factor.category, factor.subcategory) if p)
        return None, (f"not determined: factor {factor.id} ({labels}) prices a fuel of "
                      f"biogenic origin and carries no biogenic CO2 figure")
    return None, None


_NOT_DETERMINED = "not determined: "


def pool_reason(reasons: List[str], noun: str = "line") -> str:
    """Why a pool is not determined, from the reasons of the terms that left it unknown."""
    distinct = list(dict.fromkeys(
        r[len(_NOT_DETERMINED):] if r.startswith(_NOT_DETERMINED) else r
        for r in reasons if r))
    shown = "; ".join(distinct[:3]) + (f"; and {len(distinct) - 3} more"
                                       if len(distinct) > 3 else "")
    return (f"not determined: the biogenic CO2 of {len(reasons)} {noun}(s) is unknown, so the "
            f"separately reported pool cannot be stated, and 0 would say none was released "
            f"({shown}). {LCA_REMEDY if noun == 'item' else REMEDY}")


def carry(payload: dict, key: str) -> dict:
    """``{key: payload[key]}`` when ``payload`` carries it, else ``{}``: lets a renderer pass
    a reason through without adding a key to the payload of a determined figure."""
    return {key: payload[key]} if payload.get(key) else {}


def _bound_again(db, run) -> Optional[str]:
    """What must be done before a computation states the pool: for the lines whose activity is
    still bound to a factor that does not. None once each has one that does."""
    from .declared_again import BIND_ONE
    from .remedy_steps import _holds, _lines, _named
    left = _named(db, run, _lines(db, run, "location", _holds("biogenic_co2e_reason")),
                  lambda a: a.factor is not None and factor_biogenic(a.factor)[1])
    return left and (f"{_LOAD_STEP}. A line keeps the factor it is bound to, so bind each of "
                     f"activities {left} to the new factor ({BIND_ONE}<new factor id>)")


def pool_remedy(db, run) -> str:
    """What gives a run that states the pool, as the calls to make now. `REMEDY`, which the
    evidence pack hashes, named the computation of no period under the API's own GWP set:
    followed over a 2025 run under AR5, it added 2024 to the Scope 2 figure."""
    from .run_integrity import recompute_remedy
    return recompute_remedy(db, run, select="run_id", first=lambda: _bound_again(db, run),
                            clears=lambda r: r.total_biogenic_co2e is not None)


class BiogenicPool(NamedTuple):
    kg: Optional[float]
    reason: Optional[str]
    # Lines whose share the run itself froze as not determined. 0 for a determined pool, and
    # for a run stored without any pool at all.
    undetermined_lines: int = 0

    @property
    def tco2(self) -> Optional[float]:
        return None if self.kg is None else round(self.kg / 1000.0, 6)

    def reason_entry(self, key: str) -> dict:
        """``{key: reason}`` when the pool is not determined, else ``{}``, so the payload of
        a run whose pool IS determined is unchanged byte for byte."""
        return {} if self.kg is not None else {key: self.reason}


def run_pool(db, run) -> BiogenicPool:
    """The pool of one immutable run, with its reason when it is not determined.

    The reason is read from the run's own frozen lines (calc writes each line's reason),
    so it is as immutable as the figure and every reader states the same one.
    """
    if run.total_biogenic_co2e is not None:
        return BiogenicPool(float(run.total_biogenic_co2e), None, 0)
    from ..models import EmissionLineItem
    reasons = []
    for (raw,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id == run.id, EmissionLineItem.method == "location"):
        d = parse_detail(raw)
        if d.get("biogenic_co2e") is None and d.get("biogenic_co2e_reason"):
            reasons.append(d["biogenic_co2e_reason"])
    if not reasons:
        return BiogenicPool(None, "not determined: this run stored no biogenic CO2 pool", 0)
    return BiogenicPool(None, pool_reason(reasons), len(reasons))


def served_pool(db, run) -> BiogenicPool:
    """`run_pool` as a report prints it: the reason ends with the calls to make now, and not
    with the words the evidence pack hashes (it has the calls under current_state.remedies)."""
    pool = run_pool(db, run)
    if not pool.undetermined_lines:
        return pool
    return pool._replace(reason=f"{pool.reason.removesuffix(REMEDY)}{pool_remedy(db, run)}.")

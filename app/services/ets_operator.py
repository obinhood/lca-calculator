"""The direct emissions an EU/UK ETS installation's operator reports, from a run.

An emissions trading report is made by an installation's OPERATOR, for the whole of the
installation's emissions. Read for this rule: the operator is whoever operates or controls
the installation (Directive 2003/87/EC Art. 3(f); in the UK, whoever has control over its
operation, the Greenhouse Gas Emissions Trading Scheme Order 2020 art. 5); allowances are
surrendered against the installation's total verified emissions (the Directive's Art. 12(3));
and Regulation (EU) 2018/2066 Art. 5 and 20 has all of the installation's emissions
monitored. None of them mentions a share of ownership.

The MRV report published the run's CONSOLIDATED Scope 1. Measured, with 9,000 kWh of gas
burned at a plant held at 40% beside 6,000 kWh of the group's own, and ready in every case:

    the plant is operated by   equity share   financial control   operational control
    the organisation           1.758 t        1.099 t             2.747 t (the whole of it)
    its partner                1.758 t        1.099 t             1.099 t (none of it)

Only the last column is a figure an operator reports, and the run holds what it takes under
any approach: each line froze its emissions before the share (`details.consolidation`), and
each entity whether the organisation operates it (RunEntityBoundary). So an entity's lines
are counted by the weight the one definition gives under operational control
(boundary.entity_weight), and the group's own approach, and its other reports, stay as they
are.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import EmissionLineItem, ReportingEntity, ReportingPeriod, RunEntityBoundary
from ..reports import derivation as D
from .boundary import entity_weight
from .frozen import parse_detail
from .remedies import attribute
from .run_integrity import recompute_remedy

_LAW = {
    "EU ETS": "Directive 2003/87/EC Art. 3(f) and 12(3), Regulation (EU) 2018/2066 Art. 5 "
              "and 20",
    "UK ETS": "Greenhouse Gas Emissions Trading Scheme Order 2020 art. 5, and Regulation "
              "(EU) 2018/2066 Art. 5 and 20 as it has effect in the UK",
}
_RULE = ("an operator reports the whole of the emissions of an installation it operates and "
         "none of another's, whatever share it owns")
_DP = 3         # the decimals the report states its direct emissions to, in tonnes


def direct_emissions(db: Session, run, *, scheme: str, scope1_kg: float) -> dict:
    """The report's direct figure and the working behind it, from FROZEN state only.

    `scope1_kg` is the run's consolidated Scope 1. It is the answer as it stands for a run
    that froze no entity (nothing was weighted; so for every run older than the boundary
    dimension) and wherever each entity is counted as the run counted it. The figure is None,
    with a blocker, where the emissions of an entity cannot be placed: its operational
    control is not asserted, it is no entity of this organisation, or a line does not say
    whose it is.
    """
    frozen = _frozen(db, run)
    if not set(frozen) - {"self"}:
        return {"direct_emissions_tco2e": round(scope1_kg / 1000.0, _DP),
                "direct_emissions_basis": "the whole of the run's Scope 1: the run froze no "
                                          "entity beside the reporting organisation, so no "
                                          "share was applied",
                "direct_emissions_by_entity": None, "run_consolidated_scope1_tco2e": None,
                "derivations": None, "blockers": []}

    rows, unplaced = _by_entity(db, run, frozen)
    unknown = [r for r in rows if r["counted"] is None]
    if unknown or unplaced:
        kg = None
    elif all(r["counted"] == r["consolidated"] for r in rows):
        kg = scope1_kg
    else:
        kg = sum(r["counted"] for r in rows)
    figure = None if kg is None else round(kg / 1000.0, _DP)
    why, remedy = _unknown(db, run, unknown, unplaced) if kg is None else (None, None)
    own_scope1 = round(scope1_kg / 1000.0, 6)
    working = []
    if kg is None:
        working.append(D.blocked("Direct emissions", f"not known: {why}"))
    elif rows:
        working.append(_working("Direct emissions", [(
            _name(r) if r["key"] == "self" else
            f"{_name(r)}, {'operated' if r['operated'] else 'not operated'} by the organisation",
            r["counted"], r["lines"]) for r in rows], figure, _DP))
    if rows and not unplaced:
        working.append(_working("Consolidated Scope 1 of the run", [(
            f"{_name(r)}, at {_share_pct(r):g}%" if r["entity"] is not None else _name(r),
            r["consolidated"], r["lines"]) for r in rows], own_scope1, 6))
    return {
        "direct_emissions_tco2e": figure,
        "direct_emissions_basis": (
            f"the operator's: {_RULE} ({_LAW[scheme]}). Who operates each entity is its "
            f"operational control as the run froze it. The run itself is consolidated under "
            f"{(run.consolidation_approach or 'an approach not stated').replace('_', ' ')}, "
            f"and its own Scope 1 is run_consolidated_scope1_tco2e"),
        "direct_emissions_by_entity": [_shown(r) for r in rows],
        "run_consolidated_scope1_tco2e": own_scope1,
        "derivations": D.summarise(working),
        "blockers": [] if kg is not None else [
            f"the direct emissions are not known: {why}, and {_RULE} ({_LAW[scheme]}). "
            f"{remedy}"],
    }


def _frozen(db: Session, run) -> dict:
    return {r.entity_key: r for r in db.query(RunEntityBoundary).filter(
        RunEntityBoundary.run_id == run.id).order_by(RunEntityBoundary.id)}


def _by_entity(db: Session, run, frozen: dict) -> tuple:
    """(one row per entity with a Scope 1 line, the ids of lines that name none). Location
    lines only: a market line is a second view of the same activity."""
    found, unplaced = {}, []
    for line in db.query(EmissionLineItem).filter(
            EmissionLineItem.run_id == run.id, EmissionLineItem.method == "location",
            EmissionLineItem.scope == "1").order_by(EmissionLineItem.id):
        share = parse_detail(line.details).get("consolidation") or {}
        key, gross = share.get("entity_key"), share.get("gross_co2e")
        if key is None or gross is None:
            unplaced.append(line.id)
            continue
        row = found.setdefault(key, {"key": key, "entity": frozen.get(key), "gross": 0.0,
                                     "consolidated": 0.0, "lines": 0})
        row["gross"] += gross
        row["consolidated"] += line.co2e or 0.0
        row["lines"] += 1
    for key, row in found.items():
        weight, _, asserted = ((1.0, None, True) if key == "self" else
                               entity_weight("operational_control", row["entity"])
                               if row["entity"] is not None else (1.0, None, False))
        row["operated"] = bool(weight) if asserted else None
        # Nothing of nothing is known whoever operates it, and none of another operator's
        # emissions is 0 whatever they are.
        row["counted"] = (0.0 if row["gross"] == 0 or weight == 0 else
                          weight * row["gross"] if asserted else None)
    order = list(frozen)                    # the organisation itself, then its entities
    return sorted(found.values(), key=lambda r: order.index(r["key"])
                  if r["key"] in frozen else len(order)), unplaced


def _name(row) -> str:
    return row["entity"].entity_name if row["entity"] is not None else row["key"]


def _share_pct(row) -> Optional[float]:
    return (None if row["entity"] is None else round(100 * row["entity"].share_factor, 6))


def _shown(row) -> dict:
    def t(kg):
        return None if kg is None else round(kg / 1000.0, 6)
    counted = row["counted"]
    return {"entity": _name(row), "operated_by_the_organisation": row["operated"],
            "scope1_tco2e": t(row["gross"]), "counted_tco2e": t(counted),
            "left_out_tco2e": None if counted is None else t(row["gross"] - counted),
            "run_share_pct": _share_pct(row),
            "run_consolidated_tco2e": t(row["consolidated"])}


def _working(name: str, terms: list, stated: float, dp: int) -> dict:
    """The sum behind a stated figure, (label, kg, lines) each. A figure so small that its
    rounding is no small part of it is reproduced only with the rounding as a term."""
    d = D.Derivation(name, unit="tCO2e", operation=D.SUM, display_dp=dp)
    for label, kg, lines in terms:
        d.term(label, kg / 1000.0, count=lines)
    shown = d.build(stated)
    if not shown["reconciles"] and abs(shown.get("difference") or 1.0) <= 0.5 * 10 ** -dp:
        d.term(f"rounding to {dp} decimals", -shown["difference"])
        shown = d.build(stated)
    return shown


def _known(db: Session, run) -> bool:
    rows, unplaced = _by_entity(db, run, _frozen(db, run))
    return not unplaced and all(r["counted"] is not None for r in rows)


def _entities_with_scope1(db: Session, run) -> set:
    """The entities a run of the period would count a Scope 1 activity of now."""
    from .calc import activities_in_scope, scope_of
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id is not None else None)
    return {a.entity_id for a in activities_in_scope(db, run.organisation_id, period)
            if scope_of(a.scope, a.category)[0] == "1"}


def _unknown(db: Session, run, unknown: list, unplaced: list) -> tuple:
    """(why the figure is not known, the calls that make it known)."""
    whys, steps, asked = [], [], _entities_with_scope1(db, run)
    for r in unknown:
        e = r["entity"]
        if e is None or e.entity_id is None:
            whys.append(f"{_name(r)} is no entity of this organisation")
            continue
        whys.append(f"who operates {e.entity_name} is not asserted")
        now = db.get(ReportingEntity, e.entity_id)
        # A withdrawn one takes no correction, and is in no run computed from now on; one
        # with no Scope 1 activity left is one the next run need not know about.
        if (now is not None and now.withdrawn_at is None and now.id in asked
                and now.operational_control is None):
            steps.append(f"state who operates {e.entity_name} (POST /entities/{e.entity_id}"
                         f"/correct with operational_control true or false, and a reason, in "
                         f"the JSON body)")
    stray = attribute(db, run) if any(
        r["entity"] is None or r["entity"].entity_id is None for r in unknown) else None
    if unplaced:
        whys.append(f"{len(unplaced)} Scope 1 line(s) of the run do not say whose emissions "
                    f"they are")
    return "; ".join(whys), recompute_remedy(
        db, run, select="run_id", first="; ".join(steps + [stray] * bool(stray)) or None,
        clears=lambda r: _known(db, r))

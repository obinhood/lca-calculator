"""Whose emissions the EU/UK ETS direct figure counts, and at what share.

An emissions trading report is made by an installation's OPERATOR, for the whole of the
installation's emissions. Read for this rule: the operator is whoever operates or controls
the installation (Directive 2003/87/EC Art. 3(f); in the UK, whoever has control over its
operation, the Greenhouse Gas Emissions Trading Scheme Order 2020 art. 5); allowances are
surrendered against the installation's total verified emissions (the Directive's Art. 12(3));
and Regulation (EU) 2018/2066 Art. 5 and 20 has all of the installation's emissions
monitored. None of them mentions a share of ownership.

The MRV report publishes the run's CONSOLIDATED Scope 1. Measured, with 9,000 kWh of gas
burned at a plant held at 40% beside 6,000 kWh of the group's own, and ready in every case:

    the plant is operated by   equity share   financial control   operational control
    the organisation           1.758 t        1.099 t             2.747 t (the whole of it)
    its partner                1.758 t        1.099 t             1.099 t (none of it)

Only the last column is a figure an operator reports. It is the weight the one definition
gives under operational control (boundary.entity_weight), so that is what the run's own
share is compared with, whatever approach the run was consolidated under.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import EmissionLineItem, RunEntityBoundary
from .boundary import entity_weight
from .frozen import parse_detail

_BASIS = {
    "EU ETS": "Directive 2003/87/EC Art. 3(f) and 12(3), Regulation (EU) 2018/2066 Art. 5 "
              "and 20",
    "UK ETS": "Greenhouse Gas Emissions Trading Scheme Order 2020 art. 5, and Regulation "
              "(EU) 2018/2066 Art. 5 and 20 as it has effect in the UK",
}


def _entities_with_direct_emissions(db: Session, run) -> set:
    """The entity keys whose Scope 1 the run measured, before any share: an entity counted
    at 0% has no consolidated Scope 1, and may be a plant the organisation operates."""
    keys = set()
    for (details,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id == run.id, EmissionLineItem.method == "location",
            EmissionLineItem.scope == "1"):
        share = parse_detail(details).get("consolidation") or {}
        if share.get("gross_co2e"):
            keys.add(share.get("entity_key"))
    return keys


def operator_basis_gate(db: Session, run, *, scheme: str) -> Optional[str]:
    """Why the run's Scope 1 is not what the operator reports, or None.

    From FROZEN state only. An entity whose operational control is not asserted is refused
    too: whether its emissions are this operator's is then unknown, at any share. A run
    older than the boundary dimension weighted nothing and froze no entity, so it has no
    share to refuse.
    """
    keys = _entities_with_direct_emissions(db, run) - {"self", None}
    if not keys:
        return None
    found, unasserted = [], []
    for r in db.query(RunEntityBoundary).filter(
            RunEntityBoundary.run_id == run.id,
            RunEntityBoundary.entity_key.in_(keys)).order_by(RunEntityBoundary.id):
        whole_or_none, _, asserted = entity_weight("operational_control", r)
        if asserted and r.share_factor == whole_or_none:
            continue
        who = ("who operates it is not asserted" if not asserted else
               "operated by the organisation" if whole_or_none else "operated by another party")
        found.append(f"{r.entity_name} ({who}, counted at {100 * r.share_factor:.6g}%)")
        if not asserted:
            unasserted.append(r)
    if not found:
        return None
    steps = []
    if any(r.entity_id is None for r in unasserted):
        steps.append("attribute the activities that point at no entity of this organisation "
                     "(POST /activities/entity)")
    steps += [f"state who operates {r.entity_name} (POST /entities/{r.entity_id}/correct with "
              f"operational_control true or false, and a reason, in the JSON body)"
              for r in unasserted if r.entity_id is not None]
    switch = run.consolidation_approach != "operational_control"
    if switch:
        steps.append("set the consolidation approach to operational control (POST "
                     "/organisations/consolidation with approach=operational_control, and a "
                     "reason in the JSON body)")
    params = " and ".join(p for p in (
        f"reporting_period_id={run.reporting_period_id}" if run.reporting_period_id else "",
        f"gwp_set={run.gwp_set}" if run.gwp_set else "") if p)
    steps.append(f"compute the run (POST /calculate/run{' with ' + params if params else ''}) "
                 f"and pass it as run_id")
    return (
        f"the direct (Scope 1) figure is not an operator's: it counts {'; '.join(found)}. An "
        f"operator reports the whole of the emissions of an installation it operates and none "
        f"of another's, whatever share it owns ({_BASIS[scheme]}). To report it: "
        f"{'; '.join(steps)}"
        + (". The approach is the whole organisation's: draw this report before setting it "
           "back, which with the reason it had returns the group's other runs to the boundary "
           "they froze" if switch else ""))

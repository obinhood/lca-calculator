"""Whether the difference between two runs is stated as a change in emissions, or withheld.

`comparability.cross_run_gates` answers why two runs cannot be subtracted. SECR and ESRS E1
withhold the change on that answer (reports/comparative.py). GRI 305-5, ISO 14064-2 and
EcoVadis listed it as blockers and printed the difference all the same. Measured on 59c95f48,
with a plant that burnt 5,000 of 15,000 kWh of gas sold between the two years: a reduction of
0.9158 t, `is_reduction_location_based: true`, and "Measured reduction of 33.3%" among the
evidence, each beside the blocker saying that it is none. A figure on the page is quoted
without the blocker.

So a refused difference is null, with why, in the words the comparatives use: `status`,
`reason_code`, `reason`. Each run's own total is a fact of that run and is still stated.
"""
from typing import NamedTuple, Optional

from sqlalchemy.orm import Session

from .boundary import boundary_difference
from .run_integrity import boundary_gate, currency_gate, run_staleness

# How a figure that cannot be computed is reported: never a silent zero, which reads as
# "no change".
CANNOT_DETERMINE = "cannot_determine"


class Change(NamedTuple):
    """Why the change between two runs is withheld: `withheld` for every figure of it,
    `market_only` for the market-based one where the others stand."""
    withheld: list
    market_only: list
    reason_code: Optional[str]

    @property
    def market_withheld(self) -> list:
        return self.withheld + self.market_only

    def said(self) -> dict:
        return {"status": CANNOT_DETERMINE if self.withheld else "computed",
                "reason_code": self.reason_code,
                "reason": "; ".join(self.market_withheld) or None}

    def said_of_market(self) -> dict:
        return said_of("market_based", self.market_withheld)


def said_of(figure: str, withheld: list) -> dict:
    """`<figure>_status` and `<figure>_reason`, for one figure with reasons of its own."""
    return {f"{figure}_status": CANNOT_DETERMINE if withheld else "computed",
            f"{figure}_reason": "; ".join(withheld) or None}


def same_run(run_a, run_b, *, label_a: str, label_b: str, quantity: str, select_a: str,
             prefix: str = "") -> list:
    """Why a run cannot be its own base, or [] for two runs.

    GRI 305-5 and EcoVadis took the reporting run as its own base and stated a change of 0.0,
    ready to file: emissions said to be unchanged since a year nobody named. ISO 14064-2 and
    the comparatives refused it, each in its own words. No part of `cross_run_gates`: SBTi
    places the run a target was set on against that target, and in the base year the two are
    one run and the comparison is right."""
    if run_a.id != run_b.id:
        return []
    return [f"{prefix}the {label_a} run and the {label_b} run are the same run "
            f"(#{run_b.id}) — a run less itself is zero whatever was emitted, so {quantity} "
            f"would be a zero that nothing measured. Pass the run of another period as "
            f"{select_a}, or leave it out."]


def reporting_run_behind(db: Session, run, *, label: str, quantity: str,
                         select: str = "run_id") -> list:
    """Why the run a report is OVER is no longer its period's data, or its boundary, as they
    stand now; [] when it is.

    `cross_run_gates` leaves this to the report, which refuses its own run for it once, so it
    is no further blocker. It is a reason to withhold the change: with a bill of the reporting
    year loaded after the run, GRI, EcoVadis, SECR and ESRS E1 stated a change of 0.0 where
    the year's data shows a rise. Not asked of a run that cannot be compared with its data (an
    older fingerprint): the report warns of that and does not refuse it."""
    stale = run_staleness(db, run)["stale"] and currency_gate(
        db, run, label=label, quantity=quantity, select=select)
    return [r for r in (stale, boundary_gate(db, run, label=label, quantity=quantity)) if r]


def change_between(db: Session, run_a, run_b, refused: list, *, market_only: list = (),
                   behind: list = ()) -> Change:
    """What may be said of the change from `run_a` to `run_b`.

    `refused`: every reason the two cannot be subtracted (`same_run`, and `cross_run_gates`
    asked without the market-based total). `market_only`: those it returned besides when asked
    with it. `behind`: `reporting_run_behind`, for a change published today."""
    withheld = [*refused, *behind]
    if refused and run_a.id == run_b.id:
        code = "same_run"
    elif refused:
        # The one refusal that is a fact of the two years and no fault of either run: no
        # computation clears it (the comparatives' own code for it).
        code = ("ownership_changed" if len(refused) == 1
                and boundary_difference(db, run_a, run_b) == "moved" else "not_comparable")
    elif behind:
        code = "reporting_run_not_current"
    else:
        code = "market_based_not_comparable" if market_only else None
    return Change(withheld, list(market_only), code)

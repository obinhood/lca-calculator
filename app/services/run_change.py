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
from .prior_period import not_earlier, shared_days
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


def base_not_earlier(db: Session, base, run, *, label_a: str, label_b: str, measures: str,
                     published: str, select_a: str, prefix: str = "") -> list:
    """Why `base` is no earlier run that `run` can be measured from, or [].

    The comparatives' own question (`prior_period.not_earlier`). GRI 305-5 and EcoVadis did
    not ask it. Ready to file, each stated a change of 0.0 from the reporting run itself and
    from another run of its days, and with a later year as the base a rise as a reduction.
    Not asked here is what makes a comparative the year BEFORE: a base year may lie years
    back, and may run into the reporting year, which `counted_twice` says and nothing refuses.
    No part of `cross_run_gates`: the two scenarios of ISO 14064-2 cover the same days, and
    SBTi places the run a target was set on against that target."""
    why = not_earlier(db, base, run, label_a=label_a, label_b=label_b, measures=measures,
                      published=published)
    return [f"{prefix}{why}. Pass the run of an earlier period as {select_a}, or leave it "
            f"out."] if why else []


def counted_twice(db: Session, base, run, *, label_a: str, label_b: str,
                  prefix: str = "") -> list:
    """What a report warns of beside the change from an earlier `base`: the days in both."""
    both = shared_days(db, base, run, label_a=label_a, label_b=label_b)
    return [f"{prefix}{both}"] if both else []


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


def change_between(db: Session, run_a, run_b, refused: list, *, out_of_order: bool = False,
                   market_only: list = (), behind: list = ()) -> Change:
    """What may be said of the change from `run_a` to `run_b`.

    `refused`: every reason the two cannot be subtracted (`cross_run_gates`, asked without the
    market-based total), or with `out_of_order` the one `base_not_earlier` gave in its place.
    `market_only`: those it returned besides when asked with it. `behind`: what is wrong with
    `run_b` alone, for which its report refuses it (`reporting_run_behind`)."""
    withheld = [*refused, *behind]
    if refused and run_a.id == run_b.id:
        code = "same_run"
    elif refused and out_of_order:
        code = "not_a_prior_period"      # the comparatives' code for it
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

"""What spreading a certificate over its window buys: the hourly report's disclosure of
even apportionment (certificates.apportioned).

A certificate whose production window spans more than one hour does not say what it
produced in each of them, so the matcher spreads its energy at an EVEN RATE: each hour
takes the share of the window it covers (hourly_inputs). EnergyTag granular certificates
are issued per hour, so this is a tolerance for imperfect inputs, and it is an assumption
about a generation profile nobody measured: a day-long solar certificate is spread over
the night as well as the noon it was produced in.

WHAT THE REPORT USED TO SAY
Only a count, certificates.excluded.apportioned_multi_hour, in a block defined as the
certificates NEVER placed in the period, while such a certificate could supply every
matched kWh. One annual certificate against a day of load scored CFE 100% and 0 kg; the
same day's energy issued per hour on the plant's profile scored 33.3333% and 480 kg.
Whatever bound registration sets on a window's length, certificates stored before it
stay stored, an annual one among them, so nothing here assumes any length.

WHAT IT SAYS NOW
How many such certificates are placed in the period, and their energy in its hours; how
much of cfe.matched_kwh was drawn from them; the CFE score, matched kWh and market-based
total as published, beside the same period matched as if they did not exist, so a reader
sees what the assumption buys; and each certificate, longest window first, with the
number of hours it is spread over. The even rate stays the method behind the headline
figures; the comparison beside them is its disclosure.
"""
import math
from typing import Optional

from .hourly_allocation import _EPS_KWH
from .hourly_certificates import _kwh
from .hourly_finite import fsum, said

RULE = "even_rate_over_the_production_window"
_LISTED = 50

_WHAT = ("A certificate whose production window spans more than one hour does not say "
         "what it produced in each hour, so its energy is spread over the window at an "
         "even rate: each hour takes the share of the window it covers. That is an "
         "assumption about a generation profile nobody measured (a day-long solar "
         "certificate is spread over the night too), so it is quantified here. "
         "`certificates` and `kwh_in_period`: such certificates placed in the period, and "
         "their energy in its hours. ")
_NOTE = {
    "available": _WHAT + (
        "`matched_kwh`: the part of cfe.matched_kwh drawn from them. "
        "`with_apportioned_matching` is the report as published; "
        "`without_apportioned_matching` is the same period matched as if they did not "
        "exist, so the difference is what the assumption buys. Matched kWh and both CFE "
        "scores are over the load data that exists, as cfe's are; each total is the "
        "period's, withheld whenever emissions.hourly_market_based_kg_co2e would be. "
        "`listed`: each such certificate, longest window first. Its matched_kwh is an "
        "attribution: between certificates of equal intensity, the lower certificate id "
        "is drawn first (cfe.allocation.certificate_order), so which of them a match is "
        "put against follows registration order, while matched_kwh above does not."),
    "unavailable": _WHAT + (
        "Nothing is matched in a report that is not available (see cannot_match), so "
        "every matched figure, and the score and total with or without them, is None: "
        "not computed. Their energy in the period's hours is in "
        "in_hours_with_no_scored_load. `listed`: each such certificate, longest window "
        "first."),
    "unscoped": ("With no hour of the period to place a certificate in, whether any "
                 "certificate is spread over hours of it cannot be determined (see "
                 "period_cannot_be_scoped)."),
}


def _cfe(matched: float, load: float) -> Optional[float]:
    """100 x matched / load to 4 decimals. None with no load; NaN (published as null and
    listed in figures_not_finite) when either is not finite, since a share of a total
    too large to represent is unknown, never 0%."""
    if not (math.isfinite(matched) and math.isfinite(load)):
        return math.nan
    if load <= _EPS_KWH:
        return None
    pct = 100.0 * matched / load
    return round(pct if math.isfinite(pct) else 100.0 * (matched / load), 4)


def figures(run: dict, publish_total: bool) -> dict:
    """The CFE score, matched kWh and period total of one hourly_allocation run, as the
    report publishes them: the headline, and each side of the comparison."""
    return {
        "cfe_score_pct": _cfe(run["matched"], run["total_load"]),
        "matched_kwh": round(run["matched"], 6),
        "hourly_market_based_kg_co2e": (
            round(run["matched_emissions"] + run["unmatched_emissions"], 6)
            if publish_total else None),
    }


def without(run: dict, complete: bool) -> dict:
    """The comparison's side matched with no apportioned certificate, and why its total
    is withheld when it is: for coverage, as the headline's is, or because load the
    apportioned certificates had matched lies in an hour with no residual rate."""
    priced = run["unpriced_kwh"] <= _EPS_KWH
    out = figures(run, complete and priced)
    out["withheld_reason"] = (
        None if complete and priced
        else "Withheld as emissions.hourly_market_based_kg_co2e is: hour coverage is "
             "incomplete (see emissions.coverage_reason)." if not complete
        else f"Matched without them, {said(run['unpriced_kwh'])} kWh of unmatched "
             f"load is in hours with no published residual rate, and the grid average is "
             f"never substituted for it (it would understate), so this total is withheld.")
    return out


def block(placed: Optional[list], spent: Optional[dict] = None, matched: float = 0.0,
          headline: Optional[dict] = None, compared: Optional[dict] = None) -> dict:
    """certificates.apportioned.

    `placed` is hourly_inputs' list of the certificates placed in the period and spread
    over more than one hour, or None when the period has no hours to place one in.
    `spent` {certificate id: kWh drawn} and `matched` (their total) come from the
    published match. With `spent` None, as in a report that is not available, nothing
    was matched, so every matched figure is None: not computed, never zero.
    `headline` and `compared` are `figures` and `without`.
    """
    if placed is None:
        return {"rule": RULE, "certificates": None, "kwh_in_period": None,
                "matched_kwh": None, "with_apportioned_matching": None,
                "without_apportioned_matching": None, "listed": None,
                "note": _NOTE["unscoped"]}
    available = spent is not None
    spent = spent or {}
    ordered = sorted(placed, key=lambda c: (-c["hours_spread_over"], c["certificate_id"]))
    return {
        "rule": RULE,
        "certificates": len(placed),
        "kwh_in_period": _kwh(fsum(c["kwh_in_period"] for c in placed)),
        # Not computed, rather than zero, when nothing was matched at all.
        "matched_kwh": _kwh(matched) if available else None,
        "with_apportioned_matching": dict(headline) if available else None,
        "without_apportioned_matching": dict(compared) if available else None,
        "listed": [{
            "certificate": c["certificate"],
            "production_start": c["production_start"],
            "production_end": c["production_end"],
            "hours_spread_over": c["hours_spread_over"],
            "kwh_in_period": _kwh(c["kwh_in_period"]),
            "matched_kwh": (_kwh(spent.get(c["certificate_id"], 0.0)) if available
                            else None),
        } for c in ordered[:_LISTED]],
        "note": _NOTE["available" if available else "unavailable"],
    }

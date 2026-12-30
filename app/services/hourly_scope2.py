"""Hourly temporal matching for Scope 2 — the proposed GHG Protocol revision.

The revision under consultation would require energy attribute certificates to be
matched to consumption ON AN HOURLY BASIS and within physically deliverable
boundaries, plus a marginal-emissions-impact metric. This computes the hourly
figure as a PARALLEL method beside the annual location- and market-based totals.
It never rewrites them: `compute_co2e` is untouched, and an organisation with no
hourly data is unaffected in every respect.

WHY HOURLY IS A DIFFERENT NUMBER, NOT A REFINEMENT OF THE ANNUAL ONE
Annual market-based accounting nets a whole year: 100 MWh of surplus solar in June
cancels 100 MWh of grid draw in December, and the resulting figure can read zero
for an operation that ran on coal every winter night. Hourly matching forbids that
netting. Surplus in one hour NEVER carries to another — that single rule is the
entire reform, and it is why the hourly figure is typically far worse than the
annual one for the same portfolio and the same certificates. The one exception is a
certificate whose production window spans several hours: it is spread over them at
an even rate, so it can serve an hour it produced nothing in, and the report states
what that buys (certificates.apportioned, hourly_apportionment).

THREE THINGS THIS REFUSES TO DO
1. Treat an unmetered hour as a zero-load hour. An hour with no meter reading is
   missing, and a missing hour scored as "load 0, matched 0" would count as
   perfectly matched and drag every CFE score toward 100%. Coverage is counted per
   METER: every meter with a row in the period, and every registered meter active in
   it, is expected in every hour of it (hourly_coverage, hourly_meter_register; with no
   register the meter set is labelled not_verified). While any meter-hour is missing,
   the period's emissions total is WITHHELD: a missing meter-hour is unknown
   consumption, so the load that is there can only fall short of what the period
   emitted, and its sum is never published under the key a complete period uses.
   What that load does contribute, and the CFE score (a ratio over it, not a sum),
   are still reported, each labelled as covering only the load data that exists.
   A meter that drew nothing in an hour is completed with an explicit 0 kWh row: a
   zero is a statement, a gap is unknown.
2. Price unmatched load at the grid average. Unmatched market-based load takes the
   RESIDUAL intensity, which is always >= the average because other purchasers'
   attributes have been stripped out. Where no residual rate is published the hour
   is reported as unpriced — never silently substituted with the average, which
   would understate, the failure direction this platform privileges above all.
3. Move a certificate across a deliverability boundary on its own authority.
   Same-region is deliverable; anything else requires a declared link, and every
   rejected certificate is counted and reported rather than quietly dropped.

EVERY CERTIFICATE HELD IS ACCOUNTED FOR ONCE
Matched, surplus, rejected, produced in an hour with no load scored (whether it would
have matched is unknown, so it is none of the first three), or never placed in an hour
of the period. The report checks that these add up to the certificates held and does
not show the breakdown when they do not (hourly_certificates). A report that is not
available lists and checks them too: none can be matched with no load to match against.
"""
import json

from sqlalchemy.orm import Session

from ..models import Organisation, ReportingPeriod
from .dates import stored_day
# Reading stored rows into hours lives in hourly_inputs, and time-key parsing in
# hourly_time; their names are re-exported because callers and tests have always
# imported them from here.
from .hourly_inputs import (  # noqa: F401
    _certificates_by_hour, _intensities, _load_by_hour, _region, deliverable_regions,
)
from .hourly_time import (  # noqa: F401
    _hour_key, _hours_between, _on_the_hour, _parse_hour, _parse_instant, hour_start_key,
    period_hours,
)
# Which meter-hours of the period have load, and the wording of every coverage refusal.
from .hourly_coverage import (
    COVERS, cfe_coverage_note, coverage_reason, coverage_warning, listed, meter_coverage,
    runs_not_in,
)
# Certificates in hours with no load scored, and the check that every one is counted once
# (an unavailable report's too).
from .hourly_certificates import (
    held as certificates_held, in_unscored_hours, reconcile, unavailable,
)
# Which meters the organisation HAS, so a meter that sent nothing is still expected.
from .hourly_meter_register import (
    annotate, check as check_register, labels, unavailable_coverage, unscoped_labels,
)
# Spending each hour's certificates against its load, in the stated order.
from .hourly_allocation import (
    CERTIFICATE_ORDER, NOTE as ALLOCATION_NOTE, REGION_ORDER, _EPS_KWH, allocate,
)
# A total too large for a double is published as null, with the reason, never a 500.
from .hourly_finite import publish
# What spreading a multi-hour certificate over its window buys, published beside it.
from .hourly_apportionment import (
    block as apportioned_block, figures, without as without_apportioned,
)
# The certificates whose retirement counts in no period's report, and what to do of them;
# and those retired for a frozen period that the one asked for restates.
from .hourly_retirements import block as retired_for_no_period, for_restated

# v2: a multi-hour certificate's apportionment is quantified (certificates.apportioned)
# instead of counted under `excluded`, and certificates are spent in a stated order.
# v3: certificates retired for a frozen period of the same dates count in the one that
# restates it (certificates.retired_for_restated_periods), where v2 matched none of them.
HOURLY_SCOPE2_VERSION = "s2h-v3"

# Certificates whose production window spans more than one hour are apportioned at an
# EVEN RATE over the window: each hour takes the fraction of the window it covers (for
# an hour-aligned window, an equal share per hour). EnergyTag granular certificates are
# issued per hour, so this is a tolerance for imperfect inputs rather than the expected
# case, and even apportionment is an assumption about a generation profile nobody
# measured. So it is quantified, not just counted: certificates.apportioned gives the
# kWh it places and matches, and the CFE score and total with and without it.


def match(db: Session, organisation_id: int, period_id: int) -> dict:
    """Hour-by-hour certificate matching over one reporting period.

    Returns the CFE score and the matched/unmatched split over the hours that have
    load data, the hourly market-based emissions total (withheld unless every hour of
    the period has load data and is priced), hour coverage, every reason a certificate
    did not count, and a checked account of every certificate held. A figure too large
    for a double is null, and every report says which (figures_not_finite).
    """
    return publish(_match(db, organisation_id, period_id))


def _match(db: Session, organisation_id: int, period_id: int) -> dict:
    org = db.get(Organisation, organisation_id)
    period = db.query(ReportingPeriod).filter(
        ReportingPeriod.id == period_id,
        ReportingPeriod.organisation_id == organisation_id).first()
    if period is None:
        return {"available": False,
                "reason": f"reporting period {period_id} not found for this organisation",
                **unscoped_labels("not_found"),
                "certificates": unavailable(db, organisation_id, period_id,
                                            unscoped="not_found")}

    scope = period_hours(period)
    if scope is None:
        return {"available": False, "period_id": period_id,
                "reason": "the reporting period has no usable start/end date; hourly "
                          "matching cannot be scoped without one",
                **unscoped_labels("no_dates"),
                "certificates": unavailable(db, organisation_id, period_id,
                                            unscoped="no_dates")}
    start, end = scope

    loads, points, unreadable, load_quality, ambiguous, held = _load_by_hour(
        db, organisation_id, start, end)
    ambiguous_rows = [a for h in sorted(ambiguous) for a in ambiguous[h]]
    if not loads:
        # No hour is scored, but the period has hours: the register still says which
        # meters were expected in it, and the reason names each one that sent nothing.
        reg = check_register(db, organisation_id, start, end, held, unreadable)
        return {"available": False, "period_id": period_id,
                "reason": " ".join(filter(None, (
                    ("every hour of load data in this period is withheld as "
                     "ambiguous (see ambiguous_load); nothing can be scored until "
                     "each meter-hour is stored once, on the hour, under one "
                     "id — and two different meters whose ids may be rewrites "
                     "of each other are renamed apart") if ambiguous
                    else (f"no readable hourly load data for this period; "
                          f"{len(unreadable)} stored load row(s) have an hour_start "
                          f"that cannot be read and may belong to it (see "
                          f"malformed_load).") if unreadable
                    else ("no hourly load data for this period; an hourly Scope 2 "
                          "figure cannot be derived from annual consumption."),
                    reg["reason"]))),
                "malformed_load_rows": len(unreadable),
                "malformed_load": unreadable[:50],
                "ambiguous_hours": len(ambiguous),
                "ambiguous_load": ambiguous_rows[:50],
                **labels(reg),
                "hour_coverage": unavailable_coverage(reg),
                "certificates": unavailable(db, organisation_id, period_id, start, end,
                                            ambiguous)}

    certs, cert_exclusions, unplaced = _certificates_by_hour(
        db, organisation_id, period_id, start, end)
    intensity, intensity_unusable = _intensities(db, start, end, organisation_id)
    links = deliverable_regions(db, organisation_id)
    load_regions = {r for (_, r) in loads}

    # Every hour's ledger, spent in the stated order (hourly_allocation).
    got = allocate(loads, certs, links, intensity, intensity_unusable)
    total_load, per_hour = got["total_load"], got["per_hour"]
    matched_emissions, unmatched_emissions = got["matched_emissions"], got["unmatched_emissions"]
    unpriced_kwh, unpriced_hours = got["unpriced_kwh"], got["unpriced_hours"]
    intensity_in_pieces = got["intensity_in_pieces"]
    residual_missing_regions = got["residual_missing_regions"]
    cross_region_matched_kwh = got["cross_region_matched_kwh"]
    hours_fully_matched = got["hours_fully_matched"]
    matched_total, surplus_kwh = got["matched"], got["surplus"]
    rejected_undeliverable_kwh = got["rejected"]
    loaded_hours = {h for (h, _) in loads}
    hours_with_load = len(loaded_hours)
    expected_hours = int((end - start).total_seconds() // 3600)
    # Every meter with a row in the period is expected in every hour of it: an hour one
    # meter reported still lacks the others' load. A load row whose hour cannot be read
    # is consumption in an unknown hour — this period's or another's — so every meter
    # may have every hour and the total still be short.
    hour_keys = _hours_between(start, end)
    reg = check_register(db, organisation_id, start, end, held, unreadable)
    meters = meter_coverage(hour_keys, reg["held"], ambiguous)
    annotate(meters, reg)
    meter_set = labels(reg)
    meters_short = [m for m in meters if not m["complete"]]
    complete = hours_with_load >= expected_hours and not unreadable and not meters_short
    meter_hours = sum(m["hours_present"] for m in meters)
    # Hours no meter reported at all. Ambiguous hours have data: see ambiguous_load.
    runs_without_data = runs_not_in(hour_keys, loaded_hours | ambiguous.keys())

    priced = unpriced_kwh <= _EPS_KWH
    # The period's total needs BOTH. Unpriced: an hour's unmatched load has no residual
    # rate. Incomplete: a meter has no row in some hour, or a row cannot be read or placed.
    # Either way the sum of what is known can only fall short of what the period emitted.
    publish_total = complete and priced
    headline = figures(got, publish_total)
    cfe_pct = headline["cfe_score_pct"]
    # The same period matched as if no certificate were spread over more than one hour.
    compared = without_apportioned(
        allocate(loads, certs, links, intensity, intensity_unusable,
                 leave_out_apportioned=True) if unplaced["apportioned"] else got, complete)

    out = {
        "available": True,
        "version": HOURLY_SCOPE2_VERSION,
        "organisation": {"id": organisation_id, "name": org.name if org else None},
        # The days scoped, whatever legacy text a filed run keeps the period's dates in.
        "period": {"id": period.id, "label": period.label,
                   "start_date": stored_day(period.start_date),
                   "end_date": stored_day(period.end_date)},
        "cfe": {
            # Every figure in this block is over the load data that exists. The score is
            # a ratio, so it is still reported when meter-hours are missing: the part of
            # the period it describes is stated rather than implied, and a partial
            # period is never presented as the period's score.
            "covers": COVERS,
            "covers_the_whole_period": complete,
            **meter_set,
            "cfe_score_pct": cfe_pct,
            "matched_kwh": headline["matched_kwh"],
            "unmatched_kwh": round(total_load - matched_total, 6),
            "total_load_kwh": round(total_load, 6),
            "hours_fully_matched": hours_fully_matched,
            "hours_with_load": hours_with_load,
            "hours_in_period": expected_hours,
            "meter_hours_with_load_data": meter_hours,
            "meter_hours_expected": len(meters) * expected_hours,
            "coverage_note": None if complete else cfe_coverage_note(
                meter_hours, len(meters), expected_hours, unreadable),
            "hours_fully_matched_basis": (
                "Counts HOURS, not (hour, region) buckets: an hour counts only when "
                "EVERY region's load in it was matched."),
            "allocation": {
                "ledger": "depleting_per_hour",
                "order": list(REGION_ORDER),
                # Within one hour and region: which certificate is spent first.
                "certificate_order": list(CERTIFICATE_ORDER),
                "note": ALLOCATION_NOTE,
            },
            "note": "Hourly carbon-free-energy score: matched kWh over consumed kWh, "
                    "computed hour by hour. Surplus in one hour never offsets a "
                    "deficit in another — that restriction IS the reform, and it is "
                    "why this figure is normally well below an annual matched claim. "
                    "The exception is a certificate whose production window spans "
                    "several hours: it is spread over them at an even rate, an "
                    "assumption about when it produced, so it can serve an hour it "
                    "produced nothing in. certificates.apportioned states how much of "
                    "the match rests on that, and the score and total without it.",
        },
        "emissions": {
            # The PERIOD's total, so it needs every hour of the period: see
            # coverage_reason and unpriced_reason for why it is None, or
            # `not_finite`, added by hourly_finite when it is too large for a double.
            "hourly_market_based_kg_co2e": headline["hourly_market_based_kg_co2e"],
            **meter_set,
            "coverage_reason": None if complete else coverage_reason(
                meters, expected_hours, ambiguous, unreadable,
                reg["standing"] is not None, reg["reason"]),
            # What the load data that exists contributes. Not called "components" of
            # the total: while the total is withheld they compose nothing, and adding
            # them up gives the meter-hours with data, never the period.
            "hours_with_load_data": {
                "covers": COVERS,
                "hours": hours_with_load,
                "hours_in_period": expected_hours,
                "meter_hours": meter_hours,
                "meter_hours_expected": len(meters) * expected_hours,
                "matched_kg_co2e": round(matched_emissions, 6),
                # Unmatched load times its hour's residual rate. Unpriced kWh (no
                # residual) is in neither figure; it is counted in unpriced_kwh.
                "unmatched_at_residual_kg_co2e": round(unmatched_emissions, 6),
                "sum_is_the_period_total": publish_total,
                **meter_set,
                "note": "Over the load data that exists only. The two figures sum to "
                        "the period's total only when sum_is_the_period_total is true, "
                        "and then hourly_market_based_kg_co2e already carries it. "
                        "Otherwise their sum leaves out every missing meter-hour and "
                        "every unpriced kWh, so it understates the period.",
            },
            "priced_completely": priced,
            "unpriced_kwh": round(unpriced_kwh, 6),
            "unpriced_hours": len(unpriced_hours),
            "unpriced_reason": (
                "Unmatched load in these hours has no published RESIDUAL intensity. "
                "The grid average is deliberately NOT substituted: residual is always "
                ">= average, so the substitution would understate the figure. The "
                "hourly emissions total is withheld until every hour is priced."
            ) if not priced else None,
            "residual_gaps": sorted(residual_missing_regions),
            "intensity_rows_not_on_an_hour": intensity_unusable["not_on_an_hour"],
            # Hours left unpriced because their intensity was stored in pieces ("00:00"
            # and "00:30"): neither piece is the hour's rate.
            "intensity_stored_in_pieces": intensity_in_pieces[:50],
            "intensity_rows_unparseable": [
                u for u in intensity_unusable["unparseable"]
                if u["grid_region"] in load_regions][:50],
        },
        "hour_coverage": {
            "hours_in_period": expected_hours,
            "hours_with_load_data": hours_with_load,
            "complete": complete,
            **meter_set,
            # Which meters exist: the register, or `not_verified` without one.
            "meter_register": reg["block"],
            # Hours with no load at all, as runs of consecutive hours. Ambiguous hours
            # have data and are listed in ambiguous_load, not here.
            "hours_without_load_data": sum(r["hours"] for r in runs_without_data),
            "runs_without_load_data": runs_without_data[:50],
            # Every meter with a row in the period, and every registered meter active
            # in it (at 0 hours if it sent nothing), short meters first: present of
            # expected hours, and the runs it has no row in. A meter that drew nothing
            # in an hour is completed with a 0 kWh row; a missing row is unknown.
            "meters_total": len(meters),
            "meters_short": len(meters_short),
            "meters": listed(meters),
            "meter_hours_with_load_data": meter_hours,
            "meter_hours_expected": len(meters) * expected_hours,
            "malformed_load_rows": len(unreadable),
            "malformed_load": unreadable[:50],
            "ambiguous_hours": len(ambiguous),
            "ambiguous_load": ambiguous_rows[:50],
            "metering_points": sorted(points),
            "load_quality": {
                "estimated_kwh": round(load_quality["estimated_kwh"], 6),
                "flag_capable_kwh": round(load_quality["flag_capable_kwh"], 6),
                "estimation_unknown_kwh": round(load_quality["estimation_unknown_kwh"], 6),
                "note": "flag_capable_kwh is load from a source that CAN flag estimation "
                        "(Green Button); estimated_kwh is the part of it the utility did "
                        "flag (ReadingQuality 8/9): used as billed, but not a meter "
                        "reading. estimation_unknown_kwh came from a source that cannot "
                        "flag estimation (CSV) — unknown, not actual. The first and last "
                        "sum to the load.",
            },
            "warning": coverage_warning(hours_with_load, expected_hours, ambiguous,
                                        unreadable, meters, reg["warning"]),
        },
        "deliverability": {
            # Both figures are walked over the hours with load scored, as the CFE
            # block is: a certificate in an hour with no load scored is in neither.
            "covers": COVERS,
            "covers_applies_to": ["cross_region_matched_kwh", "rejected_undeliverable_kwh"],
            "covers_the_whole_period": complete,
            **meter_set,
            "declared_links": {k: sorted(v) for k, v in sorted(links.items())},
            "cross_region_matched_kwh": round(cross_region_matched_kwh, 6),
            "rejected_undeliverable_kwh": round(rejected_undeliverable_kwh, 6),
            "note": "Same-region supply is deliverable implicitly; anything else needs "
                    "a declared link. Rejected certificate energy is reported, not "
                    "silently dropped. Both figures are over the hours with load data: "
                    "a certificate produced in an hour with no load scored is neither "
                    "matched nor rejected, and is counted in "
                    "certificates.in_hours_with_no_scored_load.",
        },
        "certificates": {
            # `covers` is the surplus figure's. `excluded` counts certificates never
            # placed in an hour of the period; `apportioned` those placed in it by
            # spreading a multi-hour window; the two blocks below state their own.
            "covers": COVERS,
            "covers_applies_to": ["surplus_kwh_not_carried_forward"],
            "covers_the_whole_period": complete,
            **meter_set,
            "excluded": cert_exclusions,
            # Which of those are claimed in no period's report at all, by certificate.
            "retired_for_no_period": retired_for_no_period(
                db, organisation_id, cert_exclusions, unplaced["retired_not_placed"],
                start, end),
            "retired_for_restated_periods": for_restated(unplaced["from_restated"]),
            "apportioned": apportioned_block(
                unplaced["apportioned"], got["spent_apportioned"],
                got["apportioned_matched"], headline, compared),
            "surplus_kwh_not_carried_forward": round(surplus_kwh, 6),
            "surplus_note": "Certificate energy exceeding the load data in its own hour. "
                            "Under ANNUAL market-based accounting this would have offset "
                            "a deficit in some other hour; hourly matching forbids that, "
                            "and this is the quantity the difference rests on. A "
                            "certificate produced in an hour with no load scored is not "
                            "surplus: see in_hours_with_no_scored_load.",
            "coverage_note": None if complete else (
                "surplus_kwh_not_carried_forward is over the load data that exists. In "
                "an hour where a meter has no load data, that meter's missing load could "
                "have used some of it, so the hour's real surplus may be smaller (see "
                "hour_coverage.meters)."),
            "in_hours_with_no_scored_load": in_unscored_hours(certs, loaded_hours, ambiguous),
        },
        "hours": per_hour,
    }
    # Every certificate held, accounted for once: the published figures above, added up
    # against the stored certificates and shown only if they reproduce them.
    out["certificates"]["reconciliation"] = reconcile(
        out, *certificates_held(db, organisation_id), unplaced)
    return out

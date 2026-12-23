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
annual one for the same portfolio and the same certificates.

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
import math
from datetime import timedelta

from sqlalchemy.orm import Session

from ..models import Organisation, ReportingPeriod
# Reading stored rows into hours lives in hourly_inputs, and time-key parsing in
# hourly_time; their names are re-exported because callers and tests have always
# imported them from here.
from .hourly_inputs import (  # noqa: F401
    _certificates_by_hour, _intensities, _load_by_hour, _region, deliverable_regions,
)
from .hourly_time import (  # noqa: F401
    _hour_key, _hours_between, _on_the_hour, _parse_hour, _parse_instant, hour_start_key,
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

HOURLY_SCOPE2_VERSION = "s2h-v1"

# Certificates whose production window spans more than one hour are apportioned at an
# EVEN RATE over the window: each hour takes the fraction of the window it covers (for
# an hour-aligned window, an equal share per hour). EnergyTag granular certificates are issued
# per hour, so this is a tolerance for imperfect inputs rather than the expected
# case — and it is disclosed per statement, because even apportionment is an
# assumption about a generation profile nobody measured.
_EPS_KWH = 1e-9


def match(db: Session, organisation_id: int, period_id: int) -> dict:
    """Hour-by-hour certificate matching over one reporting period.

    Returns the CFE score and the matched/unmatched split over the hours that have
    load data, the hourly market-based emissions total (withheld unless every hour of
    the period has load data and is priced), hour coverage, every reason a certificate
    did not count, and a checked account of every certificate held.
    """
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

    start = _parse_hour(period.start_date)
    end_day = _parse_hour(period.end_date)
    if start is None or end_day is None:
        return {"available": False, "period_id": period_id,
                "reason": "the reporting period has no usable start/end date; hourly "
                          "matching cannot be scoped without one",
                **unscoped_labels("no_dates"),
                "certificates": unavailable(db, organisation_id, period_id,
                                            unscoped="no_dates")}
    # ReportingPeriod.end_date is an INCLUSIVE day; the hour window runs to the end
    # of that day.
    end = end_day + timedelta(days=1)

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

    total_load = 0.0
    # Certificate energy is summed with fsum: the reconciliation checks these figures
    # against the certificates held to publication precision, and a running float sum
    # over a year of hours drifts by more than that on a large holding. Surplus is
    # supply unused in its own hour, reported because it is exactly what annual
    # netting would have (wrongly) allowed to offset a deficit in some other hour.
    matched_parts, surplus_parts, rejected_parts = [], [], []
    matched_emissions = unmatched_emissions = 0.0
    unpriced_kwh = 0.0
    unpriced_hours = set()
    intensity_in_pieces = []
    residual_missing_regions = set()
    cross_region_matched_kwh = 0.0
    hours_fully_matched = 0
    per_hour = []

    # ONE LEDGER PER HOUR, DEPLETED AS IT IS DRAWN ON.
    #
    # The pool used to be rebuilt independently for every (hour, region) load row and
    # never depleted, so a certificate deliverable to two regions was counted in full
    # against BOTH of their loads in the same hour: 100 kWh of certificates matched
    # 200 kWh of load, and the CFE score read 100% where the honest answer was 50%.
    # That is annual netting reintroduced across space instead of time, inside the one
    # method whose entire purpose is to forbid netting.
    #
    # ALLOCATION ORDER IS A DISCLOSED ASSUMPTION, not an implementation detail: when two
    # load regions compete for one certificate, somebody has to lose, and who loses moves
    # the reported figures. Own-region load is served first (a certificate issued where
    # the load sits is consumed there before being exported), then deliverable imports in
    # a deterministic region order. Both passes are stated in the payload.
    for hour in sorted({h for (h, _) in loads}):
        ledger = {}
        for (chour, cregion), items in certs.items():
            if chour == hour:
                ledger.setdefault(cregion, []).extend(
                    {"kwh": i["kwh"], "rate": i["kg_co2e_per_kwh"]} for i in items)

        regions = sorted(r for (h, r) in loads if h == hour)
        remaining = {r: loads[(hour, r)] for r in regions}
        matched_by = {r: 0.0 for r in regions}
        emissions_by = {r: 0.0 for r in regions}
        cross_by = {r: 0.0 for r in regions}
        available_by = {r: 0.0 for r in regions}
        for r in regions:
            servable = {r} | links.get(r, set())
            available_by[r] = sum(i["kwh"] for cr, its in ledger.items()
                                  if cr in servable for i in its)
            total_load += remaining[r]

        def _draw(region, cert_region):
            """Move kWh out of one region's remaining supply into one region's load."""
            need = remaining[region]
            for item in ledger.get(cert_region, []):
                if need <= _EPS_KWH:
                    break
                take = min(need, item["kwh"])
                if take <= _EPS_KWH:
                    continue
                item["kwh"] -= take
                need -= take
                matched_by[region] += take
                emissions_by[region] += take * item["rate"]
                if cert_region != region:
                    cross_by[region] += take
            remaining[region] = need

        for r in regions:                       # pass 1: own region
            _draw(r, r)
        for r in regions:                       # pass 2: deliverable imports
            for cregion in sorted(links.get(r, set())):
                if cregion != r:
                    _draw(r, cregion)

        # Certificates in regions that could not serve ANY load this hour, plus whatever
        # nobody drew. Surplus never carries to another hour — that restriction is the
        # reform — and it is reported because it is exactly what annual netting would
        # have allowed to offset some other hour's deficit.
        deliverable_to_someone = set()
        for r in regions:
            deliverable_to_someone |= {r} | links.get(r, set())
        for cregion, its in ledger.items():
            (surplus_parts if cregion in deliverable_to_someone
             else rejected_parts).extend(i["kwh"] for i in its)

        if regions and all(remaining[r] <= _EPS_KWH for r in regions) \
                and any(loads[(hour, r)] > _EPS_KWH for r in regions):
            # Counts HOURS, not (hour, region) buckets: an hour is fully matched only
            # when every region's load in it was matched.
            hours_fully_matched += 1

        for r in regions:
            load_kwh = loads[(hour, r)]
            matched = matched_by[r]
            unmatched = remaining[r]
            matched_parts.append(matched)
            cross_region_matched_kwh += cross_by[r]
            matched_emissions += emissions_by[r]

            info = intensity.get((hour, r))
            residual = (info or {}).get("residual")
            if unmatched > _EPS_KWH:
                if residual is None:
                    # NEVER substitute the average here: residual >= average always, so
                    # falling back would understate. The hour is reported as unpriced.
                    unpriced_kwh += unmatched
                    unpriced_hours.add(hour)
                    pieces = intensity_unusable["sub_hourly"].get((hour, r))
                    if pieces:
                        intensity_in_pieces.append(
                            {"hour": hour, "grid_region": r, "stored_as": pieces})
                    residual_missing_regions.add(
                        f"{r} (intensity stored for parts of an hour)" if pieces
                        else f"{r} (no residual rate)" if info is not None
                        else f"{r} (only the sample data's rate, which prices only the "
                             f"sample's own load)"
                        if (hour, r) in intensity_unusable["sample_only"]
                        else f"{r} (no intensity row)")
                else:
                    unmatched_emissions += unmatched * residual

            per_hour.append({
                "hour": hour, "grid_region": r,
                "load_kwh": round(load_kwh, 6),
                # What COULD have served this region's load. Two regions served by
            # one certificate both see it here, so this column may sum to more than
            # the certificates that exist; matched_kwh is the spend and never does.
            "certificates_available_kwh": round(available_by[r], 6),
                "matched_kwh": round(matched, 6),
                "unmatched_kwh": round(unmatched, 6),
                "cross_region_matched_kwh": round(cross_by[r], 6),
                "residual_kg_co2e_per_kwh": residual,
                "unpriced": unmatched > _EPS_KWH and residual is None,
            })

    matched_total = math.fsum(matched_parts)
    surplus_kwh = math.fsum(surplus_parts)
    rejected_undeliverable_kwh = math.fsum(rejected_parts)
    loaded_hours = {h for (h, _) in loads}
    hours_with_load = len(loaded_hours)
    expected_hours = int((end - start).total_seconds() // 3600)
    # Every meter with a row in the period is expected in every hour of it: an hour one
    # meter reported still lacks the others' load. A load row whose hour cannot be read
    # is consumption in an unknown hour — this period's or another's — so every meter
    # may have every hour and the total still be short.
    period_hours = _hours_between(start, end)
    reg = check_register(db, organisation_id, start, end, held, unreadable)
    meters = meter_coverage(period_hours, reg["held"], ambiguous)
    annotate(meters, reg)
    meter_set = labels(reg)
    meters_short = [m for m in meters if not m["complete"]]
    complete = hours_with_load >= expected_hours and not unreadable and not meters_short
    meter_hours = sum(m["hours_present"] for m in meters)
    # Hours no meter reported at all. Ambiguous hours have data: see ambiguous_load.
    runs_without_data = runs_not_in(period_hours, loaded_hours | ambiguous.keys())

    cfe_pct = round(100.0 * matched_total / total_load, 4) if total_load > _EPS_KWH else None
    priced = unpriced_kwh <= _EPS_KWH
    # The period's total needs BOTH. Unpriced: an hour's unmatched load has no residual
    # rate. Incomplete: a meter has no row in some hour, or a row cannot be read or placed.
    # Either way the sum of what is known can only fall short of what the period emitted.
    publish_total = complete and priced

    out = {
        "available": True,
        "version": HOURLY_SCOPE2_VERSION,
        "organisation": {"id": organisation_id, "name": org.name if org else None},
        "period": {"id": period.id, "label": period.label,
                   "start_date": period.start_date, "end_date": period.end_date},
        "cfe": {
            # Every figure in this block is over the load data that exists. The score is
            # a ratio, so it is still reported when meter-hours are missing: the part of
            # the period it describes is stated rather than implied, and a partial
            # period is never presented as the period's score.
            "covers": COVERS,
            "covers_the_whole_period": complete,
            **meter_set,
            "cfe_score_pct": cfe_pct,
            "matched_kwh": round(matched_total, 6),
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
                "order": ["own_region_load_first", "deliverable_imports_by_region_name"],
                "note": "Within an hour a certificate is spent ONCE. When two load "
                        "regions can both be served by the same certificate, own-region "
                        "load draws on it first and deliverable imports follow in a "
                        "deterministic region order. Who wins moves the reported figures, "
                        "so the rule is disclosed rather than left in the code. Surplus "
                        "never carries to another hour.",
            },
            "note": "Hourly carbon-free-energy score: matched kWh over consumed kWh, "
                    "computed hour by hour. Surplus in one hour never offsets a "
                    "deficit in another — that restriction IS the reform, and it is "
                    "why this figure is normally well below an annual matched claim.",
        },
        "emissions": {
            # The PERIOD's total, so it needs every hour of the period: see
            # coverage_reason and unpriced_reason for why it is None.
            "hourly_market_based_kg_co2e": (
                round(matched_emissions + unmatched_emissions, 6) if publish_total
                else None),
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
            # placed in an hour of the period; the two blocks below state their own.
            "covers": COVERS,
            "covers_applies_to": ["surplus_kwh_not_carried_forward"],
            "covers_the_whole_period": complete,
            **meter_set,
            "excluded": cert_exclusions,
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

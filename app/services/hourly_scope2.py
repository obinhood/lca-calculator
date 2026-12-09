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
   perfectly matched and drag every CFE score toward 100%. Hour coverage is
   reported, and while it is incomplete the period's emissions total is WITHHELD:
   a missing hour is unknown consumption, so the hours that have data can only
   fall short of what the period emitted, and their sum is never published under
   the key a complete period uses. What those hours do contribute, and the CFE score (a
   ratio over them, not a sum), are still reported, each labelled as covering only
   the hours with load data.
2. Price unmatched load at the grid average. Unmatched market-based load takes the
   RESIDUAL intensity, which is always >= the average because other purchasers'
   attributes have been stripped out. Where no residual rate is published the hour
   is reported as unpriced — never silently substituted with the average, which
   would understate, the failure direction this platform privileges above all.
3. Move a certificate across a deliverability boundary on its own authority.
   Same-region is deliverable; anything else requires a declared link, and every
   rejected certificate is counted and reported rather than quietly dropped.
"""
import json
from datetime import timedelta
from typing import Optional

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

HOURLY_SCOPE2_VERSION = "s2h-v1"

# Certificates whose production window spans more than one hour are apportioned at an
# EVEN RATE over the window: each hour takes the fraction of the window it covers (for
# an hour-aligned window, an equal share per hour). EnergyTag granular certificates are issued
# per hour, so this is a tolerance for imperfect inputs rather than the expected
# case — and it is disclosed per statement, because even apportionment is an
# assumption about a generation profile nobody measured.
_EPS_KWH = 1e-9


def _coverage_warning(hours_with_load: int, expected_hours: int, ambiguous: dict,
                      unreadable: list) -> Optional[str]:
    """Why hour coverage is incomplete, or None. Unreadable rows are NAMED (meter,
    spelling, kWh): a count alone does not tell the reader which figure is missing."""
    parts = []
    if hours_with_load < expected_hours:
        parts.append(
            f"Load data covers {hours_with_load} of {expected_hours} hours. An unmetered "
            f"hour is MISSING, not a zero-load hour — scoring it as 'load 0, matched 0' "
            f"would count as perfectly matched and inflate the CFE score. This score "
            f"describes only the metered hours.")
        if ambiguous:
            parts.append(
                f"{len(ambiguous)} of the missing hours have load data that is withheld "
                f"as ambiguous (see ambiguous_load): a meter-hour stored more than once, "
                f"a row that does not start on a UTC hour, or an hour held under two "
                f"ids one of which may be a rewrite of the other ('007' and '7', '1001' "
                f"and '1001.0'). It is neither summed nor guessed. Two different meters "
                f"so named are withheld too: rename one to be counted.")
    if unreadable:
        named = "; ".join(f"meter {u['metering_point']!r} at {u['stored_as']!r} "
                          f"({u['kwh']} kWh)" for u in unreadable[:10])
        more = f"; and {len(unreadable) - 10} more" if len(unreadable) > 10 else ""
        parts.append(
            f"{len(unreadable)} stored load row(s) have an hour_start that cannot be "
            f"read, so the hour each belongs to is unknown and its kWh is in no hour of "
            f"any period: {named}{more} (see malformed_load). Coverage is incomplete "
            f"until each is corrected or deleted (DELETE /hourly/loads/{{id}}).")
    return " ".join(parts) or None


# The CFE block and the emissions block's hours_with_load_data say in this field that
# their figures are computed over the hours that have load data and nothing else.
# (deliverability and certificates are walked over the same hours and are not yet
# labelled: a certificate produced in an hour with no load data is in neither.)
_COVERS = "hours_with_load_data"


def _runs_without_load_data(start, end, loaded: set, ambiguous: dict) -> list:
    """The period's hours with no load data at all, as runs of consecutive hours.

    An hour whose load is withheld as ambiguous HAS data — it is named in
    ambiguous_load instead — so it is not in these runs.
    """
    runs, run = [], None
    for key in _hours_between(start, end):
        if key in loaded or key in ambiguous:
            run = None
            continue
        if run is None:
            run = {"from": key, "to": key, "hours": 0}
            runs.append(run)
        run["to"] = key
        run["hours"] += 1
    return runs


def _coverage_reason(hours_with_load: int, expected_hours: int, runs: list,
                     ambiguous: dict, unreadable: list) -> str:
    """Why the period's emissions total is withheld for coverage, naming the hours.

    Called only when coverage is incomplete. Every hour of the period is loaded,
    ambiguous or in a run without data, so an incomplete period always has at least
    one of the three causes below.
    """
    parts = []
    without = sum(r["hours"] for r in runs)
    if without:
        named = ", ".join(f"{r['from']} to {r['to']} ({r['hours']} h)" for r in runs[:3])
        more = f", and {len(runs) - 3} more run(s)" if len(runs) > 3 else ""
        parts.append(f"{without} hour(s) of the period have no load data: {named}{more}; "
                     f"see hour_coverage.runs_without_load_data.")
    if ambiguous:
        hours = sorted(ambiguous)
        more = f", and {len(hours) - 3} more" if len(hours) > 3 else ""
        parts.append(f"{len(hours)} hour(s) have load that is withheld as ambiguous: "
                     f"{', '.join(hours[:3])}{more}; see hour_coverage.ambiguous_load.")
    if unreadable:
        named = "; ".join(f"meter {u['metering_point']!r} at {u['stored_as']!r} "
                          f"({u['kwh']} kWh)" for u in unreadable[:3])
        more = f"; and {len(unreadable) - 3} more" if len(unreadable) > 3 else ""
        parts.append(f"{len(unreadable)} stored load row(s) have an hour_start that "
                     f"cannot be read, so their kWh may belong to this period: "
                     f"{named}{more}; see hour_coverage.malformed_load.")
    return (
        "The hourly emissions total is withheld because hour coverage is incomplete. "
        + " ".join(parts) +
        f" A missing hour is unknown consumption, not zero. Load and rates are never "
        f"negative, so the {hours_with_load} of {expected_hours} hours that have load "
        f"data sum to the period's emissions at most, and to less by whatever the "
        f"missing hours drew: published as the period's total, that sum could only "
        f"understate it. emissions.hours_with_load_data is what those hours contribute "
        f"and nothing more. The total is published once every hour of the period has "
        f"readable, unambiguous load data and is priced.")


def match(db: Session, organisation_id: int, period_id: int) -> dict:
    """Hour-by-hour certificate matching over one reporting period.

    Returns the CFE score and the matched/unmatched split over the hours that have
    load data, the hourly market-based emissions total (withheld unless every hour of
    the period has load data and is priced), hour coverage, and every reason a
    certificate did not count.
    """
    org = db.get(Organisation, organisation_id)
    period = db.query(ReportingPeriod).filter(
        ReportingPeriod.id == period_id,
        ReportingPeriod.organisation_id == organisation_id).first()
    if period is None:
        return {"available": False,
                "reason": f"reporting period {period_id} not found for this organisation"}

    start = _parse_hour(period.start_date)
    end_day = _parse_hour(period.end_date)
    if start is None or end_day is None:
        return {"available": False, "period_id": period_id,
                "reason": "the reporting period has no usable start/end date; hourly "
                          "matching cannot be scoped without one"}
    # ReportingPeriod.end_date is an INCLUSIVE day; the hour window runs to the end
    # of that day.
    end = end_day + timedelta(days=1)

    loads, points, unreadable, load_quality, ambiguous = _load_by_hour(
        db, organisation_id, start, end)
    ambiguous_rows = [a for h in sorted(ambiguous) for a in ambiguous[h]]
    if not loads:
        return {"available": False, "period_id": period_id,
                "reason": ("every hour of load data in this period is withheld as "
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
                "malformed_load_rows": len(unreadable),
                "malformed_load": unreadable[:50],
                "ambiguous_hours": len(ambiguous),
                "ambiguous_load": ambiguous_rows[:50]}

    certs, cert_exclusions = _certificates_by_hour(db, organisation_id, period_id, start, end)
    intensity, intensity_unusable = _intensities(db, start, end)
    links = deliverable_regions(db, organisation_id)
    load_regions = {r for (_, r) in loads}

    total_load = matched_total = 0.0
    matched_emissions = unmatched_emissions = 0.0
    unpriced_kwh = 0.0
    unpriced_hours = set()
    intensity_in_pieces = []
    residual_missing_regions = set()
    cross_region_matched_kwh = 0.0
    hours_fully_matched = 0
    per_hour = []

    rejected_undeliverable_kwh = 0.0
    # Certificate supply that went unused in its own hour. Reported because it is
    # exactly what annual netting would have (wrongly) allowed to offset a deficit
    # in some other hour.
    surplus_kwh = 0.0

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
            leftover = sum(i["kwh"] for i in its)
            if cregion in deliverable_to_someone:
                surplus_kwh += leftover
            else:
                rejected_undeliverable_kwh += leftover

        if regions and all(remaining[r] <= _EPS_KWH for r in regions) \
                and any(loads[(hour, r)] > _EPS_KWH for r in regions):
            # Counts HOURS, not (hour, region) buckets: an hour is fully matched only
            # when every region's load in it was matched.
            hours_fully_matched += 1

        for r in regions:
            load_kwh = loads[(hour, r)]
            matched = matched_by[r]
            unmatched = remaining[r]
            matched_total += matched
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
                        else f"{r} (no intensity row)" if info is None
                        else f"{r} (no residual rate)")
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

    loaded_hours = {h for (h, _) in loads}
    hours_with_load = len(loaded_hours)
    expected_hours = int((end - start).total_seconds() // 3600)
    # A load row whose hour cannot be read is consumption in an unknown hour — this
    # period's or another's. Every hour may have data and the total still be short.
    complete = hours_with_load >= expected_hours and not unreadable
    runs_without_data = _runs_without_load_data(start, end, loaded_hours, ambiguous)

    cfe_pct = round(100.0 * matched_total / total_load, 4) if total_load > _EPS_KWH else None
    priced = unpriced_kwh <= _EPS_KWH
    # The period's total needs BOTH. Unpriced: an hour's unmatched load has no residual
    # rate. Incomplete: an hour has no load at all, or none that can be read or placed.
    # Either way the sum of what is known can only fall short of what the period emitted.
    publish_total = complete and priced

    return {
        "available": True,
        "version": HOURLY_SCOPE2_VERSION,
        "organisation": {"id": organisation_id, "name": org.name if org else None},
        "period": {"id": period.id, "label": period.label,
                   "start_date": period.start_date, "end_date": period.end_date},
        "cfe": {
            # Every figure in this block is over the hours that have load data. The
            # score is a ratio, so it is still reported when hours are missing: the
            # part of the period it describes is stated rather than implied, and a
            # partial period is never presented as the period's score.
            "covers": _COVERS,
            "covers_the_whole_period": complete,
            "cfe_score_pct": cfe_pct,
            "matched_kwh": round(matched_total, 6),
            "unmatched_kwh": round(total_load - matched_total, 6),
            "total_load_kwh": round(total_load, 6),
            "hours_fully_matched": hours_fully_matched,
            "hours_with_load": hours_with_load,
            "hours_in_period": expected_hours,
            "coverage_note": None if complete else (
                f"This score is over the {hours_with_load} of {expected_hours} hours "
                f"that have load data, not the period's score (see hour_coverage). The "
                f"missing hours could move it either way, and which hours were uploaded "
                f"decides which way: load uploaded only for the hours its certificates "
                f"cover scores 100% whatever the rest of the period did."),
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
            "coverage_reason": None if complete else _coverage_reason(
                hours_with_load, expected_hours, runs_without_data, ambiguous, unreadable),
            # What the hours with load data contribute. Not called "components" of the
            # total: while the total is withheld they compose nothing, and adding them
            # up gives the hours with data, never the period.
            "hours_with_load_data": {
                "covers": _COVERS,
                "hours": hours_with_load,
                "hours_in_period": expected_hours,
                "matched_kg_co2e": round(matched_emissions, 6),
                # Unmatched load times its hour's residual rate. Unpriced kWh (no
                # residual) is in neither figure; it is counted in unpriced_kwh.
                "unmatched_at_residual_kg_co2e": round(unmatched_emissions, 6),
                "sum_is_the_period_total": publish_total,
                "note": "Over the hours that have load data only. The two figures sum "
                        "to the period's total only when sum_is_the_period_total is "
                        "true, and then hourly_market_based_kg_co2e already carries it. "
                        "Otherwise their sum leaves out every missing hour and every "
                        "unpriced kWh, so it understates the period.",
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
            # Hours with no load at all, as runs of consecutive hours. Ambiguous hours
            # have data and are listed in ambiguous_load, not here.
            "hours_without_load_data": sum(r["hours"] for r in runs_without_data),
            "runs_without_load_data": runs_without_data[:50],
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
            "warning": _coverage_warning(hours_with_load, expected_hours, ambiguous,
                                         unreadable),
        },
        "deliverability": {
            "declared_links": {k: sorted(v) for k, v in sorted(links.items())},
            "cross_region_matched_kwh": round(cross_region_matched_kwh, 6),
            "rejected_undeliverable_kwh": round(rejected_undeliverable_kwh, 6),
            "note": "Same-region supply is deliverable implicitly; anything else needs "
                    "a declared link. Rejected certificate energy is reported, not "
                    "silently dropped.",
        },
        "certificates": {
            "excluded": cert_exclusions,
            "surplus_kwh_not_carried_forward": round(surplus_kwh, 6),
            "surplus_note": "Certificate energy exceeding load in its own hour. Under "
                            "ANNUAL market-based accounting this would have offset a "
                            "deficit in some other hour; hourly matching forbids that, "
                            "and this is the quantity the difference rests on.",
        },
        "hours": per_hour,
    }

"""Spending each hour's certificates against that hour's load: the hourly matcher's ledger.

ONE LEDGER PER HOUR, DEPLETED AS IT IS DRAWN ON
The pool used to be rebuilt independently for every (hour, region) load row and never
depleted, so a certificate deliverable to two regions was counted in full against BOTH of
their loads in the same hour: 100 kWh of certificates matched 200 kWh of load, and the
CFE score read 100% where the honest answer was 50%. That is annual netting reintroduced
across space instead of time, inside the one method whose entire purpose is to forbid it.

WHO IS SERVED FIRST IS A STATED RULE, NOT AN IMPLEMENTATION DETAIL
When two load regions compete for one certificate, somebody has to lose, and who loses
moves the reported figures. Own-region load is served first (a certificate issued where
the load sits is consumed there before being exported), then deliverable imports in a
deterministic region order (REGION_ORDER).

AND SO IS WHICH CERTIFICATE IS SPENT
Within one hour and region the ledger used to be drawn in the order the rows came back
from a query with no ORDER BY. Where an hour's certificates exceed its load and carry
different intensities, which ones are spent decides the matched emissions: two tenants
holding the same nuclear (0.012 kg/kWh) and wind certificates against the same load,
registered in opposite orders, published 28.8 and 0.0 kg. They are now spent in
CERTIFICATE_ORDER. Highest kg CO2e/kWh first: what is left over is surplus and prices
nothing, so spending the cleanest first would publish a lower total from the same
holdings, and this is the conservative direction. At equal intensity, a certificate
issued for its hour before one apportioned over a longer window, whose production in the
hour is assumed rather than stated. Then the lowest certificate id. The same holdings and
load publish the same scores and totals whatever order they were registered in, and both
rules are stated in the payload (cfe.allocation). What the id does decide is which of two
certificates of equal intensity and kind is drawn, and so each one's matched kWh in
certificates.apportioned.listed: an attribution between interchangeable certificates,
which follows registration order, and the payload says so.
"""
from collections import defaultdict

from .hourly_finite import fsum

_EPS_KWH = 1e-9

REGION_ORDER = ["own_region_load_first", "deliverable_imports_by_region_name"]
CERTIFICATE_ORDER = ["kg_co2e_per_kwh_highest_first", "hour_issued_before_apportioned",
                     "certificate_id_lowest_first"]
NOTE = ("Within an hour a certificate is spent ONCE. When two load regions can both be "
        "served by the same certificate, own-region load draws on it first and "
        "deliverable imports follow in a deterministic region order. Within one hour and "
        "region, certificates are spent highest kg CO2e/kWh first: whatever is left over "
        "is surplus and prices nothing, so spending the cleanest first would publish a "
        "lower total from the same holdings. At equal intensity a certificate issued for "
        "its hour is spent before one apportioned over a longer window, then the lowest "
        "certificate id first, so the same holdings and load publish the same scores and "
        "totals in whatever order they were registered. Between certificates of equal "
        "intensity and kind, which one is drawn, and so each one's matched_kwh in "
        "certificates.apportioned.listed, follows the certificate id, which is "
        "registration order: it attributes the match and moves no score or total. Who "
        "wins moves the reported figures, so the rule is disclosed rather than left in "
        "the code. Surplus never carries to another hour.")


def _spend_order(item: dict) -> tuple:
    """CERTIFICATE_ORDER, as a sort key."""
    return (-item["rate"], item["apportioned"], item["certificate_id"])


def allocate(loads: dict, certs: dict, links: dict, intensity: dict, unusable: dict,
             leave_out_apportioned: bool = False) -> dict:
    """Every hour's load matched against that hour's certificates: the period's figures.

    `loads` is {(hour, region): kWh} and `certs` {(hour, region): [shares]}
    (hourly_inputs); `links` {load region: {certificate regions that may serve it}};
    `intensity` and `unusable` are hourly_inputs._intensities'. Hours with no load are
    not walked: a certificate in one is counted by hourly_certificates.in_unscored_hours.

    What is drawn from certificates spread over more than one hour is tallied, by hour
    and by certificate; `leave_out_apportioned` matches as if they did not exist, which
    is the comparison hourly_apportionment publishes.
    """
    certs_at = defaultdict(dict)                 # hour -> {certificate region: [shares]}
    for (hour, cregion), items in certs.items():
        certs_at[hour][cregion] = items
    regions_at = defaultdict(list)               # hour -> its load regions, sorted
    for (hour, region) in sorted(loads):
        regions_at[hour].append(region)

    total_load = 0.0
    # Certificate energy is summed with fsum (hourly_finite's, which never raises): the
    # reconciliation checks these figures against the certificates held to publication
    # precision, and a running float sum over a year of hours drifts by more than that
    # on a large holding. Surplus is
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
    apportioned_parts, spent_apportioned = [], defaultdict(float)

    for hour in sorted(regions_at):
        ledger = {cregion: sorted(({"kwh": i["kwh"], "rate": i["kg_co2e_per_kwh"],
                                    "certificate_id": i["certificate_id"],
                                    "apportioned": i["apportioned"]} for i in items
                                   if not (leave_out_apportioned and i["apportioned"])),
                                  key=_spend_order)
                  for cregion, items in certs_at.get(hour, {}).items()}
        regions = regions_at[hour]
        remaining = {r: loads[(hour, r)] for r in regions}
        matched_by = {r: 0.0 for r in regions}
        emissions_by = {r: 0.0 for r in regions}
        cross_by = {r: 0.0 for r in regions}
        apportioned_by = {r: 0.0 for r in regions}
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
                if item["apportioned"]:
                    apportioned_by[region] += take
                    spent_apportioned[item["certificate_id"]] += take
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
            apportioned_parts.append(apportioned_by[r])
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
                    pieces = unusable["sub_hourly"].get((hour, r))
                    if pieces:
                        intensity_in_pieces.append(
                            {"hour": hour, "grid_region": r, "stored_as": pieces})
                    residual_missing_regions.add(
                        f"{r} (intensity stored for parts of an hour)" if pieces
                        else f"{r} (no residual rate)" if info is not None
                        else f"{r} (only the sample data's rate, which prices only the "
                             f"sample's own load)"
                        if (hour, r) in unusable["sample_only"]
                        else f"{r} (no intensity row)")
                else:
                    unmatched_emissions += unmatched * residual

            per_hour.append({
                "hour": hour, "grid_region": r,
                "load_kwh": round(load_kwh, 6),
                # What COULD have served this region's load. Two regions served by one
                # certificate both see it here, so this column may sum to more than the
                # certificates that exist; matched_kwh is the spend and never does.
                "certificates_available_kwh": round(available_by[r], 6),
                "matched_kwh": round(matched, 6),
                "unmatched_kwh": round(unmatched, 6),
                "cross_region_matched_kwh": round(cross_by[r], 6),
                # The part of matched_kwh drawn from certificates spread over more than
                # one hour, whose production in this hour is assumed.
                "apportioned_matched_kwh": round(apportioned_by[r], 6),
                "residual_kg_co2e_per_kwh": residual,
                "unpriced": unmatched > _EPS_KWH and residual is None,
            })

    return {
        "total_load": total_load,
        "matched": fsum(matched_parts),
        "surplus": fsum(surplus_parts),
        "rejected": fsum(rejected_parts),
        "matched_emissions": matched_emissions,
        "unmatched_emissions": unmatched_emissions,
        "unpriced_kwh": unpriced_kwh,
        "unpriced_hours": unpriced_hours,
        "intensity_in_pieces": intensity_in_pieces,
        "residual_missing_regions": residual_missing_regions,
        "cross_region_matched_kwh": cross_region_matched_kwh,
        "hours_fully_matched": hours_fully_matched,
        "per_hour": per_hour,
        "apportioned_matched": fsum(apportioned_parts),
        "spent_apportioned": dict(spent_apportioned),
    }

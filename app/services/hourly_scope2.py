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
   reported and an incomplete period is labelled as such.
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
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from ..models import (
    DeliverabilityLink, GranularCertificate, HourlyGridIntensity, HourlyLoad,
    Organisation, ReportingPeriod,
)

HOURLY_SCOPE2_VERSION = "s2h-v1"

# Certificates whose production window spans more than one hour are apportioned at an
# EVEN RATE over the window: each hour takes the fraction of the window it covers (for
# an hour-aligned window, an equal share per hour). EnergyTag granular certificates are issued
# per hour, so this is a tolerance for imperfect inputs rather than the expected
# case — and it is disclosed per statement, because even apportionment is an
# assumption about a generation profile nobody measured.
_EPS_KWH = 1e-9


# A trailing UTC designator or offset: "Z", "+02:00", "-0500", "+05". Searched for only
# AFTER the date, so the "-01" of "2027-01-01" is never read as an offset.
_OFFSET = re.compile(r"(?:([Zz])|([+-])(\d{2}):?(\d{2})?)$")
_DATE_ONLY = "%Y-%m-%d"
_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M", "%Y-%m-%dT%H", _DATE_ONLY)


def _parse_instant(value) -> Optional[tuple]:
    """(UTC-naive datetime, offset was stated, has a time of day), or None.

    An explicit offset is CONVERTED: "13:00:00+02:00" is 11:00 UTC and "13:00:00-05:00"
    is 18:00 UTC. ("Z" is +00:00.) This used to drop a "+hh:mm" — storing the hour two
    hours late — and refuse a "-hh:mm" outright.

    A value with NO offset is read as UTC. That is the documented meaning of every hour
    column here (models: "ISO-8601 UTC"), of the reporting-period dates the window is
    cut from, and of every row already stored, so it is a statement in UTC rather than
    an unknown zone; the CSV upload counts such rows in its response so a file exported
    in local time is visible. An offset that is not a real one ("+25:00", "+garbage")
    makes the value unparseable — never ignored.
    """
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    head, tail = s[:10], s[10:]
    offset = None
    m = _OFFSET.search(tail)
    if m:
        if m.group(1):
            offset = timedelta(0)
        else:
            hh, mm = int(m.group(3)), int(m.group(4) or 0)
            if hh > 23 or mm > 59:
                return None
            offset = timedelta(hours=hh, minutes=mm) * (1 if m.group(2) == "+" else -1)
        tail = tail[:m.start()]
    for fmt in _FORMATS:
        try:
            dt = datetime.strptime(head + tail, fmt)
        except ValueError:
            continue
        return (dt - offset if offset is not None else dt,
                offset is not None, fmt != _DATE_ONLY)
    return None


def _parse_hour(value: Optional[str]) -> Optional[datetime]:
    """ISO-8601 to a UTC-naive datetime, or None. Never guesses a format.

    An explicit offset is converted to UTC; no offset means UTC (see _parse_instant).
    """
    parsed = _parse_instant(value)
    return parsed[0] if parsed else None


def _hour_key(dt: datetime) -> str:
    """The canonical hour bucket: everything is attributed to the hour it starts in."""
    return dt.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00:00")


def _on_the_hour(dt: datetime) -> bool:
    return dt.minute == 0 and dt.second == 0 and dt.microsecond == 0


def hour_start_key(value) -> tuple:
    """(canonical UTC hour key, None) for a value that names the START of one UTC hour,
    else (None, rejection dict).

    Every writer of an hourly row stores this key and nothing else, so one hour has one
    spelling: "…T00:00:00", "…T00:00:00Z", "…T00:00Z" and "…T00:00:00+00:00" are one
    row, not four rows the matcher sums. Refused rather than bucketed:
      * a value off the hour ("00:15", or "13:00+05:30", which is 07:30 UTC). It is part
        of an hour, or an hour straddling two; either way storing it as an hour would
        let a partial hour look complete, and summing quarters is the caller's job (or
        the Green Button importer's, which checks every hour is fully covered);
      * a date with no time ("2027-01-01"), which reads as midnight but is as likely to
        be a daily total as the 00:00 hour.
    The `reason` strings are part of the CSV endpoint's response contract.
    """
    parsed = _parse_instant(value)
    if parsed is None:
        return None, {"reason": "unparseable hour_start", "value": value}
    dt, _, has_time = parsed
    if not has_time:
        return None, {"reason": "hour_start has no time of day", "value": value}
    if not _on_the_hour(dt):
        return None, {"reason": "hour_start is not the start of a UTC hour", "value": value,
                      "utc": dt.strftime("%Y-%m-%dT%H:%M:%S")}
    return _hour_key(dt), None


def _hours_between(start: datetime, end: datetime) -> list:
    """Hour buckets a [start, end) window touches. End-exclusive."""
    if end <= start:
        return []
    out, cur = [], start.replace(minute=0, second=0, microsecond=0)
    while cur < end:
        out.append(_hour_key(cur))
        cur += timedelta(hours=1)
    return out


def _region(value: Optional[str]) -> str:
    """Region identity, normalised the same way on both sides of a match."""
    return (value or "").strip().upper()


def deliverable_regions(db: Session, organisation_id: int) -> dict:
    """{load_region: {certificate regions that may serve it}} from declared links.

    Same-region deliverability is implicit and needs no row; this returns only the
    declared exceptions, which the matcher unions with the identity relation.
    """
    out = defaultdict(set)
    for link in db.query(DeliverabilityLink).filter(
            DeliverabilityLink.organisation_id == organisation_id).all():
        out[_region(link.to_region)].add(_region(link.from_region))
    return dict(out)


def _load_by_hour(db: Session, organisation_id: int,
                  start: datetime, end: datetime) -> tuple:
    """{(hour, region): kwh}, the metering points, unparseable rows, load quality, and
    {hour: [ambiguous meter-hours]}.

    Load quality splits the in-period kWh by what its source could say about estimation:
    the part a utility FLAGGED as estimated, and the part from a source that cannot flag
    it at all (CSV, rows written before provenance existed). The second is unknown — it
    is never counted as actual.

    ONE METER-HOUR, ONE ROW — OR THE HOUR IS WITHHELD
    Rows stored before every writer used one canonical hour key can hold one meter's
    hour twice ("…T00:00:00" and "…T00:00:00Z"), or hold a row that is not an hour at
    all ("…T00:15:00", a date with no time). Summing the first double counts; bucketing
    the second lets a quarter-hour pass for the hour. Neither is guessable, so the whole
    hour is withheld from scoring — like an unmetered hour, it makes coverage incomplete
    — and every such meter-hour is reported with what is stored. Nothing is summed and
    nothing is dropped silently.
    """
    rows = db.query(HourlyLoad).filter(
        HourlyLoad.organisation_id == organisation_id).all()
    by_hour, points, bad = defaultdict(float), set(), 0
    quality = {"estimated_kwh": 0.0, "flag_capable_kwh": 0.0, "estimation_unknown_kwh": 0.0}
    meter_hours = defaultdict(list)
    for r in rows:
        dt = _parse_hour(r.hour_start)
        if dt is None:
            bad += 1
            continue
        if not (start <= dt < end):
            continue
        meter_hours[(r.metering_point, r.entity_id, _hour_key(dt))].append(r)

    ambiguous = defaultdict(list)
    for (point, _entity, hour), held in meter_hours.items():
        if len(held) > 1 or hour_start_key(held[0].hour_start)[0] is None:
            held = sorted(held, key=lambda x: x.hour_start)
            ambiguous[hour].append({
                "hour": hour, "metering_point": point,
                "stored_as": [x.hour_start for x in held],
                "kwh": [x.kwh for x in held],
                "reason": ("this meter-hour is stored more than once, under different "
                           "spellings; summing them would double count and choosing one "
                           "would be a guess") if len(held) > 1 else (
                          "stored as a time that is not the start of a UTC hour (part of "
                          "an hour, or a date with no time); it cannot stand for the hour"),
            })

    for (point, _entity, hour), held in meter_hours.items():
        if hour in ambiguous:
            continue
        r = held[0]
        by_hour[(hour, _region(r.grid_region))] += r.kwh or 0.0
        points.add(r.metering_point or "default")
        if r.estimated_kwh is None:
            quality["estimation_unknown_kwh"] += r.kwh or 0.0
        else:
            quality["estimated_kwh"] += r.estimated_kwh
            quality["flag_capable_kwh"] += r.kwh or 0.0
    return dict(by_hour), points, bad, quality, dict(ambiguous)


def _certificates_by_hour(db: Session, organisation_id: int, period_id: Optional[int],
                          start: datetime, end: datetime) -> tuple:
    """{(hour, region): [{kwh, intensity, ref}]} for certificates usable in this period.

    A certificate retired against a DIFFERENT period is excluded — that exclusion is
    the double-counting guard, and the count of excluded certificates is returned so
    it can be disclosed rather than inferred from a gap in the totals.
    """
    rows = db.query(GranularCertificate).filter(
        GranularCertificate.organisation_id == organisation_id).all()
    by_hour = defaultdict(list)
    retired_elsewhere, unparseable, outside = 0, 0, 0
    apportioned_multi_hour = 0

    for c in rows:
        if c.retired_for_period_id is not None and c.retired_for_period_id != period_id:
            retired_elsewhere += 1
            continue
        s, e = _parse_hour(c.production_start), _parse_hour(c.production_end)
        if s is None or e is None or e <= s:
            unparseable += 1
            continue
        hours = [h for h in _hours_between(s, e)
                 if start <= datetime.strptime(h, "%Y-%m-%dT%H:00:00") < end]
        if not hours:
            outside += 1
            continue
        full = _hours_between(s, e)
        if len(full) > 1:
            apportioned_multi_hour += 1
        # Apportioned at an EVEN RATE over the window, so each hour takes the part of
        # the window it covers. Certificates issued per hour (the EnergyTag norm) take
        # the whole quantity and this is a no-op; an hour-aligned window splits equally.
        # A window off the hour used to be split equally per hour TOUCHED, so 03:45-05:15
        # put a third of its energy in 03:00, which it covers for 15 of its 90 minutes.
        aligned = _on_the_hour(s) and _on_the_hour(e)
        window = (e - s).total_seconds()
        for h in hours:
            if aligned:
                share = (c.kwh or 0.0) / len(full)
            else:
                h0 = datetime.strptime(h, "%Y-%m-%dT%H:00:00")
                covered = (min(e, h0 + timedelta(hours=1)) - max(s, h0)).total_seconds()
                share = (c.kwh or 0.0) * covered / window
            by_hour[(h, _region(c.grid_region))].append({
                "kwh": share,
                "kg_co2e_per_kwh": c.kg_co2e_per_kwh or 0.0,
                "certificate_ref": c.certificate_ref,
                "issuer": c.issuer,
                "technology": c.technology,
            })
    return (dict(by_hour), {"retired_for_another_period": retired_elsewhere,
                            "unparseable_window": unparseable,
                            "outside_period": outside,
                            "apportioned_multi_hour": apportioned_multi_hour})


def _intensities(db: Session, start: datetime, end: datetime) -> tuple:
    """({(hour, region): {average, residual}}, rows not on an hour) — latest
    source/version wins per key.

    A row stored at a time that is not the start of a UTC hour (a half-hourly series'
    "00:30") is NOT the hour's rate: it used to be bucketed into its hour and, being
    the latest row, replace the hour's own figure. It is skipped and counted; an hour
    left without a rate is reported unpriced, never priced at a neighbour's value.
    """
    rows = db.query(HourlyGridIntensity).order_by(HourlyGridIntensity.id).all()
    out, not_hourly = {}, 0
    for r in rows:
        dt = _parse_hour(r.hour_start)
        if dt is None or not (start <= dt < end):
            continue
        key, _ = hour_start_key(r.hour_start)
        if key is None:
            not_hourly += 1
            continue
        out[(key, _region(r.grid_region))] = {
            "average": r.kg_co2e_per_kwh_average,
            "residual": r.kg_co2e_per_kwh_residual,
            "source": r.source, "version": r.version,
        }
    return out, not_hourly


def match(db: Session, organisation_id: int, period_id: int) -> dict:
    """Hour-by-hour certificate matching over one reporting period.

    Returns the CFE score, the matched/unmatched split, the hourly market-based
    emissions, hour coverage, and every reason a certificate did not count.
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

    loads, points, bad_load_rows, load_quality, ambiguous = _load_by_hour(
        db, organisation_id, start, end)
    ambiguous_rows = [a for h in sorted(ambiguous) for a in ambiguous[h]]
    if not loads:
        return {"available": False, "period_id": period_id,
                "reason": ("every hour of load data in this period is withheld as "
                           "ambiguous (see ambiguous_load); nothing can be scored until "
                           "each meter-hour is stored once, on the hour") if ambiguous
                          else ("no hourly load data for this period; an hourly Scope 2 "
                                "figure cannot be derived from annual consumption."),
                "malformed_load_rows": bad_load_rows,
                "ambiguous_hours": len(ambiguous),
                "ambiguous_load": ambiguous_rows[:50]}

    certs, cert_exclusions = _certificates_by_hour(db, organisation_id, period_id, start, end)
    intensity, intensity_not_hourly = _intensities(db, start, end)
    links = deliverable_regions(db, organisation_id)

    total_load = matched_total = 0.0
    matched_emissions = unmatched_emissions = 0.0
    unpriced_kwh = 0.0
    unpriced_hours = set()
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
                    residual_missing_regions.add(
                        f"{r} (no intensity row)" if info is None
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

    hours_with_load = len({h for (h, _) in loads})
    expected_hours = int((end - start).total_seconds() // 3600)
    complete = hours_with_load >= expected_hours

    cfe_pct = round(100.0 * matched_total / total_load, 4) if total_load > _EPS_KWH else None
    priced = unpriced_kwh <= _EPS_KWH

    return {
        "available": True,
        "version": HOURLY_SCOPE2_VERSION,
        "organisation": {"id": organisation_id, "name": org.name if org else None},
        "period": {"id": period.id, "label": period.label,
                   "start_date": period.start_date, "end_date": period.end_date},
        "cfe": {
            "cfe_score_pct": cfe_pct,
            "matched_kwh": round(matched_total, 6),
            "unmatched_kwh": round(total_load - matched_total, 6),
            "total_load_kwh": round(total_load, 6),
            "hours_fully_matched": hours_fully_matched,
            "hours_with_load": hours_with_load,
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
            "hourly_market_based_kg_co2e": (
                round(matched_emissions + unmatched_emissions, 6) if priced else None),
            "matched_component_kg_co2e": round(matched_emissions, 6),
            "unmatched_component_kg_co2e": round(unmatched_emissions, 6),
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
            "intensity_rows_not_on_an_hour": intensity_not_hourly,
        },
        "hour_coverage": {
            "hours_in_period": expected_hours,
            "hours_with_load_data": hours_with_load,
            "complete": complete,
            "malformed_load_rows": bad_load_rows,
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
            "warning": None if complete else (
                f"Load data covers {hours_with_load} of {expected_hours} hours. An "
                f"unmetered hour is MISSING, not a zero-load hour — scoring it as "
                f"'load 0, matched 0' would count as perfectly matched and inflate "
                f"the CFE score. This score describes only the metered hours."
                + (f" {len(ambiguous)} of the missing hours have load data that is "
                   f"withheld as ambiguous (see ambiguous_load): a meter-hour stored "
                   f"twice, or a row that does not start on a UTC hour. It is neither "
                   f"summed nor guessed." if ambiguous else "")),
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

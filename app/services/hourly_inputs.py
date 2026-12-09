"""What the hourly matcher reads: stored load, certificates, grid intensity and
deliverability links, placed in UTC hours — with every row it could not use counted and
named, never dropped in silence.

A row whose time cannot be placed in one hour is not evidence of nothing. An unreadable
load row is consumption in SOME hour, so its absence understates the period; an hour of
load stored twice has two candidate figures and neither is the answer; an hour whose
intensity was published in pieces has no single rate. Each is reported where the report
states the figure it affects (hourly_scope2.match).
"""
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from ..models import DeliverabilityLink, GranularCertificate, HourlyGridIntensity, HourlyLoad
from .csv_identifiers import misreadings_among
from .hourly_time import _hour_key, _hours_between, _on_the_hour, _parse_hour, hour_start_key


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
    """{(hour, region): kwh}, the metering points, [unreadable rows], load quality, and
    {hour: [ambiguous meter-hours]}.

    Load quality splits the in-period kWh by what its source could say about estimation:
    the part a utility FLAGGED as estimated, and the part from a source that cannot flag
    it at all (CSV, rows written before provenance existed). The second is unknown — it
    is never counted as actual.

    AN UNREADABLE ROW IS LOAD IN AN UNKNOWN HOUR
    A row whose hour_start cannot be read ("…+02:00:00", "…+garbage", an instant past
    year 9999 — spellings an earlier writer stored and counted) is in no hour, so its kWh
    is in no total. It could belong to this period or any other, so it is returned by
    name (id, meter, spelling, kWh) for the matcher to mark coverage incomplete: a period
    reading "complete" while a meter's kWh sits unplaced is the gap passing for no gap.

    ONE METER-HOUR, ONE ROW — OR THE HOUR IS WITHHELD
    Rows stored before every writer used one canonical hour key can hold one meter's
    hour twice ("…T00:00:00" and "…T00:00:00Z", or the same spelling twice), or hold a
    row that is not an hour at all ("…T00:15:00", a date with no time). Summing the
    first double counts; bucketing the second lets a quarter-hour pass for the hour.
    Neither is guessable, so the whole hour is withheld from scoring — like an unmetered
    hour, it makes coverage incomplete — and every such meter-hour is reported with what
    is stored. Nothing is summed and nothing is dropped silently.

    ONE METER UNDER TWO NAMES — THE HOUR IS WITHHELD TOO
    The CSV upload used to let pandas type the metering_point column, so one meter could
    be stored as "1001" by one file and "1001.0" by the next (a blank cell beside it),
    "007" as "7", a meter named "NA" as "default". Summed, its hour counted twice and
    read complete. An hour two metering points both hold is withheld when one may be the
    other as an earlier upload misread it, and that one's row was written before ids
    were read as text (see _one_meter_two_names). Two ids both stored as given are two
    meters, and are summed.
    """
    rows = db.query(HourlyLoad).filter(
        HourlyLoad.organisation_id == organisation_id).all()
    by_hour, points, unreadable = defaultdict(float), set(), []
    quality = {"estimated_kwh": 0.0, "flag_capable_kwh": 0.0, "estimation_unknown_kwh": 0.0}
    meter_hours = defaultdict(list)
    for r in rows:
        dt = _parse_hour(r.hour_start)
        if dt is None:
            unreadable.append({"id": r.id, "metering_point": r.metering_point,
                               "stored_as": r.hour_start, "kwh": r.kwh})
            continue
        if not (start <= dt < end):
            continue
        meter_hours[(r.metering_point, r.entity_id, _hour_key(dt))].append(r)

    ambiguous = defaultdict(list)
    for (point, _entity, hour), held in meter_hours.items():
        if len(held) > 1 or hour_start_key(held[0].hour_start)[0] is None:
            held = sorted(held, key=lambda x: (x.hour_start, x.id))
            ambiguous[hour].append({
                "hour": hour, "metering_point": point,
                "ids": [x.id for x in held],
                "stored_as": [x.hour_start for x in held],
                "kwh": [x.kwh for x in held],
                "reason": ("this meter-hour is stored more than once (see stored_as); "
                           "summing the rows would double count and choosing one would "
                           "be a guess") if len(held) > 1 else (
                          "stored as a time that is not the start of a UTC hour (part of "
                          "an hour, or a date with no time); it cannot stand for the hour"),
            })
    for hour, entries in _one_meter_two_names(meter_hours).items():
        ambiguous[hour].extend(entries)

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
    unreadable.sort(key=lambda u: (u["metering_point"] or "", u["stored_as"] or "", u["id"]))
    return dict(by_hour), points, unreadable, quality, dict(ambiguous)


def _one_meter_two_names(meter_hours: dict) -> dict:
    """{hour: [entries]} for each hour two metering points of one entity both hold, where
    one may be an earlier upload's misreading of the other (csv_identifiers
    .could_be_misread) and that one's row was not stored as given.

    Direction matters. A stored "7.0" or "7" written before ids were read as text may be
    meter "007"; a stored "007" never is meter "7" misread (pandas adds no zeros). Every
    meter in the pair is listed with its rows, so the misread rows can be deleted — or,
    if they are two meters, the older one's hours uploaded again to be stored as given.
    """
    suspects = defaultdict(set)              # stored id -> ids it may be a misreading of
    for stored, given in misreadings_among({p for (p, _e, _h) in meter_hours}):
        suspects[stored].add(given)
    if not suspects:
        return {}
    involved = set(suspects) | {g for gs in suspects.values() for g in gs}
    held_at = defaultdict(dict)              # (entity, hour) -> {metering point: rows}
    for (point, entity, hour), held in meter_hours.items():
        if point in involved:
            held_at[(entity, hour)][point] = held
    out = defaultdict(list)
    for (_entity, hour), by_point in held_at.items():
        pair = defaultdict(set)
        for stored, givens in suspects.items():
            rows = by_point.get(stored)
            if rows is None or all(r.metering_point_verbatim for r in rows):
                continue
            for given in givens & by_point.keys():
                pair[stored].add(given)
                pair[given].add(stored)
        for point in sorted(pair):
            held = sorted(by_point[point], key=lambda x: (x.hour_start, x.id))
            out[hour].append({
                "hour": hour, "metering_point": point,
                "ids": [x.id for x in held],
                "stored_as": [x.hour_start for x in held],
                "kwh": [x.kwh for x in held],
                "may_be_the_same_meter_as": sorted(pair[point]),
                # True = stored as the source gave it; None = written before ids were
                # read as text, so whether it was rewritten is unknown.
                "id_read_as_text": [x.metering_point_verbatim for x in held],
                "reason": (
                    "two metering points hold this hour and one may be the other as an "
                    "earlier upload stored it — it read meter ids as numbers or blanks "
                    "('007' became '7', '1001' beside a blank cell '1001.0', 'NA' the "
                    "default meter). Summing them could count one meter twice and "
                    "choosing one would be a guess. Delete the misread rows (DELETE "
                    "/hourly/loads/{id}), or if they are two meters, upload the hours "
                    "whose id_read_as_text is null again"),
            })
    return dict(out)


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
    """({(hour, region): {average, residual}}, what could not be used) — latest
    source/version wins per key.

    AN HOUR PUBLISHED IN PIECES HAS NO RATE HERE
    A row stored at a time that is not the start of a UTC hour (a half-hourly series'
    "00:30") is not the hour's rate, and neither is the hour's own "00:00" row beside
    it: that is the first half-hour's rate. Bucketed, the 00:30 row (the latest) priced
    the hour at the second half-hour's rate; skipped, the hour was priced at the first's.
    The hour's rate is neither, and averaging them assumes a load profile nobody
    measured, so the hour gets NO rate — its unmatched load is reported unpriced, by
    hour — and every row stored for it is returned (`sub_hourly`).

    A row whose hour cannot be read at all is skipped and returned by region and
    spelling (`unparseable`); it could be any hour's rate, so it is disclosed, not used.
    """
    rows = db.query(HourlyGridIntensity).order_by(HourlyGridIntensity.id).all()
    out, sub_hourly, unparseable = {}, defaultdict(list), []
    for r in rows:
        dt = _parse_hour(r.hour_start)
        if dt is None:
            unparseable.append({"grid_region": _region(r.grid_region),
                                "stored_as": r.hour_start})
            continue
        if not (start <= dt < end):
            continue
        key, _ = hour_start_key(r.hour_start)
        sub_hourly[(_hour_key(dt), _region(r.grid_region))].append(r.hour_start)
        if key is None:
            continue
        out[(key, _region(r.grid_region))] = {
            "average": r.kg_co2e_per_kwh_average,
            "residual": r.kg_co2e_per_kwh_residual,
            "source": r.source, "version": r.version,
        }
    pieces = {k: sorted(v) for k, v in sub_hourly.items()
              if any(hour_start_key(s)[0] is None for s in v)}
    for k in pieces:
        out.pop(k, None)
    return out, {"not_on_an_hour": sum(1 for v in pieces.values() for s in v
                                       if hour_start_key(s)[0] is None),
                 "sub_hourly": pieces, "unparseable": unparseable}

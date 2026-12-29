"""What the hourly matcher reads: stored load, certificates, grid intensity and
deliverability links, placed in UTC hours — with every row it could not use counted and
named, never dropped in silence.

A row whose time cannot be placed in one hour is not evidence of nothing. An unreadable
load row is consumption in SOME hour, so its absence understates the period; an hour of
load stored twice has two candidate figures and neither is the answer; an hour whose
intensity was published in pieces has no single rate. Each is reported where the report
states the figure it affects (hourly_scope2.match).
"""
import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from ..models import DeliverabilityLink, GranularCertificate, HourlyGridIntensity, HourlyLoad
from .csv_identifiers import DEFAULT_METER, misreadings_among, text_cell
from .hourly_finite import fsum
from .hourly_time import _hour_key, _on_the_hour, _parse_hour, hour_start_key

_HOUR = timedelta(hours=1)


def _part(kwh: float, covered: float, window: float) -> float:
    """kwh x covered / window, the share of a window an interval covers, which never
    overflows where kwh x covered would (a stored 1e306 kWh off the hour)."""
    x = kwh * covered / window
    return x if math.isfinite(x) else kwh * (covered / window)


def meter_of(metering_point: Optional[str]) -> str:
    """The meter a stored metering_point names, read as the CSV upload reads the cell.

    A row naming no meter — NULL, "" or spaces — is the one unnamed meter, which the CSV
    upload stores as DEFAULT_METER (`text_cell(cell) or DEFAULT_METER`), so "default"
    is that meter too: all of them are one bucket, for coverage and for the rule that a
    meter-hour is held once. The column is NOT NULL today; NULL is read for a row
    written some other way.
    """
    return text_cell(metering_point) or DEFAULT_METER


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
    """{(hour, region): kwh}, the metering points, [unreadable rows], load quality,
    {hour: [ambiguous meter-hours]}, and {(meter, entity id): {hours it holds a row in}}.

    A meter is `meter_of(metering_point)`, so a row naming no meter is the one unnamed
    meter however the blank was stored. The last value is what per-meter coverage is
    counted from (hourly_coverage): every meter with a row in the period is expected in
    every hour of it.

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
    read complete. A spreadsheet that re-saves a file does the same to it today. An hour
    two metering points of one entity both hold is withheld when one id may be the other
    as pandas rewrites it (see _one_meter_two_names) — whichever was written first, since
    that is not recorded. Two genuinely different meters so related must be renamed.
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
        meter_hours[(meter_of(r.metering_point), r.entity_id, _hour_key(dt))].append(r)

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
            # One meter held under two blank spellings ("" and "default") shows the
            # same stored_as twice; the spellings say why it is held twice.
            if len({x.metering_point for x in held}) > 1:
                ambiguous[hour][-1]["metering_points_as_stored"] = [
                    x.metering_point for x in held]
    for hour, entries in _one_meter_two_names(meter_hours).items():
        ambiguous[hour].extend(entries)

    for (point, _entity, hour), held in meter_hours.items():
        if hour in ambiguous:
            continue
        r = held[0]
        by_hour[(hour, _region(r.grid_region))] += r.kwh or 0.0
        points.add(point)
        if r.estimated_kwh is None:
            quality["estimation_unknown_kwh"] += r.kwh or 0.0
        else:
            quality["estimated_kwh"] += r.estimated_kwh
            quality["flag_capable_kwh"] += r.kwh or 0.0
    unreadable.sort(key=lambda u: (u["metering_point"] or "", u["stored_as"] or "", u["id"]))
    held_by_meter = defaultdict(set)
    for (point, entity, hour) in meter_hours:
        held_by_meter[(point, entity)].add(hour)
    return dict(by_hour), points, unreadable, quality, dict(ambiguous), dict(held_by_meter)


def unplaced_meters(db: Session, organisation_id: int, unreadable: list) -> set:
    """{(meter, entity id)} of the rows _load_by_hour could place in no hour. Read by id,
    in chunks, so `malformed_load` keeps the shape it was published with."""
    ids, out = [u["id"] for u in unreadable], set()
    for i in range(0, len(ids), 500):
        out.update((meter_of(p), e) for p, e in db.query(
            HourlyLoad.metering_point, HourlyLoad.entity_id).filter(
            HourlyLoad.organisation_id == organisation_id,
            HourlyLoad.id.in_(ids[i:i + 500])))
    return out


def _one_meter_two_names(meter_hours: dict) -> dict:
    """{hour: [entries]} for each hour two metering points of one entity both hold, where
    one may be the other as pandas rewrites an id (csv_identifiers.could_be_misread).

    Withheld whichever row came first and however it was written: "007" uploaded today
    beside "7" uploaded last year may be one meter misread by the old upload, and "7"
    beside "007" may be one meter whose file a spreadsheet re-saved. The ids cannot say
    which, so every meter in the pair is listed with its rows. One meter: delete the
    wrong id's rows. Two meters: rename one to an id that is not a rewrite of the other.
    """
    related = defaultdict(set)               # id -> ids it may be the same meter as
    for stored, given in misreadings_among({p for (p, _e, _h) in meter_hours}):
        related[stored].add(given)
        related[given].add(stored)
    if not related:
        return {}
    held_at = defaultdict(dict)              # (entity, hour) -> {metering point: rows}
    for (point, entity, hour), held in meter_hours.items():
        if point in related:
            held_at[(entity, hour)][point] = held
    out = defaultdict(list)
    for (_entity, hour), by_point in held_at.items():
        for point in sorted(by_point):
            partners = related[point] & by_point.keys()
            if not partners:
                continue
            held = sorted(by_point[point], key=lambda x: (x.hour_start, x.id))
            out[hour].append({
                "hour": hour, "metering_point": point,
                "ids": [x.id for x in held],
                "stored_as": [x.hour_start for x in held],
                "kwh": [x.kwh for x in held],
                "may_be_the_same_meter_as": sorted(partners),
                "reason": (
                    "two metering points hold this hour and one id may be a rewrite of "
                    "the other, as the old CSV upload rewrote ids and as a spreadsheet "
                    "re-saving a file can ('007' becomes '7', '1001' beside a blank "
                    "cell '1001.0', 'true' 'True', 'NA' the default meter). "
                    "Summing them could count one meter twice and choosing one would be "
                    "a guess. If they are one meter, delete the wrong id's rows (DELETE "
                    "/hourly/loads?metering_point=<id>&reason=correction); if they are "
                    "two meters, rename one to an id that is not a rewrite of the other "
                    "and delete its rows under the old id"),
            })
    return dict(out)


def _certificates_by_hour(db: Session, organisation_id: int, period_id: Optional[int],
                          start: Optional[datetime], end: Optional[datetime]) -> tuple:
    """{(hour, region): [{kwh, intensity, ref}]} for certificates usable in this period,
    the exclusion counts, and the energy it did NOT place in an hour of the period.

    The third value also lists, as `apportioned`, each certificate placed in the period
    whose window spans more than one hour, so its energy is spread over the window at an
    even rate (hourly_apportionment): a placement by assumption, not an exclusion. With
    no window it is None: whether any certificate is spread over hours of the period
    cannot be determined.

    A certificate retired against a DIFFERENT period is excluded — that exclusion is
    the double-counting guard, and the count of excluded certificates is returned so
    it can be disclosed rather than inferred from a gap in the totals. One retired against
    a frozen period that this one restates is not of a different one
    (`restatement.restated_periods`): the same claim, for the same hours. Those placed are
    returned, each with its kWh here (`from_restated`). The third value
    holds the kWh of each exclusion, the part of a certificate whose window straddles
    the period's edge that falls outside it, and how many certificates were placed: with
    the matcher's figures they account for every certificate held (hourly_certificates).
    `retired_not_placed` pairs each retired certificate excluded with the exclusion count it
    is in: a retirement that counts in no period's report is one of those
    (hourly_retirements).

    With no window (`start` None: the period was not found, or has no usable dates)
    there is no hour to place a certificate in and no edge to be outside of, so a
    certificate not retired elsewhere and with a readable window is counted as
    `period_cannot_be_scoped`, in place of `outside_period`: unknown, not outside.
    """
    from .restatement import restated_periods
    rows = db.query(GranularCertificate).filter(
        GranularCertificate.organisation_id == organisation_id).all()
    claimed_here = {None, period_id, *restated_periods(db, organisation_id, period_id)}
    from_restated, by_hour = [], defaultdict(list)
    retired_elsewhere, unparseable, outside = 0, 0, 0
    apportioned, retired = [], []
    unplaced = defaultdict(list)
    placed = straddling = unscoped = 0

    def excluded_as(c, count):
        if c.retired_for_period_id is not None:
            retired.append((c, count))

    for c in rows:
        if c.retired_for_period_id not in claimed_here:
            retired_elsewhere += 1
            excluded_as(c, "retired_for_another_period")
            unplaced["retired_for_another_period_kwh"].append(c.kwh or 0.0)
            continue
        s, e = _parse_hour(c.production_start), _parse_hour(c.production_end)
        if s is None or e is None or e <= s:
            unparseable += 1
            excluded_as(c, "unparseable_window")
            unplaced["unparseable_window_kwh"].append(c.kwh or 0.0)
            continue
        if start is None:
            unscoped += 1
            excluded_as(c, "period_cannot_be_scoped")
            unplaced["period_cannot_be_scoped_kwh"].append(c.kwh or 0.0)
            unplaced["period_cannot_be_scoped_refs"].append(
                f"{c.issuer}/{c.certificate_ref}")
            continue
        # The hours the window touches are COUNTED, never listed: a stored window can
        # span centuries, and listing (and strptime-ing) every hour of it made one
        # 1,000-year certificate cost a one-day report 30 s. n_full is _hours_between's
        # count; only the hours inside the period are walked, so cost follows the period.
        first = s.replace(minute=0, second=0, microsecond=0)
        n_full = -((first - e) // _HOUR)
        lo = first if start <= first else first - ((first - start) // _HOUR) * _HOUR
        hi = min(e, end)
        n_inside = -((lo - hi) // _HOUR) if hi > lo else 0
        if not n_inside:
            outside += 1
            excluded_as(c, "outside_period")
            unplaced["outside_period_kwh"].append(c.kwh or 0.0)
            continue
        placed += 1
        # Apportioned at an EVEN RATE over the window, so each hour takes the part of
        # the window it covers. Certificates issued per hour (the EnergyTag norm) take
        # the whole quantity and this is a no-op; an hour-aligned window splits equally.
        # A window off the hour used to be split equally per hour TOUCHED, so 03:45-05:15
        # put a third of its energy in 03:00, which it covers for 15 of its 90 minutes.
        aligned = _on_the_hour(s) and _on_the_hour(e)
        window = (e - s).total_seconds()
        kwh, region = c.kwh or 0.0, _region(c.grid_region)
        straddling += n_inside < n_full
        in_period, h0 = [], lo
        for _ in range(n_inside):
            if aligned:
                share = kwh / n_full
            else:
                covered = (min(e, h0 + _HOUR) - max(s, h0)).total_seconds()
                share = _part(kwh, covered, window)
            in_period.append(share)
            by_hour[(_hour_key(h0), region)].append({
                "kwh": share,
                "kg_co2e_per_kwh": c.kg_co2e_per_kwh or 0.0,
                "certificate_id": c.id,
                "certificate_ref": c.certificate_ref,
                "issuer": c.issuer,
                "technology": c.technology,
                # Spread over more than one hour: its production in this one is assumed.
                "apportioned": n_full > 1,
            })
            h0 += _HOUR
        if c.retired_for_period_id not in (None, period_id):
            from_restated.append((c, fsum(in_period)))
        if n_inside < n_full:
            # Produced before or after the period: in none of its hours, so in no figure
            # of this report, and counted as outside it. Its kWh is computed, not walked.
            covered = (min(e, lo + n_inside * _HOUR) - max(s, lo)).total_seconds()
            unplaced["straddling_outside_kwh"].append(
                kwh / n_full * (n_full - n_inside) if aligned
                else _part(kwh, window - covered, window))
        if n_full > 1:
            apportioned.append({
                "certificate_id": c.id, "certificate": f"{c.issuer}/{c.certificate_ref}",
                "production_start": c.production_start,
                "production_end": c.production_end, "hours_spread_over": n_full,
                "kwh_in_period": fsum(in_period)})
    sums = {k: fsum(unplaced[k]) for k in (
        "retired_for_another_period_kwh", "unparseable_window_kwh",
        "outside_period_kwh", "straddling_outside_kwh", "period_cannot_be_scoped_kwh")}
    where = ({"period_cannot_be_scoped": unscoped} if start is None
             else {"outside_period": outside})
    return (dict(by_hour), {"retired_for_another_period": retired_elsewhere,
                            "unparseable_window": unparseable, **where},
            {**sums, "placed": placed, "straddling": straddling, "retired_not_placed": retired,
             "from_restated": from_restated,
             "period_cannot_be_scoped_refs": sorted(
                 unplaced["period_cannot_be_scoped_refs"]),
             "apportioned": None if start is None else apportioned})


def _intensities(db: Session, start: datetime, end: datetime,
                 organisation_id: Optional[int] = None) -> tuple:
    """({(hour, region): {average, residual}}, what could not be used) — latest
    source/version wins per key.

    THE SAMPLE DATA'S RATES PRICE ONLY THE SAMPLE'S LOAD
    POST /demo/seed stores its day's grid intensities here, as reference rows every
    tenant reads: another organisation's own load in those hours was priced at the
    sample's made-up rates and its total published. A sample row
    (demo_sample.is_sample_grid_row) prices only a bucket in which every row of
    `organisation_id`'s load is the sample's (demo_sample.sample_load_buckets); in any
    other it is not used, and the bucket is returned (`sample_only`).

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
    from .demo_sample import is_sample_grid_row, sample_load_buckets
    rows = db.query(HourlyGridIntensity).order_by(HourlyGridIntensity.id).all()
    out, sub_hourly, unparseable, sample_only = {}, defaultdict(list), [], set()
    samples_own = None
    for r in rows:
        dt = _parse_hour(r.hour_start)
        if dt is None:
            unparseable.append({"grid_region": _region(r.grid_region),
                                "stored_as": r.hour_start})
            continue
        if not (start <= dt < end):
            continue
        key, _ = hour_start_key(r.hour_start)
        bucket = (_hour_key(dt), _region(r.grid_region))
        if is_sample_grid_row(r):
            if samples_own is None:
                samples_own = set() if organisation_id is None else sample_load_buckets(
                    db, organisation_id, start, end)
            if bucket not in samples_own:
                sample_only.add(bucket)
                continue
        sub_hourly[bucket].append(r.hour_start)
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
                 "sub_hourly": pieces, "unparseable": unparseable,
                 "sample_only": sample_only}

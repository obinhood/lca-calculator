"""The ONE rule for storing an hour of metered load, shared by every ingestion path.

Hourly load arrives two ways — the CSV upload and the Green Button (ESPI) import — and
both end in the same row. The row-level checks (a parseable hour, a finite non-negative
kWh, a grid region) and the upsert live here so that neither path can hold a partial
copy of them: a rule tightened in one copy and not the other is how a value one path
refuses gets stored by the other.

A rejected row is ABSENT, never stored as zero. The matcher reports an absent hour as a
coverage gap; a zero-load hour would score as perfectly matched.

PROVENANCE IS WRITTEN ON EVERY WRITE, INSERT OR OVERWRITE
An overwrite that updated `kwh` but left `source_file`, `source_format`, `source_ref`
or `estimated_kwh` from the previous writer would describe a figure it no longer holds
— a Green Button hour overwritten by a CSV row would keep claiming the utility had
flagged it as estimated. So the upsert sets all of them together.
"""
import math
from typing import Optional

from sqlalchemy.orm import Session

from ..models import HourlyLoad
from .hourly_scope2 import _hour_key, _parse_hour

SOURCE_FORMAT_CSV = "csv"


def check_load_row(hour_start: str, kwh, grid_region: str) -> tuple:
    """(kwh as float, None) when the row may be stored, else (None, rejection).

    The rejection is a dict with a `reason` (and, for an unparseable hour, the offending
    `value`). The reason strings are part of the CSV endpoint's response contract.
    """
    if _parse_hour(hour_start) is None:
        return None, {"reason": "unparseable hour_start", "value": hour_start}
    try:
        value = float(kwh)
    except (TypeError, ValueError):
        return None, {"reason": "non-numeric kwh"}
    if not math.isfinite(value) or value < 0:
        return None, {"reason": "kwh must be finite and >= 0"}
    if not grid_region:
        return None, {"reason": "missing grid_region"}
    return value, None


def store_load_row(db: Session, organisation_id: int, *, hour_start: str, kwh,
                   grid_region: str, metering_point: str, source_file: Optional[str],
                   source_format: str, estimated_kwh: Optional[float] = None,
                   source_ref: Optional[str] = None, replace_other_sources: bool = True
                   ) -> tuple:
    """Check one row and upsert it: (rejection or None, kWh it replaced or None).

    `estimated_kwh` is the part of this hour the source FLAGGED as estimated. None means
    the source has no way to flag estimation (CSV) — unknown, which is not the same
    answer as 0.0, "the source could have flagged it and did not".

    `replace_other_sources=False` is for a writer whose metering point was DERIVED, not
    named by the caller: it may overwrite only an hour that came from the same
    (source_format, source_ref). A different source under the same derived name is a
    different meter until someone says otherwise, and swapping its load for this one's
    would be silent. A CSV row always names its meter, so the CSV path keeps the default.
    """
    value, rejection = check_load_row(hour_start, kwh, grid_region)
    if rejection is not None:
        return rejection, None
    from .calc import _utcnow_iso
    existing = db.query(HourlyLoad).filter(
        HourlyLoad.organisation_id == organisation_id,
        HourlyLoad.metering_point == metering_point,
        HourlyLoad.hour_start == hour_start,
        HourlyLoad.entity_id.is_(None)).first()
    if existing is None:
        db.add(HourlyLoad(organisation_id=organisation_id, metering_point=metering_point,
                          hour_start=hour_start, kwh=value, grid_region=grid_region,
                          source_file=source_file, source_format=source_format,
                          source_ref=source_ref, estimated_kwh=estimated_kwh,
                          created_at=_utcnow_iso()))
        return None, None
    same_source = (source_ref is not None and existing.source_ref == source_ref
                   and existing.source_format == source_format)
    if not replace_other_sources and not same_source:
        return {"reason": f"this hour is already stored for metering point "
                          f"'{metering_point}' from a different source "
                          f"({existing.source_format or 'provenance not recorded'}, "
                          f"{existing.source_file or 'no file name'}). It may be a "
                          f"different meter that shares the name; it is not replaced "
                          f"unless metering_point names the meter explicitly"}, None
    previous = existing.kwh
    existing.kwh, existing.grid_region = value, grid_region
    existing.source_file = source_file
    existing.source_format = source_format
    existing.source_ref = source_ref
    existing.estimated_kwh = estimated_kwh
    return None, previous


def hours_stored_under_other_points(db: Session, organisation_id: int, source_format: str,
                                    source_ref: Optional[str], metering_point: str) -> dict:
    """{hour_start: {other metering points}} already supplied by this same source.

    The same usage point's hour stored under two names is two rows to the upsert and
    one meter's load counted twice by the matcher.
    """
    if source_ref is None:
        return {}
    out = {}
    for hour, point in db.query(HourlyLoad.hour_start, HourlyLoad.metering_point).filter(
            HourlyLoad.organisation_id == organisation_id,
            HourlyLoad.source_format == source_format,
            HourlyLoad.source_ref == source_ref,
            HourlyLoad.metering_point != metering_point,
            HourlyLoad.entity_id.is_(None)).all():
        out.setdefault(hour, set()).add(point)
    return out


def differently_spelled_hours(db: Session, organisation_id: int,
                              metering_point: str) -> dict:
    """{canonical hour: {stored spellings}} for rows NOT stored in canonical form.

    The upsert matches `hour_start` as a string, so "2027-01-01T13:00:00Z" and
    "2027-01-01T13:00:00" are two rows — and the matcher, which parses both to the same
    hour, sums them. A writer that stores the canonical spelling consults this first
    and refuses an hour already held under another spelling rather than double count it.
    """
    out = {}
    for (stored,) in db.query(HourlyLoad.hour_start).filter(
            HourlyLoad.organisation_id == organisation_id,
            HourlyLoad.metering_point == metering_point,
            HourlyLoad.entity_id.is_(None)).all():
        dt = _parse_hour(stored)
        if dt is None:
            continue
        key = _hour_key(dt)
        if stored != key:
            out.setdefault(key, set()).add(stored)
    return out

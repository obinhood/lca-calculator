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
                   source_ref: Optional[str] = None) -> tuple:
    """Check one row and upsert it: (rejection or None, kWh it replaced or None).

    `estimated_kwh` is the part of this hour the source FLAGGED as estimated. None means
    the source has no way to flag estimation (CSV) — unknown, which is not the same
    answer as 0.0, "the source could have flagged it and did not".

    Whether a writer may replace what is already under `metering_point` is decided by
    the writer for its whole source BEFORE it calls this (green_button_import), never
    hour by hour here: a per-hour rule refuses the colliding hours and keeps the rest,
    which interleaves two meters under one name. A CSV row names its own meter.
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
    previous = existing.kwh
    existing.kwh, existing.grid_region = value, grid_region
    existing.source_file = source_file
    existing.source_format = source_format
    existing.source_ref = source_ref
    existing.estimated_kwh = estimated_kwh
    return None, previous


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

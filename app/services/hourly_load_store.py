"""The ONE rule for storing an hour of metered load, shared by every ingestion path.

Hourly load arrives two ways — the CSV upload and the Green Button (ESPI) import — and
both end in the same row. The row-level checks (an hour start, a finite non-negative
kWh, a grid region) and the upsert live here so that neither path can hold a partial
copy of them: a rule tightened in one copy and not the other is how a value one path
refuses gets stored by the other.

A rejected row is ABSENT, never stored as zero. The matcher reports an absent hour as a
coverage gap; a zero-load hour would score as perfectly matched.

ONE HOUR, ONE KEY
Every row is stored under `hourly_time.hour_start_key`: the canonical UTC hour, so
"…T00:00:00Z", "…T00:00Z" and "…+00:00" upsert onto the "…T00:00:00" row instead of
becoming three more rows the matcher would sum. A value that does not start a UTC hour
is refused here, for every writer. Rows written before this rule may still hold an hour
under another spelling, or under two. (Twice under the SAME spelling — a file naming the
hour twice, stored without a flush between — the database now refuses, and migration
d41c7a9e2b10 resolved those stored.) A write into such an hour is refused
(`hours_not_stored_once`): which stored row it would replace is unknown, and updating one
of two leaves the other beside it — and the matcher withholds that hour.

PROVENANCE IS WRITTEN ON EVERY WRITE, INSERT OR OVERWRITE
An overwrite that updated `kwh` but left `source_file`, `source_format`, `source_ref`
or `estimated_kwh` from the previous writer would describe a figure it no longer holds
— a Green Button hour overwritten by a CSV row would keep claiming the utility had
flagged it as estimated. So the upsert sets all of them together.

ONE RULE FOR WHAT A METERING POINT MAY BE
The meter register refuses a point longer than MAX_POINT_CHARS or holding a control
character, and load was stored under one anyway: its period then read
register_incomplete, and the remedy the report offered (register it) was refused. So
`point_refusal` is the rule both apply: a row under such a point is refused here, and
the register (hourly_meter_register.valid_point) refuses the same points, so every point
load is stored under can be registered.

ONE ROW PER METER-HOUR, AT THE DATABASE TOO
The store looks for the hour, then writes, so two uploads of one hour that both looked
before either committed both inserted: the unique key treats a NULL entity as distinct,
and no row stored here has one. The hour was then stored twice, and withheld. So the
database refuses the second row (uq_hourly_load_point_hour_no_entity), and the rows a
look found absent are inserted by `insert_new_rows`, which names each one the database
refused: its hour holds the other upload's figure, and the caller reports it as already
stored (`stored_meanwhile_reason`), never as stored, and never as a 500.
"""
import math
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import savepoint
from ..models import HourlyLoad
from .csv_identifiers import text_cell
from .hourly_time import _hour_key, _parse_hour, _parse_instant, hour_start_key

SOURCE_FORMAT_CSV = "csv"
MAX_POINT_CHARS = 1024
POINT_RULE = (f"metering_point must be at most {MAX_POINT_CHARS} characters with no "
              f"control characters")

# The keys that hold one row per meter-hour, as each database names a refusal by them.
LOAD_HOUR_KEYS = ("uq_hourly_load_point_hour", "uq_hourly_load_point_hour_no_entity")
_SQLITE_LOAD_HOUR = tuple(f"UNIQUE constraint failed: {columns}" for columns in (
    "hourly_loads.organisation_id, hourly_loads.entity_id, hourly_loads.metering_point, "
    "hourly_loads.hour_start",
    "hourly_loads.organisation_id, hourly_loads.metering_point, hourly_loads.hour_start"))


def point_refusal(metering_point) -> Optional[str]:
    """POINT_RULE if `metering_point` breaks it, else None. Judged as the register and
    the report read a point: stripped (hourly_inputs.meter_of)."""
    point = text_cell(metering_point)
    if len(point) > MAX_POINT_CHARS or any(ord(c) < 32 for c in point):
        return POINT_RULE
    return None


def check_load_row(hour_start: str, kwh, grid_region: str, metering_point) -> tuple:
    """(kwh as float, canonical hour key, None) when the row may be stored, else
    (None, None, rejection).

    The rejection is a dict with a `reason` (and, for a bad hour, the offending
    `value`). The reason strings are part of the CSV endpoint's response contract.
    """
    key, rejection = hour_start_key(hour_start)
    if rejection is not None:
        return None, None, rejection
    try:
        value = float(kwh)
    except (TypeError, ValueError):
        return None, None, {"reason": "non-numeric kwh"}
    if not math.isfinite(value) or value < 0:
        return None, None, {"reason": "kwh must be finite and >= 0"}
    if not grid_region:
        return None, None, {"reason": "missing grid_region"}
    if point_refusal(metering_point):
        return None, None, {"reason": (
            f"{POINT_RULE}: the meter register refuses any other, so load stored under "
            f"this one could never be checked against the register")}
    return value, key, None


def store_load_row(db: Session, organisation_id: int, *, hour_start: str, kwh,
                   grid_region: str, metering_point: str, source_file: Optional[str],
                   source_format: str, estimated_kwh: Optional[float] = None,
                   source_ref: Optional[str] = None,
                   spellings: Optional[dict] = None, new_rows: list) -> tuple:
    """Check one row and upsert it: (rejection or None, kWh it replaced or None).

    An hour the meter does not hold yet is not inserted here: its row is appended to
    `new_rows`, and the caller inserts them all with `insert_new_rows` before it reports
    any as stored — another upload may store the hour first.

    `estimated_kwh` is the part of this hour the source FLAGGED as estimated. None means
    the source has no way to flag estimation (CSV) — unknown, which is not the same
    answer as 0.0, "the source could have flagged it and did not".

    `spellings` is `hours_not_stored_once` for this metering point, computed ONCE by a
    caller storing many rows (it is a scan of the meter); None computes it here. Every
    row this function writes is canonical and goes to an hour that held at most one
    canonical row, so the caller's copy stays valid while it writes.

    Whether a writer may replace what is already under `metering_point` is decided by
    the writer for its whole source BEFORE it calls this (green_button_import), never
    hour by hour here: a per-hour rule refuses the colliding hours and keeps the rest,
    which interleaves two meters under one name. A CSV row names its own meter.
    """
    value, key, rejection = check_load_row(hour_start, kwh, grid_region, metering_point)
    if rejection is not None:
        return rejection, None
    if spellings is None:
        spellings = hours_not_stored_once(db, organisation_id, metering_point)
    clash = spellings.get(key)
    if clash and len(clash) > 1:
        return {"reason": f"this hour is already stored {len(clash)} times for this "
                          f"metering point (as {sorted(clash)}); which row a new figure "
                          f"would replace is unknown, so it is not stored"}, None
    if clash:
        return {"reason": f"this hour is already stored for this metering point as "
                          f"{sorted(clash)}; storing it again under another spelling "
                          f"would double count it"}, None
    from .calc import _utcnow_iso
    existing = db.query(HourlyLoad).filter(
        HourlyLoad.organisation_id == organisation_id,
        HourlyLoad.metering_point == metering_point,
        HourlyLoad.hour_start == key,
        HourlyLoad.entity_id.is_(None)).first()
    if existing is None:
        new_rows.append(dict(
            organisation_id=organisation_id, entity_id=None, metering_point=metering_point,
            hour_start=key, kwh=value, grid_region=grid_region, source_file=source_file,
            source_format=source_format, source_ref=source_ref, estimated_kwh=estimated_kwh,
            created_at=_utcnow_iso()))
        return None, None
    previous = existing.kwh
    existing.kwh, existing.grid_region = value, grid_region
    existing.source_file = source_file
    existing.source_format = source_format
    existing.source_ref = source_ref
    existing.estimated_kwh = estimated_kwh
    return None, previous


def stored_meanwhile(exc) -> bool:
    """Whether the database refused an insert because its hour is already stored for
    that meter — what an insert decided by a look meets when another request stored the
    hour after the look. Any other refusal (the organisation deleted meanwhile) is not."""
    said = str(getattr(exc, "orig", exc))
    return (any(f'"{name}"' in said for name in LOAD_HOUR_KEYS)
            or said.strip() in _SQLITE_LOAD_HOUR)


def insert_new_rows(db: Session, rows: list) -> set:
    """Insert the rows store_load_row found absent: the indexes of those the database
    refused because another request stored their hour meanwhile. Every other row is
    inserted; any other refusal is raised.

    One statement for all of them, under a savepoint. Only if the database refuses it is
    each row inserted under its own, to find which hours were taken."""
    if not rows:
        return set()
    insert = HourlyLoad.__table__.insert()
    try:
        with savepoint(db):
            db.execute(insert, rows)
        return set()
    except IntegrityError as exc:
        if not stored_meanwhile(exc):
            raise
    refused = set()
    for i, row in enumerate(rows):
        try:
            with savepoint(db):
                db.execute(insert, [row])
        except IntegrityError as exc:
            if not stored_meanwhile(exc):
                raise
            refused.add(i)
    return refused


def stored_meanwhile_reason(again: str) -> str:
    """The rejection of a row insert_new_rows reported refused; `again` is how its
    writer replaces the hour (each path's own: an upload replaces the hour it names)."""
    return ("this hour is already stored for this metering point: another upload stored "
            "it while this one ran, so this figure was not stored, and the hour holds that "
            f"upload's figure. {again}")


def hours_not_stored_once(db: Session, organisation_id: int,
                          metering_point: str) -> dict:
    """{canonical hour: [stored spellings]} for every hour this meter does NOT hold as
    exactly one canonical row: an hour held under another spelling, or held more than
    once (under any spellings, the same one included).

    The upsert matches `hour_start` as a string and updates the FIRST row it finds, so a
    row written before every writer stored the canonical key — "2027-01-01T13:00:00Z",
    or "2027-01-01T13:15:00" — is not found by it, and a second row for that hour would
    be summed with it; and of two identical rows it updates one and leaves the other.
    A writer into any such hour is refused rather than double count it.
    """
    held = {}
    for (stored,) in db.query(HourlyLoad.hour_start).filter(
            HourlyLoad.organisation_id == organisation_id,
            HourlyLoad.metering_point == metering_point,
            HourlyLoad.entity_id.is_(None)).all():
        dt = _parse_hour(stored)
        if dt is None:
            continue
        held.setdefault(_hour_key(dt), []).append(stored)
    return {key: sorted(rows) for key, rows in held.items()
            if len(rows) > 1 or rows[0] != key}


def store_csv_rows(db: Session, organisation_id: int, records: list,
                   source_file: Optional[str]) -> dict:
    """Store CSV rows [(row number, hour_start, kwh, grid_region, metering_point)].

    One hour named twice for one meter IN THE SAME FILE — "…T00:00:00" and "…T00:00Z",
    or the same spelling twice — is refused on every row that names it: the file gives
    two figures for one meter-hour, and keeping either (the last, as an upsert would)
    is a guess. Rows that fail the row rule are refused with their own reason first,
    so they cannot make a valid row look duplicated.
    """
    rejected, valid = [], []
    for row, hour_start, kwh, region, point in records:
        _, key, rejection = check_load_row(hour_start, kwh, region, point)
        if rejection is not None:
            rejected.append({"row": row, **rejection})
        else:
            valid.append((row, hour_start, kwh, region, point, key))
    named = {}
    for row, *_, point, key in valid:
        named.setdefault((point, key), []).append(row)

    accepted = replaced = read_as_utc = 0
    spellings, new_rows, inserting = {}, [], []
    for row, hour_start, kwh, region, point, key in valid:
        twins = named[(point, key)]
        if len(twins) > 1:
            rejected.append({
                "row": row, "hour_start": key, "rows": twins,
                "reason": "this hour is named more than once in the file for this "
                          "metering point; which figure is right is unknown, so none "
                          "is stored"})
            continue
        if point not in spellings:
            spellings[point] = hours_not_stored_once(db, organisation_id, point)
        queued = len(new_rows)
        rejection, previous = store_load_row(
            db, organisation_id, hour_start=hour_start, kwh=kwh, grid_region=region,
            metering_point=point, source_file=source_file,
            source_format=SOURCE_FORMAT_CSV, spellings=spellings[point], new_rows=new_rows)
        if rejection is not None:
            rejected.append({"row": row, **rejection})
            continue
        if len(new_rows) > queued:          # a new hour: counted once it is inserted
            inserting.append((row, hour_start, key))
            continue
        accepted += 1
        replaced += previous is not None
        read_as_utc += not _parse_instant(hour_start)[1]
    refused = insert_new_rows(db, new_rows)
    for i, (row, hour_start, key) in enumerate(inserting):
        if i in refused:
            rejected.append({"row": row, "hour_start": key, "reason": stored_meanwhile_reason(
                "Upload this row again to replace it.")})
            continue
        accepted += 1
        read_as_utc += not _parse_instant(hour_start)[1]
    rejected.sort(key=lambda r: r["row"])
    return {"accepted": accepted, "replaced": replaced, "rejected": rejected,
            "read_as_utc": read_as_utc}

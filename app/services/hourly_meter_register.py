"""The meter register: which metering points an organisation HAS, so hourly Scope 2
coverage can see a meter that sent nothing.

WHY
Coverage (hourly_coverage) is counted per meter, and a meter was known only from its own
load rows. A meter with no row in the period was invisible: the report counted the meters
it saw, read the period complete and published a total that left that site's whole
consumption out. Nothing recorded which meters exist, so nothing could say one was silent.

WITH A REGISTER (any row in hourly_meters)
Every registered meter active during any part of the period is expected, under the rule a
meter with load already meets: a row in every hour of the period. One that sent nothing is
listed in coverage as short with 0 hours, so the total is withheld and the reason names
it. A meter active for only part of the period is expected in all of it, as a meter
commissioned mid-period always was: its other hours are completed with explicit 0 kWh
rows. The register says a meter existed; only a row says what it drew.

A meter with load that is not registered for the period keeps its load (the load is real)
and is flagged, in coverage and in the warning. It is still held to every hour of the
period like any meter with load, but the period's meter set is NOT verified: a register
that lacks a meter that reported may lack one that did not.

WITHOUT A REGISTER
Nothing in the figures changes and nothing is withheld: every organisation had none when
this was added. Every statement of completeness carries `meter_set: "not_verified"`:
completeness is checked only against the meters that reported.

Matched by (metering point, entity), exactly as coverage counts meters (hourly_inputs.
meter_of): load stored as "7" is not registered meter "007", and is flagged as such.

A REPORT THAT IS NOT AVAILABLE
With no load scored in a period, the register is still checked for it: the reason names
every registered meter it expected, and `meter_set` is labelled as it is elsewhere. A
period with no hours (not found, no usable dates) cannot be scoped, so `meter_set` is
null: unknown, never verified.

Every read of the register is `registered_rows`. A Green Button import reports and can
register the points it stored (green_button_register), through `add`, which commits
nothing.
"""
import logging
import re
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import HourlyMeter, ReportingEntity
from .csv_identifiers import DEFAULT_METER, text_cell
from .hourly_inputs import meter_of

log = logging.getLogger("app.hourly_meters")

NOT_VERIFIED = "not_verified"
REGISTER_INCOMPLETE = "register_incomplete"
VERIFIED = "verified_against_register"

# Per meter in hour_coverage.meters, only when the organisation has a register.
EXPECTED = "expected"
NOT_REGISTERED = "not_registered"
OTHER_DATES = "registered_for_other_dates"

MAX_POINT_CHARS = 1024
MAX_LABEL_CHARS = 200
_LISTED = 50
_NAMED = 3
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")

_SET_NOTE = {
    NOT_VERIFIED: (
        "not verified: this organisation has no meter register, so a meter with no load "
        "rows in this period cannot be detected and its consumption would be missing "
        "here without any sign; see hour_coverage.meter_register"),
    REGISTER_INCOMPLETE: (
        "not verified: meters with load in this period are not in the meter register "
        "for it, so the register may also lack meters that sent nothing; see "
        "hour_coverage.meter_register"),
    VERIFIED: (
        "checked against the meter register: every meter with load is registered, and "
        "every registered meter active in the period is counted; see "
        "hour_coverage.meter_register"),
}


class RegisterRefused(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# --- the register itself --------------------------------------------------------------

def parse_day(value: Optional[str], name: str) -> Optional[str]:
    """YYYY-MM-DD, or None if not given. Anything else is refused, never guessed: a
    datetime would be cut to its day, and Python 3.11 also reads "20270101" and
    "2027-W01-1" as dates."""
    if value is None:
        return None
    v = value.strip()
    try:
        if not _DAY.fullmatch(v):
            raise ValueError
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise RegisterRefused(400, f"{name} must be a date written YYYY-MM-DD "
                                   f"(an inclusive day), not {value!r}")


def view(m: HourlyMeter) -> dict:
    return {"id": m.id, "metering_point": m.metering_point, "entity_id": m.entity_id,
            "label": m.label, "active_from": m.active_from, "active_to": m.active_to,
            "created_at": m.created_at, "retired_at": m.retired_at}


def _name(point: str, entity: Optional[int]) -> str:
    return f"meter {point!r}" + ("" if entity is None else f" (entity {entity})")


def registered_rows(db: Session, organisation_id: int) -> list:
    """The organisation's register, in id order. Every read of it goes through here."""
    return db.query(HourlyMeter).filter(
        HourlyMeter.organisation_id == organisation_id).order_by(HourlyMeter.id).all()


def register(db: Session, organisation_id: int, *, metering_point: Optional[str],
             entity_id: Optional[int], label: Optional[str], active_from: Optional[str],
             active_to: Optional[str], actor: str, now: str) -> dict:
    """Add a meter to the organisation's register. RegisterRefused on bad input."""
    try:
        m = add(db, organisation_id, metering_point=metering_point, entity_id=entity_id,
                label=label, active_from=active_from, active_to=active_to, now=now)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise RegisterRefused(409, f"{_name(text_cell(metering_point), entity_id)} is "
                                   f"already registered")
    db.refresh(m)
    log.info("hourly meter registered", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor}})
    return view(m)


def add(db: Session, organisation_id: int, *, metering_point: Optional[str],
        entity_id: Optional[int], label: Optional[str], active_from: Optional[str],
        active_to: Optional[str], now: str) -> HourlyMeter:
    """Validate and add a meter in the caller's transaction, WITHOUT committing, so a
    write that registers meters as part of something else (a Green Button import) keeps
    both or neither. Flushed, so it has its id. RegisterRefused on bad input; the caller
    commits, and logs who registered it."""
    point = text_cell(metering_point)
    if not point:
        raise RegisterRefused(400, (
            f"metering_point is required: name the meter as its load rows store it "
            f"(the meter a CSV row with a blank metering_point cell goes to is "
            f"{DEFAULT_METER!r})"))
    if len(point) > MAX_POINT_CHARS or any(ord(c) < 32 for c in point):
        raise RegisterRefused(400, f"metering_point must be at most {MAX_POINT_CHARS} "
                                   f"characters with no control characters")
    label = (label or "").strip() or None
    if label is not None and len(label) > MAX_LABEL_CHARS:
        raise RegisterRefused(400, f"label must be at most {MAX_LABEL_CHARS} characters")
    start, stop = parse_day(active_from, "active_from"), parse_day(active_to, "active_to")
    if start and stop and stop < start:
        raise RegisterRefused(400, "active_to is before active_from")
    if entity_id is not None and db.query(ReportingEntity).filter(
            ReportingEntity.id == entity_id,
            ReportingEntity.organisation_id == organisation_id).first() is None:
        raise RegisterRefused(404, "entity not found for this organisation")
    same = db.query(HourlyMeter).filter(
        HourlyMeter.organisation_id == organisation_id,
        HourlyMeter.metering_point == point,
        HourlyMeter.entity_id.is_(None) if entity_id is None
        else HourlyMeter.entity_id == entity_id).first()
    if same is not None:
        raise RegisterRefused(409, (
            f"{_name(point, entity_id)} is already registered (id {same.id}); retire it "
            f"with POST /hourly/meters/{same.id}/retire to change when it stopped"))
    m = HourlyMeter(organisation_id=organisation_id, entity_id=entity_id,
                    metering_point=point, label=label, active_from=start,
                    active_to=stop, created_at=now)
    db.add(m)
    db.flush()
    return m


def retire(db: Session, organisation_id: int, meter_id: int, *,
           active_to: Optional[str], actor: str, now: str) -> dict:
    """Set a meter's last active day. The row stays: earlier periods still expect it.

    Calling it again moves the day (a correction) and returns the day it replaced, which
    is also logged with who moved it."""
    stop = parse_day(active_to, "active_to")
    if stop is None:
        raise RegisterRefused(400, "active_to is required: the last day the meter was "
                                   "active, YYYY-MM-DD")
    m = db.query(HourlyMeter).filter(HourlyMeter.id == meter_id,
                                     HourlyMeter.organisation_id == organisation_id).first()
    if m is None:
        raise RegisterRefused(404, "meter not found for this organisation")
    if m.active_from and stop < m.active_from:
        raise RegisterRefused(400, f"active_to {stop} is before the meter's active_from "
                                   f"{m.active_from}")
    previous = m.active_to
    m.active_to, m.retired_at = stop, now
    db.commit()
    db.refresh(m)
    log.info("hourly meter retired", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor,
        "active_to": stop, "previous_active_to": previous}})
    return {**view(m), "previous_active_to": previous}


# --- what the hourly report expects ---------------------------------------------------

def _active_in(m: HourlyMeter, start: datetime, end: datetime) -> bool:
    """Active during any part of [start, end). Days are inclusive. An unreadable stored
    day is read as no bound: a meter is never dropped from a period on a guess."""
    first = _parse_stored(m.active_from)
    last = _parse_stored(m.active_to)
    return ((first is None or first < end)
            and (last is None or last + timedelta(days=1) > start))


def _parse_stored(value: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.combine(date.fromisoformat(value), datetime.min.time())
    except (TypeError, ValueError):
        return None


def check(db: Session, organisation_id: int, start: datetime, end: datetime,
          held: dict) -> dict:
    """Judge the meters with load (`held`: {(meter, entity): hours}) against the register.

    Returns `held` with every expected meter that sent nothing added at 0 hours (so
    coverage lists it as short and the total is withheld), the status, each meter's
    standing in the register, and the wording for the payload."""
    rows = registered_rows(db, organisation_id)
    if not rows:
        return {"held": held, "status": NOT_VERIFIED, "standing": None,
                "block": _block(NOT_VERIFIED, rows, {}, [], []),
                "reason": None, "warning": None}
    registered = {(meter_of(m.metering_point), m.entity_id): m for m in rows}
    expected = {k: m for k, m in registered.items() if _active_in(m, start, end)}
    silent = [m for k, m in expected.items() if k not in held]
    held = {**held, **{k: set() for k in expected if k not in held}}
    standing = {k: EXPECTED if k in expected
                else OTHER_DATES if k in registered else NOT_REGISTERED for k in held}
    outside = sorted((k for k, s in standing.items() if s != EXPECTED),
                     key=lambda k: (k[0], k[1] is not None, k[1] or 0))
    status = REGISTER_INCOMPLETE if outside else VERIFIED
    unregistered = [{"metering_point": p, "entity_id": e, "register": standing[(p, e)],
                     **({"registered_as": view(registered[(p, e)])}
                        if (p, e) in registered else {})} for p, e in outside]
    return {"held": held, "status": status, "standing": standing,
            "block": _block(status, rows, expected, silent, unregistered),
            "reason": _silent_text(silent, len(expected)) if silent else None,
            "warning": " ".join(filter(None, (
                _silent_text(silent, len(expected)) if silent else None,
                _outside_text(unregistered)))) or None}


def labels(reg: dict) -> dict:
    """Spliced beside every statement of completeness in the hourly payload."""
    return {"meter_set": reg["status"], "meter_set_note": _SET_NOTE[reg["status"]]}


def unavailable_coverage(reg: dict) -> dict:
    """`hour_coverage` of a report that is not available: no hour is scored, but the
    register is still checked for the period, so the meters it expected are named."""
    return {**labels(reg), "meter_register": reg["block"], "warning": reg["warning"]}


_UNSCOPED = {
    "not_found": "there is no such reporting period for this organisation",
    "no_dates": "the reporting period has no usable start/end date",
}


def unscoped_labels(why: str) -> dict:
    """`meter_set` of a report whose period has no hours: which registered meters were
    active in it cannot be determined, so the meter set is not judged at all. NULL, never
    `verified_against_register` and never `not_verified`: it is unknown, not checked."""
    return {"meter_set": None, "meter_set_note": (
        f"cannot be judged: {_UNSCOPED[why]}, so which meters were expected in it, "
        f"registered or not, cannot be determined; nothing here is checked against the "
        f"meter register")}


def annotate(meters: list, reg: dict) -> None:
    """Each coverage entry's standing in the register; untouched with no register."""
    if reg["standing"] is None:
        return
    for m in meters:
        m["register"] = reg["standing"][(m["metering_point"], m["entity_id"])]


def _block(status, rows, expected, silent, unregistered) -> dict:
    return {
        "status": status,
        "registered_meters": len(rows),
        "expected_in_period": len(expected),
        "expected_without_load_data_count": len(silent),
        "expected_without_load_data": [view(m) for m in silent[:_LISTED]],
        "with_load_not_in_register_count": len(unregistered),
        "with_load_not_in_register": unregistered[:_LISTED],
        "note": _NOTE[status](len(unregistered)),
    }


_NOTE = {
    NOT_VERIFIED: lambda _n: (
        "This organisation has no meter register. Completeness is checked only against "
        "the meters that reported: a meter with no load row in this period cannot be "
        "detected, so every figure here, the total included, would leave its "
        "consumption out without any sign. Registering every metering point (POST "
        "/hourly/meters) enables the check: each registered meter active during the "
        "period is then expected in every hour of it."),
    REGISTER_INCOMPLETE: lambda n: (
        f"{n} meter(s) with load in this period are not in the meter register for it "
        f"(see with_load_not_in_register). Their load is real and is counted. But a "
        f"register that lacks a meter that reported may lack one that did not, so which "
        f"meters exist is not verified: register each (POST /hourly/meters), or correct "
        f"its last active day (POST /hourly/meters/{{id}}/retire)."),
    VERIFIED: lambda _n: (
        "Every meter with load in the period is in the meter register, and every "
        "registered meter active during any part of it is expected in every hour of it "
        "(see meters). The register is the organisation's own statement of which meters "
        "it has; a meter left out of it is not seen."),
}


def _silent_text(silent: list, expected: int) -> str:
    named = "; ".join(
        f"{_name(m.metering_point, m.entity_id)} (register id {m.id}"
        + (f", {m.label!r}" if m.label else "")
        + f", active {m.active_from or 'from no recorded start'} to "
          f"{m.active_to or 'no end'})" for m in silent[:_NAMED])
    more = (f"; and {len(silent) - _NAMED} more" if len(silent) > _NAMED else "")
    return (f"{len(silent)} of the {expected} registered meter(s) active during the "
            f"period have no load data in it at all: {named}{more}; see "
            f"hour_coverage.meter_register. A registered meter is expected in every hour "
            f"of a period it was active in. If it was not active in this one, record its "
            f"last active day (POST /hourly/meters/{{id}}/retire); if it was active and "
            f"drew nothing, upload 0 kWh rows for its hours.")


def _outside_text(unregistered: list) -> Optional[str]:
    if not unregistered:
        return None
    named = "; ".join(f"{_name(u['metering_point'], u['entity_id'])} ({u['register']})"
                      for u in unregistered[:_NAMED])
    more = (f"; and {len(unregistered) - _NAMED} more"
            if len(unregistered) > _NAMED else "")
    return (f"{len(unregistered)} meter(s) with load in this period are not in the meter "
            f"register for it: {named}{more}; see hour_coverage.meter_register. Their "
            f"load is counted, but which meters exist is not verified.")

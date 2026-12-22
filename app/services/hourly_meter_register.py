"""The meter register: which metering points an organisation HAS, so hourly Scope 2
coverage can see a meter that sent nothing.

WHY
Coverage (hourly_coverage) is counted per meter, and a meter was known only from its own
load rows. A meter with no row in the period was invisible: the report counted the meters
it saw, read the period complete and published a total that left that site's whole
consumption out. Nothing recorded which meters exist, so nothing could say one was silent.

WITH A REGISTER (any row in hourly_meters not withdrawn)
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

CORRECTED, WITHDRAWN, AND READ AS IT STANDS NOW
A registration is corrected or withdrawn by hourly_meter_corrections. A withdrawn meter
was never the organisation's, or was registered in error: it is in no period's register.
Every read of the register goes through `registered_rows`, which leaves it out. Every
change (register, retire, correct, withdraw) writes an append-only revision naming who
made it and each changed field's value before and after. The hourly report is computed
live, not frozen into a run, so a change to the register changes the report for every
period it touches, past periods included; the report says when the register last
changed.

A REPORT THAT IS NOT AVAILABLE
With no load scored in a period, the register is still checked for it: the reason names
every registered meter it expected, and `meter_set` is labelled as it is elsewhere. A
period with no hours (not found, no usable dates) cannot be scoped, so `meter_set` is
null: unknown, never verified.

ONE LIVE REGISTRATION PER POINT
The database refuses a second live registration of a (metering point, entity), with an
entity or without one (models.HourlyMeter's two partial unique indexes). The check before
a write (`live_duplicate`) only lets the 409 name the registration already there: two
requests can both pass it, and every writer turns the database's refusal into an answer,
never a 500: register and the correction a 409, a Green Button import a point reported
as already registered (`registered_meanwhile` names the registration where it can).

REGISTERED AS PART OF SOMETHING ELSE
`add` registers a meter, with its `registered` revision, WITHOUT committing: a Green
Button import (green_button_register) registers the points it stored in the import's own
transaction, so a refused file registers nothing. `register` is `add` and a commit.
"""
import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import HourlyMeter, HourlyMeterRevision, ReportingEntity
from .csv_identifiers import DEFAULT_METER, text_cell
from .hourly_inputs import meter_of, unplaced_meters
from .hourly_meter_wording import _name, _outside_text, _silent_text, _unplaced_text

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


# --- validation, shared by register and the correction (hourly_meter_corrections) ------

def valid_point(metering_point: Optional[str]) -> str:
    """The metering point as the load rows store it: stripped, as the CSV upload strips
    the cell. Required, bounded, no control characters."""
    point = text_cell(metering_point)
    if not point:
        raise RegisterRefused(400, (
            f"metering_point is required: name the meter as its load rows store it "
            f"(the meter a CSV row with a blank metering_point cell goes to is "
            f"{DEFAULT_METER!r})"))
    if len(point) > MAX_POINT_CHARS or any(ord(c) < 32 for c in point):
        raise RegisterRefused(400, f"metering_point must be at most {MAX_POINT_CHARS} "
                                   f"characters with no control characters")
    return point


def valid_label(label: Optional[str]) -> Optional[str]:
    label = (label or "").strip() or None
    if label is not None and len(label) > MAX_LABEL_CHARS:
        raise RegisterRefused(400, f"label must be at most {MAX_LABEL_CHARS} characters")
    return label


def valid_window(start: Optional[str], stop: Optional[str]) -> None:
    if start and stop and stop < start:
        raise RegisterRefused(400, "active_to is before active_from")


def valid_entity(db: Session, organisation_id: int, entity_id: Optional[int]) -> None:
    if entity_id is not None and db.query(ReportingEntity).filter(
            ReportingEntity.id == entity_id,
            ReportingEntity.organisation_id == organisation_id).first() is None:
        raise RegisterRefused(404, "entity not found for this organisation")


def live_duplicate(db: Session, organisation_id: int, point: str,
                   entity_id: Optional[int], *, other_than: Optional[int] = None):
    """The live registration of (point, entity), if any; a withdrawn meter holds no key.
    Checked before a write so the 409 can name it. Two requests can both pass the check;
    the database then refuses the second (models.HourlyMeter's unique indexes, with and
    without an entity), and `registered_meanwhile` names what the first registered."""
    q = db.query(HourlyMeter).filter(
        HourlyMeter.organisation_id == organisation_id,
        HourlyMeter.withdrawn_at.is_(None),
        HourlyMeter.metering_point == point,
        HourlyMeter.entity_id.is_(None) if entity_id is None
        else HourlyMeter.entity_id == entity_id)
    if other_than is not None:
        q = q.filter(HourlyMeter.id != other_than)
    return q.order_by(HourlyMeter.id).first()


def registered_meanwhile(db: Session, organisation_id: int, point: str,
                         entity_id: Optional[int], *, other_than: Optional[int] = None):
    """After the database refused a write of (point, entity): the 409 naming the live
    registration another request made since the check, or None if there is none."""
    same = live_duplicate(db, organisation_id, point, entity_id, other_than=other_than)
    return None if same is None else RegisterRefused(409, (
        f"{_name(point, entity_id)} is already registered (id {same.id}): another "
        f"request registered it while this one ran, and the database refuses a second "
        f"live registration"))


def own_meter(db: Session, organisation_id: int, meter_id: int) -> HourlyMeter:
    """This organisation's meter, or 404: another organisation's id is the same 404 as an
    id that does not exist."""
    m = db.query(HourlyMeter).filter(HourlyMeter.id == meter_id,
                                     HourlyMeter.organisation_id == organisation_id).first()
    if m is None:
        raise RegisterRefused(404, "meter not found for this organisation")
    return m


def refuse_if_withdrawn(m: HourlyMeter) -> None:
    if m.withdrawn_at is not None:
        raise RegisterRefused(409, (
            f"{_name(m.metering_point, m.entity_id)} (id {m.id}) was withdrawn on "
            f"{m.withdrawn_at} and is in no period's register; withdrawal is final. "
            f"Register the meter again (POST /hourly/meters) if it is the "
            f"organisation's."))


# --- the history -----------------------------------------------------------------------

def record(db: Session, m: HourlyMeter, action: str, changes: dict, *,
           reason: Optional[str], actor: str, actor_user_id: Optional[int],
           now: str) -> HourlyMeterRevision:
    """Append one revision, in the caller's transaction. `changes` is {field: {"before":
    v, "after": v}} for every column the change set."""
    rev = HourlyMeterRevision(
        organisation_id=m.organisation_id, hourly_meter_id=m.id, action=action,
        changes=json.dumps(changes, sort_keys=True), reason=reason, actor=actor,
        actor_user_id=actor_user_id, at=now)
    db.add(rev)
    return rev


def last_changed_at(db: Session, organisation_id: int) -> Optional[str]:
    """When the register last changed: the latest revision, or for a meter registered
    before revisions were kept, its registration or retirement (the only changes there
    were then, each stamped on the row). Withdrawn meters count: withdrawing one changed
    the register. None only when nothing was ever registered."""
    stamps = [db.query(func.max(HourlyMeterRevision.at)).filter(
        HourlyMeterRevision.organisation_id == organisation_id).scalar()]
    stamps += db.query(func.max(HourlyMeter.created_at), func.max(HourlyMeter.retired_at),
                       func.max(HourlyMeter.withdrawn_at)).filter(
        HourlyMeter.organisation_id == organisation_id).one()
    stamps = [s for s in stamps if s]
    return max(stamps) if stamps else None


def register(db: Session, organisation_id: int, *, metering_point: Optional[str],
             entity_id: Optional[int], label: Optional[str], active_from: Optional[str],
             active_to: Optional[str], actor: str, actor_user_id: Optional[int],
             now: str) -> dict:
    """Add a meter to the organisation's register, with a `registered` revision naming
    who did. RegisterRefused on bad input."""
    try:
        m = add(db, organisation_id, metering_point=metering_point, entity_id=entity_id,
                label=label, active_from=active_from, active_to=active_to, reason=None,
                actor=actor, actor_user_id=actor_user_id, now=now)
        db.commit()
    except IntegrityError:
        db.rollback()
        point = text_cell(metering_point)
        raise registered_meanwhile(db, organisation_id, point, entity_id) or \
            RegisterRefused(409, f"{_name(point, entity_id)} is already registered")
    db.refresh(m)
    log.info("hourly meter registered", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor}})
    return view(m)


def add(db: Session, organisation_id: int, *, metering_point: Optional[str],
        entity_id: Optional[int], label: Optional[str], active_from: Optional[str],
        active_to: Optional[str], reason: Optional[str], actor: str,
        actor_user_id: Optional[int], now: str) -> HourlyMeter:
    """Validate and add a meter with its `registered` revision, in the caller's
    transaction and WITHOUT committing, so a write that registers meters as part of
    something else (a Green Button import) keeps both or neither. Flushed, so it has its
    id. RegisterRefused on bad input; IntegrityError if a live-point index refuses it at
    flush (registered by another request since the check). The caller commits, and logs
    who registered it."""
    point = valid_point(metering_point)
    label = valid_label(label)
    start, stop = parse_day(active_from, "active_from"), parse_day(active_to, "active_to")
    valid_window(start, stop)
    valid_entity(db, organisation_id, entity_id)
    same = live_duplicate(db, organisation_id, point, entity_id)
    if same is not None:
        raise RegisterRefused(409, (
            f"{_name(point, entity_id)} is already registered (id {same.id}); retire it "
            f"with POST /hourly/meters/{same.id}/retire to change when it stopped, or "
            f"correct it with POST /hourly/meters/{same.id}/correct"))
    m = HourlyMeter(organisation_id=organisation_id, entity_id=entity_id,
                    metering_point=point, label=label, active_from=start,
                    active_to=stop, created_at=now)
    db.add(m)
    db.flush()
    record(db, m, "registered", {
        k: {"before": None, "after": v} for k, v in (
            ("metering_point", point), ("entity_id", entity_id), ("label", label),
            ("active_from", start), ("active_to", stop)) if v is not None},
        reason=reason, actor=actor, actor_user_id=actor_user_id, now=now)
    db.flush()
    return m


def retire(db: Session, organisation_id: int, meter_id: int, *,
           active_to: Optional[str], actor: str, actor_user_id: Optional[int],
           now: str) -> dict:
    """Set a meter's last active day. The row stays: earlier periods still expect it.

    Calling it again moves the day (a correction) and returns the day it replaced. Each
    call writes a `retired` revision with who moved it, and is logged."""
    stop = parse_day(active_to, "active_to")
    if stop is None:
        raise RegisterRefused(400, "active_to is required: the last day the meter was "
                                   "active, YYYY-MM-DD")
    m = own_meter(db, organisation_id, meter_id)
    refuse_if_withdrawn(m)
    if m.active_from and stop < m.active_from:
        raise RegisterRefused(400, f"active_to {stop} is before the meter's active_from "
                                   f"{m.active_from}")
    previous, previous_at = m.active_to, m.retired_at
    m.active_to, m.retired_at = stop, now
    rev = record(db, m, "retired", {
        k: {"before": b, "after": a} for k, b, a in (
            ("active_to", previous, stop), ("retired_at", previous_at, now)) if b != a},
        reason=None, actor=actor, actor_user_id=actor_user_id, now=now)
    db.commit()
    db.refresh(m)
    log.info("hourly meter retired", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor,
        "active_to": stop, "previous_active_to": previous}})
    return {**view(m), "previous_active_to": previous, "revision_id": rev.id}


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


def registered_rows(db: Session, organisation_id: int) -> list:
    """The organisation's register: every meter registered and not withdrawn, in id
    order. THE one read of the register; a withdrawn meter is in no period's."""
    return db.query(HourlyMeter).filter(
        HourlyMeter.organisation_id == organisation_id,
        HourlyMeter.withdrawn_at.is_(None)).order_by(HourlyMeter.id).all()


def check(db: Session, organisation_id: int, start: datetime, end: datetime,
          held: dict, unreadable: list = ()) -> dict:
    """Judge the meters with load (`held`: {(meter, entity): hours}) against the register.

    Returns `held` with every expected meter that sent nothing added at 0 hours (so
    coverage lists it as short and the total is withheld), the status, each meter's
    standing in the register, and the wording for the payload. A row in `unreadable`
    (hourly_inputs: its hour cannot be read) may be this period's, so its meter is judged
    too: one outside the register for the period leaves the register unverified, and a
    silent registered meter holding such rows is not said to have sent nothing."""
    rows = registered_rows(db, organisation_id)
    changed = last_changed_at(db, organisation_id)
    if not rows:
        return {"held": held, "status": NOT_VERIFIED, "standing": None,
                "block": _block(NOT_VERIFIED, rows, {}, [], [], [], changed),
                "reason": None, "warning": None}
    order = lambda k: (k[0], k[1] is not None, k[1] or 0)  # noqa: E731
    registered = {(meter_of(m.metering_point), m.entity_id): m for m in rows}
    expected = {k: m for k, m in registered.items() if _active_in(m, start, end)}
    unplaced = unplaced_meters(db, organisation_id, unreadable)
    silent = [m for k, m in expected.items() if k not in held]
    unread = sum(1 for k in expected if k not in held and k in unplaced)
    held = {**held, **{k: set() for k in expected if k not in held}}
    standing = {k: EXPECTED if k in expected
                else OTHER_DATES if k in registered else NOT_REGISTERED for k in held}
    outside = sorted((k for k, s in standing.items() if s != EXPECTED), key=order)
    doubtful = sorted((k for k in unplaced if k not in held), key=order)

    def listed(keys, of):
        return [{"metering_point": p, "entity_id": e, "register": of(p, e),
                 **({"registered_as": view(registered[(p, e)])}
                    if (p, e) in registered else {})} for p, e in keys]
    unregistered = listed(outside, lambda p, e: standing[(p, e)])
    unplaced_out = listed(doubtful, lambda p, e: OTHER_DATES if (p, e) in registered
                          else NOT_REGISTERED)
    status = REGISTER_INCOMPLETE if outside or doubtful else VERIFIED
    reason = _silent_text(silent, len(expected), unread) if silent else None
    return {"held": held, "status": status, "standing": standing,
            "block": _block(status, rows, expected, silent, unregistered, unplaced_out,
                            changed),
            "reason": reason,
            "warning": " ".join(filter(None, (
                reason, _outside_text(unregistered), _unplaced_text(unplaced_out))))
            or None}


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


def _block(status, rows, expected, silent, unregistered, unplaced, changed) -> dict:
    return {
        "status": status,
        "registered_meters": len(rows),
        "expected_in_period": len(expected),
        "expected_without_load_data_count": len(silent),
        "expected_without_load_data": [view(m) for m in silent[:_LISTED]],
        "with_load_not_in_register_count": len(unregistered),
        "with_load_not_in_register": unregistered[:_LISTED],
        "unreadable_load_not_in_register_count": len(unplaced),
        "unreadable_load_not_in_register": unplaced[:_LISTED],
        "note": _NOTE[status](len(unregistered), len(unplaced)),
        # The report is live: say which register it read, and when that last changed.
        "register_read_as": "as_it_stands_now",
        "register_last_changed_at": changed,
        "register_read_note": _READ_NOTE,
    }


_READ_NOTE = (
    "The register is read as it stands now, not as it stood when the period ended or "
    "when this report was last read: the hourly report is computed live, not frozen into "
    "a run, so registering, retiring, correcting or withdrawing a meter changes this "
    "report for every period that meter's days touch, past periods included. "
    "register_last_changed_at is the latest such change (null: nothing was ever "
    "registered); each meter's changes, with who made them, are at GET "
    "/hourly/meters/{id}/history.")

_NOTE = {
    NOT_VERIFIED: lambda _n, _u: (
        "This organisation has no meter register. Completeness is checked only against "
        "the meters that reported: a meter with no load row in this period cannot be "
        "detected, so every figure here, the total included, would leave its "
        "consumption out without any sign. Registering every metering point (POST "
        "/hourly/meters) enables the check: each registered meter active during the "
        "period is then expected in every hour of it."),
    REGISTER_INCOMPLETE: lambda n, u: " ".join(filter(None, (
        f"{n} meter(s) with load in this period are not in the meter register for it "
        f"(see with_load_not_in_register). Their load is real and is counted." if n
        else None,
        f"{u} meter(s) not in the register for this period have stored load rows whose "
        f"hour cannot be read (see unreadable_load_not_in_register): their load may be "
        f"this period's." if u else None))) + (
        f" But a "
        f"register that lacks a meter that reported may lack one that did not, so which "
        f"meters exist is not verified: register each (POST /hourly/meters); or, where "
        f"a registration was meant to match it, correct that registration's metering "
        f"point or entity as the load stores them, or its active days (POST "
        f"/hourly/meters/{{id}}/correct)."),
    VERIFIED: lambda _n, _u: (
        "Every meter with load in the period is in the meter register, and every "
        "registered meter active during any part of it is expected in every hour of it "
        "(see meters). The register is the organisation's own statement of which meters "
        "it has; a meter left out of it is not seen."),
}


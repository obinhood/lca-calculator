"""Retiring, correcting and withdrawing a meter registration, and reading what changed.

WHY
The meter register (hourly_meter_register) decides whether an hourly Scope 2 total is
published: a registered meter active in a period that sent no load withholds it. But a
registration could not be corrected. A mistyped metering point ("007" for load stored as
"7"), the wrong entity or a wrong first day stayed wrong forever; a mistyped meter is
silent in every period, so it withheld every total, and the only way out was a false
retirement date. A retirement could not be undone, and a meter registered in error could
not be removed. Only a registration's current state was kept: who registered a meter, and
every earlier value of a corrected field, was lost, though these records decide whether a
published figure is withheld.

CORRECT (POST /hourly/meters/{id}/correct)
Any of metering_point, entity_id, label, active_from, active_to, with a required reason.
A field present is set, present as null is cleared, and absent is untouched: `active_to:
null` un-retires the meter (and clears retired_at), `entity_id: null` means no entity.
Every value is validated by the same functions `register` uses. Refused, changing
nothing: nothing would change (400), the window inverts (400), the new (point, entity) is
another live registration (409, also when another request registered it after the check:
the database refuses it, entity or none), an entity not of this organisation (404), a
meter not of this organisation (404), a withdrawn meter (409).

RETIRE (POST /hourly/meters/{id}/retire)
A meter's last active day. The row stays: earlier periods still expect it. No reason is
asked: a retirement records when the meter stopped, and its revision says who recorded it.

WITHDRAW (POST /hourly/meters/{id}/withdraw)
For a meter that was never the organisation's, or was registered in error (a duplicate
under another spelling, say). It leaves the register for every period, its row and
history stay, and it is final. It holds no key: the same (point, entity) can be
registered again.

HISTORY (GET /hourly/meters/{id}/history)
Every revision in order. A meter registered before revisions were kept has none for its
registration, and its history says it is incomplete rather than appear to start at its
first correction.

WRITTEN ONLY AS READ
Each of these reads the meter, checks the change against it, then writes. Two requests
can both read it before either writes, and each write was unconditional: a correction or
retirement landed on a meter withdrawn meanwhile (withdrawal is final), a second
withdrawal replaced the first one's reason, and a correction recorded a `before` value
the field no longer held. So each write is ONE UPDATE that matches only while the meter is
live and holds every value it was read with (`write_as_read`); one that matches nothing
is a 409 and records nothing. A refusal by the database itself (the window CHECK, a live
duplicate) is answered with its true reason (`database_refusal`), never a guessed one.
"""
import json
import logging
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import HourlyMeter, HourlyMeterRevision
from .hourly_meter_register import (
    RegisterRefused, _name, live_duplicate, own_meter, parse_day, record,
    refuse_if_withdrawn, registered_meanwhile, valid_entity, valid_label, valid_point,
    valid_window, view,
)

log = logging.getLogger("app.hourly_meters")

CORRECTABLE = ("metering_point", "entity_id", "label", "active_from", "active_to")
# Every column a change to a registration may set: a write lands only on the row exactly
# as it was read.
_MUTABLE = CORRECTABLE + ("retired_at", "withdrawal_reason")
MAX_REASON_CHARS = 2000


def valid_reason(reason: Optional[str]) -> str:
    why = (reason or "").strip()
    if not why:
        raise RegisterRefused(400, (
            "reason is required, in the JSON body: say why the registration is wrong. "
            "The register decides whether an hourly total is published, so each "
            "correction and withdrawal is kept in the meter's history (GET "
            "/hourly/meters/{id}/history) with who made it and why"))
    if len(why) > MAX_REASON_CHARS or any(ord(c) < 32 and c not in "\t\n\r" for c in why):
        raise RegisterRefused(400, f"reason must be at most {MAX_REASON_CHARS} characters "
                                   f"with no control characters")
    return why


def meter_view(m: HourlyMeter) -> dict:
    """The registration, with whether and why it was withdrawn."""
    return {**view(m), "withdrawn_at": m.withdrawn_at,
            "withdrawal_reason": m.withdrawal_reason}


# --- writing a registration only as it was read ---------------------------------------

def as_read(m: HourlyMeter) -> dict:
    return {k: getattr(m, k) for k in _MUTABLE}


def write_as_read(db: Session, m: HourlyMeter, read: dict, values: dict) -> None:
    """Set `values` on the meter in ONE conditional UPDATE, matching only while it is live
    and every column a change may set still holds what `read` says: a change made after
    this request read the meter is never overwritten. RegisterRefused(409), rolled back,
    if it was changed meanwhile; IntegrityError if the database refuses the values."""
    meter_id, organisation_id = m.id, m.organisation_id
    matched = db.query(HourlyMeter).filter(
        HourlyMeter.id == meter_id, HourlyMeter.organisation_id == organisation_id,
        HourlyMeter.withdrawn_at.is_(None),
        *(getattr(HourlyMeter, k).is_not_distinct_from(v) for k, v in read.items()),
    ).update({getattr(HourlyMeter, k): v for k, v in values.items()},
             synchronize_session=False)
    if matched != 1:
        db.rollback()
        raise changed_meanwhile(db, organisation_id, meter_id, read)


def changed_meanwhile(db: Session, organisation_id: int, meter_id: int,
                      read: dict) -> RegisterRefused:
    """The refusal of a change that found the meter changed since it was read."""
    now = db.query(HourlyMeter).filter(
        HourlyMeter.id == meter_id, HourlyMeter.organisation_id == organisation_id).first()
    if now is None:
        return RegisterRefused(404, "meter not found for this organisation")
    if now.withdrawn_at is not None:
        what = (f"it was withdrawn on {now.withdrawn_at}, after this request read it, and "
                f"withdrawal is final")
    else:
        moved = [k for k in _MUTABLE if getattr(now, k) != read[k]]
        what = (f"{', '.join(moved) or 'it'} changed after this request read it; read it "
                f"again (GET /hourly/meters/{meter_id}/history) and repeat the change if "
                f"it still applies")
    return RegisterRefused(409, (
        f"{_name(read['metering_point'], read['entity_id'])} (id {meter_id}) was changed "
        f"by another request meanwhile: {what}. Nothing was changed."))


def database_refusal(db: Session, exc: IntegrityError, organisation_id: int,
                     meter_id: int, point: str, entity_id: Optional[int]) -> Exception:
    """What to raise once the database refused a write to the meter (rolled back), with
    the true reason: an inverted window (ck_hourly_meter_window), or a live registration
    of (point, entity) that another request made (a unique index). Anything else is
    raised as it came: a reason is never guessed."""
    said = str(getattr(exc, "orig", exc))
    if "ck_hourly_meter_window" in said:
        return RegisterRefused(409, (
            f"the database refused the change: active_to would be before active_from. "
            f"Another request changed the meter's active days while this one ran; read it "
            f"again (GET /hourly/meters/{meter_id}/history) and repeat the change if it "
            f"still applies. Nothing was changed."))
    if "unique" in said.lower():
        return registered_meanwhile(db, organisation_id, point, entity_id,
                                    other_than=meter_id) or RegisterRefused(409, (
            f"the database refused the change: another request made a live registration "
            f"of {_name(point, entity_id)} while this one ran, and there may be only one. "
            f"That registration is no longer live; nothing was changed: repeat the change "
            f"if it still applies."))
    return exc


# --- the changes ---------------------------------------------------------------------

def correct(db: Session, organisation_id: int, meter_id: int, *, fields: dict,
            reason: Optional[str], actor: str, actor_user_id: Optional[int],
            now: str) -> dict:
    """Correct a registration. `fields` holds ONLY the keys the request carried: a None
    value clears the field, a key not in `fields` is untouched. RegisterRefused on any
    refusal, with nothing changed."""
    unknown = sorted(set(fields) - set(CORRECTABLE))
    if unknown:
        raise RegisterRefused(400, f"not correctable: {', '.join(unknown)}")
    why = valid_reason(reason)
    m = own_meter(db, organisation_id, meter_id)
    refuse_if_withdrawn(m)
    read = as_read(m)
    before = {k: read[k] for k in CORRECTABLE}
    after = dict(before)
    if "metering_point" in fields:
        if fields["metering_point"] is None:
            raise RegisterRefused(400, (
                "metering_point cannot be cleared: a registered meter is the point its "
                "load rows name. Send the corrected point, or withdraw the registration "
                f"(POST /hourly/meters/{m.id}/withdraw)"))
        after["metering_point"] = valid_point(fields["metering_point"])
    if "label" in fields:
        after["label"] = valid_label(fields["label"])
    for day in ("active_from", "active_to"):
        if day in fields:
            after[day] = parse_day(fields[day], day)
    if "entity_id" in fields:
        after["entity_id"] = fields["entity_id"]
    valid_window(after["active_from"], after["active_to"])
    changes = {k: {"before": before[k], "after": after[k]}
               for k in CORRECTABLE if before[k] != after[k]}
    if not changes:
        raise RegisterRefused(400, (
            "nothing would change: every field sent already holds that value"
            + ("" if fields else "; send at least one of " + ", ".join(CORRECTABLE))))
    if "entity_id" in changes:
        valid_entity(db, organisation_id, after["entity_id"])
    point, entity = after["metering_point"], after["entity_id"]
    if "metering_point" in changes or "entity_id" in changes:
        same = live_duplicate(db, organisation_id, point, entity, other_than=m.id)
        if same is not None:
            raise RegisterRefused(409, (
                f"{_name(point, entity)} is already registered (id {same.id}); correct or "
                f"withdraw that registration first, or withdraw this one if it is the "
                f"duplicate (POST /hourly/meters/{m.id}/withdraw)"))
    if "active_to" in changes:
        # A last active day recorded now is a retirement recorded now; none is none.
        retired = None if after["active_to"] is None else now
        if retired != read["retired_at"]:
            changes["retired_at"] = {"before": read["retired_at"], "after": retired}
    try:
        write_as_read(db, m, read, {k: c["after"] for k, c in changes.items()})
        rev = record(db, m, "corrected", changes, reason=why, actor=actor,
                     actor_user_id=actor_user_id, now=now)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise database_refusal(db, exc, organisation_id, meter_id, point, entity)
    db.refresh(m)
    log.info("hourly meter corrected", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor,
        "revision_id": rev.id, "changed": sorted(changes)}})
    return {**meter_view(m), "changes": changes, "revision_id": rev.id}


def retire(db: Session, organisation_id: int, meter_id: int, *,
           active_to: Optional[str], actor: str, actor_user_id: Optional[int],
           now: str) -> dict:
    """Set a meter's last active day. The row stays: earlier periods still expect it.

    Calling it again moves the day and returns the day it replaced. Each call writes a
    `retired` revision with who moved it, and is logged."""
    stop = parse_day(active_to, "active_to")
    if stop is None:
        raise RegisterRefused(400, "active_to is required: the last day the meter was "
                                   "active, YYYY-MM-DD")
    m = own_meter(db, organisation_id, meter_id)
    refuse_if_withdrawn(m)
    read = as_read(m)
    if read["active_from"] and stop < read["active_from"]:
        raise RegisterRefused(400, f"active_to {stop} is before the meter's active_from "
                                   f"{read['active_from']}")
    previous, previous_at = read["active_to"], read["retired_at"]
    try:
        write_as_read(db, m, read, {"active_to": stop, "retired_at": now})
        rev = record(db, m, "retired", {
            k: {"before": b, "after": a} for k, b, a in (
                ("active_to", previous, stop), ("retired_at", previous_at, now)) if b != a},
            reason=None, actor=actor, actor_user_id=actor_user_id, now=now)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise database_refusal(db, exc, organisation_id, meter_id, read["metering_point"],
                               read["entity_id"])
    db.refresh(m)
    log.info("hourly meter retired", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor,
        "active_to": stop, "previous_active_to": previous}})
    return {**view(m), "previous_active_to": previous, "revision_id": rev.id}


def withdraw(db: Session, organisation_id: int, meter_id: int, *,
             reason: Optional[str], actor: str, actor_user_id: Optional[int],
             now: str) -> dict:
    """Withdraw a registration made in error. Final; the row and its history stay."""
    why = valid_reason(reason)
    m = own_meter(db, organisation_id, meter_id)
    refuse_if_withdrawn(m)
    read = as_read(m)
    changes = {"withdrawn_at": {"before": None, "after": now},
               "withdrawal_reason": {"before": read["withdrawal_reason"], "after": why}}
    write_as_read(db, m, read, {"withdrawn_at": now, "withdrawal_reason": why})
    rev = record(db, m, "withdrawn", changes, reason=why, actor=actor,
                 actor_user_id=actor_user_id, now=now)
    db.commit()
    db.refresh(m)
    log.info("hourly meter withdrawn", extra={"fields": {
        "organisation_id": organisation_id, "hourly_meter_id": m.id, "actor": actor,
        "revision_id": rev.id}})
    return {**meter_view(m), "changes": changes, "revision_id": rev.id,
            "note": ("Withdrawn: this meter is in no period's register, so no period "
                     "expects it and load under its point is judged as if it had never "
                     "been registered. The row and its history stay. The same metering "
                     "point and entity may be registered again (POST /hourly/meters).")}


def _revision(r: HourlyMeterRevision) -> dict:
    return {"id": r.id, "action": r.action, "changes": json.loads(r.changes),
            "reason": r.reason, "actor": r.actor, "actor_user_id": r.actor_user_id,
            "at": r.at}


def history(db: Session, organisation_id: int, meter_id: int) -> dict:
    """Every recorded change to one registration, oldest first."""
    m = own_meter(db, organisation_id, meter_id)
    revs = db.query(HourlyMeterRevision).filter(
        HourlyMeterRevision.organisation_id == organisation_id,
        HourlyMeterRevision.hourly_meter_id == m.id).order_by(HourlyMeterRevision.id).all()
    complete = bool(revs) and revs[0].action == "registered"
    return {
        "meter": meter_view(m),
        "history_complete": complete,
        "history_incomplete_reason": None if complete else (
            f"Incomplete: this meter was registered (created_at "
            f"{m.created_at or 'not recorded'}) before the register kept a history of "
            f"its changes. Who registered it, the values it was registered with, and any "
            f"retirement before "
            + (f"the first revision below ({revs[0].at})" if revs
               else "now (none is recorded since)")
            + " were not recorded, and none is inferred. The `before` values in the "
              "earliest revision are the oldest values known, not necessarily those it "
              "was registered with."),
        "revision_count": len(revs),
        "revisions": [_revision(r) for r in revs],
    }

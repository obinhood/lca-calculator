"""The meter register, as a Green Button import sees it.

WHY
A Green Button import stores load under a metering point that, unless the caller names
one, is the UsagePoint's host-qualified href (green_button.derived_name): a long string
the user never typed. The hourly report matches load to the register EXACTLY by
(metering point, entity). So an organisation with a register learned only later, from a
report reading `register_incomplete`, that a usage point it had just imported was not
registered; and registering it meant copying that string into POST /hourly/meters by
hand. One wrong character, and the registered meter is silent in every period (every
total withheld) while the real one still reads unregistered.

WHAT THE IMPORT REPORTS (`meter_register` in its response)
Whether the organisation has a register, and for every metering point the import STORED,
its standing relative to the hours stored there:
  * registered: registered with no entity (Green Button load carries none) and active on
    every day of those hours;
  * registered_for_other_dates: registered, but not active on some of those days. A
    period holding only such hours reads it so, and its meter set as register_incomplete;
  * not_registered.
With a register, each point not registered on every day is named in a warning exactly as
stored: one not registered with the two ways to register it, one registered for other
dates with the call for the end its hours fall past (its first active day corrected, its
last moved or cleared).

`register_meters=true`
Registers every stored point that is not yet registered: no entity, `active_from` as
given or none, no label. It runs in the import's transaction (`hourly_meter_register.add`
commits nothing) and the endpoint commits only when an hour was stored, so a refused file
registers nothing, and a source the import refused is never stored, so never registered.
A point already registered is reported, never refused. With no `active_from` the register
reads the start as unknown, the cautious way: the meter is expected in EVERY earlier
period too, so an earlier period with no load for it has its total withheld, and the
response says so. An `active_from` after a day the file stores for a point it would
register would make the meter inactive for load it holds, so it is refused, and nothing
is stored or registered.

A point another request registers while the import runs is reported the same way,
whether the check in `add` saw it (409) or only the database did: its unique indexes
refuse a second live registration, with or without an entity. Each point is registered
under its own savepoint, so that refusal undoes that point alone: the loads and the
other points stand, the point reads as the register now holds it, and
`registration_refused` says why this import did not register it.

The register is read through `registered_rows`, so a WITHDRAWN meter is absent: its point
reads not_registered, and with register_meters=true it is registered again as a new row.
Each registration writes the meter's `registered` revision (who imported it, from
`attribution.actor_fields`, and a reason saying a Green Button import registered it), so
its history is complete from the start.
"""
import logging
from datetime import timedelta
from typing import Optional

from sqlalchemy.exc import IntegrityError

from ..database import savepoint
from .hourly_inputs import meter_of
from .hourly_meter_register import (
    NOT_REGISTERED, OTHER_DATES, RegisterRefused, _active_in, _parse_stored, add,
    registered_meanwhile, registered_rows, view,
)
from .hourly_time import _parse_hour

log = logging.getLogger("app.hourly_meters")

REGISTERED = "registered"
_HOUR = timedelta(hours=1)
_NAMED = 3


def after_import(db, organisation_id: int, stored: list,
                 registration: Optional[dict] = None) -> dict:
    """The `meter_register` block for the rows an import stored ({"metering_point",
    "hour_start"}, no entity). With `registration` ({"active_from": YYYY-MM-DD or None,
    "actor", "actor_user_id", "source_file", "now"}), every stored point not yet
    registered (a withdrawn meter is not) is registered first, with its `registered`
    revision, without committing. RegisterRefused if one cannot be: the caller then
    stores nothing."""
    hours = {}
    for r in stored:
        hours.setdefault(r["metering_point"], []).append(r["hour_start"])
    hours = {p: sorted(h) for p, h in hours.items()}
    rows = registered_rows(db, organisation_id)
    had_register = bool(rows)
    new, refused = [], {}
    if registration is not None:
        known = _by_key(rows)
        todo = [p for p in sorted(hours) if (meter_of(p), None) not in known]
        _refuse_a_start_after_the_load(todo, hours, registration["active_from"])
        for p in todo:
            try:
                # One savepoint per point: a registration the database refuses is undone
                # alone, and the import's loads and its other points stand.
                with savepoint(db):
                    m = add(db, organisation_id, metering_point=p, entity_id=None,
                            label=None, active_from=registration["active_from"],
                            active_to=None,
                            reason=_revision_reason(registration["source_file"]),
                            actor=registration["actor"],
                            actor_user_id=registration["actor_user_id"],
                            now=registration["now"])
            except RegisterRefused as exc:
                if exc.status != 409:
                    raise
                refused[p] = exc.detail     # a live row registered since it was read
                continue
            except IntegrityError:
                # Registered by a concurrent request after the check in `add` read the
                # register: the database refused a second live registration.
                meanwhile = registered_meanwhile(db, organisation_id, p, None)
                if meanwhile is None:
                    raise                   # refused for something else: not this case
                refused[p] = meanwhile.detail
                continue
            new.append(p)
            log.info("hourly meter registered", extra={"fields": {
                "organisation_id": organisation_id, "hourly_meter_id": m.id,
                "actor": registration["actor"], "via": "green_button_import"}})
        if new or refused:
            # Read again, so a point registered meanwhile reads as it now stands.
            rows = registered_rows(db, organisation_id)
    known = _by_key(rows)
    # Only an import that registered a meter itself created the register.
    created = bool(new) and not had_register
    points = [_point(p, hours[p], known.get((meter_of(p), None)), p in new, refused.get(p))
              for p in sorted(hours)]
    outside = [e for e in points if e["register"] != REGISTERED]
    warning = " ".join(filter(None, (
        _created_text() if created else None,
        _not_registered_text([e for e in outside if e["register"] == NOT_REGISTERED]),
        _other_dates_text([e for e in outside if e["register"] == OTHER_DATES]),
        _no_start_text([e for e in points if e["registered_by_this_import"]])
        if registration is not None and registration["active_from"] is None else None,
    ))) if rows else None
    return {
        "organisation_has_register": bool(rows),
        "register_created_by_this_import": created,
        "registered_meters": len(rows),
        "points": points,
        "points_not_registered_for_every_hour_stored": len(outside),
        "register_meters": registration is not None,
        "active_from": registration["active_from"] if registration is not None else None,
        "registered_by_this_import": new,
        "warning": warning or None,
        "note": _NOTE if rows else _NO_REGISTER,
    }


def _by_key(rows: list) -> dict:
    return {(meter_of(m.metering_point), m.entity_id): m for m in rows}


def _revision_reason(source_file: Optional[str]) -> str:
    """The `registered` revision's reason: where the registration came from."""
    named = f"file {source_file!r}" if source_file else "a file with no name"
    return (f"registered by a Green Button import (POST /hourly/loads/green_button "
            f"register_meters=true) of {named}, under the metering point the import "
            f"stored the usage point's hours as")


def _refuse_a_start_after_the_load(todo: list, hours: dict, start: Optional[str]) -> None:
    late = [(p, hours[p][0][:10]) for p in todo if start and hours[p][0][:10] < start]
    if late:
        named = "; ".join(f"'{p}' from {day}" for p, day in late[:_NAMED])
        more = f"; and {len(late) - _NAMED} more" if len(late) > _NAMED else ""
        raise RegisterRefused(400, (
            f"active_from {start} is after the first day this file stores for "
            f"{len(late)} metering point(s) it would register: {named}{more}. Registered "
            f"so, a meter would not be active for load it holds, and a period holding "
            f"only that load would read it as {OTHER_DATES}. Give the first day the meter "
            f"was in service, on or before its first day here, or leave active_from out."))


def _point(p: str, hours: list, m, registered_now: bool, refused: Optional[str]) -> dict:
    entry = {"metering_point": p, "entity_id": None, "hours_stored": len(hours),
             "first_hour": hours[0], "last_hour": hours[-1]}
    if m is None:
        entry["register"] = NOT_REGISTERED
    else:
        # An hour that cannot be read is counted outside: never registered on a guess.
        off = sum(1 for h in hours
                  if (t := _parse_hour(h)) is None or not _active_in(m, t, t + _HOUR))
        entry.update(register=OTHER_DATES if off else REGISTERED,
                     hours_outside_active_dates=off, registered_as=view(m))
    entry["registered_by_this_import"] = registered_now
    if refused:
        entry["registration_refused"] = refused
    return entry


def _listed(entries: list, describe) -> str:
    named = "; ".join(describe(e) for e in entries[:_NAMED])
    return named + (f"; and {len(entries) - _NAMED} more (see meter_register.points)"
                    if len(entries) > _NAMED else "")


def _created_text() -> str:
    return ("This import created the organisation's meter register. From now on every "
            "registered meter is expected in every hour of each period it was active in, "
            "and a meter with load that is not registered makes its period's meter set "
            "register_incomplete: register the organisation's other metering points too "
            "(POST /hourly/meters).")


def _not_registered_text(entries: list) -> Optional[str]:
    if not entries:
        return None
    named = _listed(entries, lambda e: f"'{e['metering_point']}'" + (
        f" (registration refused: {e['registration_refused']})"
        if "registration_refused" in e else ""))
    return (f"{len(entries)} metering point(s) this import stored are not in the meter "
            f"register: {named}. The hourly report matches load to registered meters "
            f"exactly by metering point, so every period holding this load reads meter_set "
            f"register_incomplete. Register each under the exact string above, either by "
            f"importing this file again with register_meters=true (and active_from, the "
            f"first day the meter was in service), which registers every point the import "
            f"stores that is not yet registered, or with POST "
            f"/hourly/meters?metering_point=<that string, URL-encoded> and no entity_id.")


def _other_dates_text(entries: list) -> Optional[str]:
    if not entries:
        return None
    named = _listed(entries, lambda e: (
        f"'{e['metering_point']}' (register id {e['registered_as']['id']}, active "
        f"{e['registered_as']['active_from'] or 'from no recorded start'} to "
        f"{e['registered_as']['active_to'] or 'no end'}; "
        f"{e['hours_outside_active_dates']} of {e['hours_stored']} hours stored outside "
        f"those dates)" + _remedy(e)))
    others = "" if len(entries) <= _NAMED else (
        " For each of the others: for hours before its first active day, correct that day "
        "(POST /hourly/meters/{id}/correct, active_from); for hours after its last active "
        "day, move that day (POST /hourly/meters/{id}/retire) or, if it is still in "
        "service, clear it (POST /hourly/meters/{id}/correct, active_to: null).")
    return (f"{len(entries)} metering point(s) this import stored are registered but not "
            f"active on every day stored for them: {named}. A period holding only hours "
            f"outside a meter's active dates reads it as {OTHER_DATES}.{others}")


def _remedy(e: dict) -> str:
    """The call for one point's hours outside its registration's active days. Which end
    they fall past decides it: retiring moves the last day, never the first."""
    m = e["registered_as"]
    first, last = _parse_hour(e["first_hour"]), _parse_hour(e["last_hour"])
    start, stop = _parse_stored(m["active_from"]), _parse_stored(m["active_to"])
    calls = []
    if first is not None and start is not None and first < start:
        calls.append(f"for hours before {m['active_from']}, if it was in service then, "
                     f"correct its first active day (POST /hourly/meters/{m['id']}/"
                     f"correct, active_from)")
    if last is not None and stop is not None and last >= stop + timedelta(days=1):
        calls.append(f"for hours after {m['active_to']}, move its last active day (POST "
                     f"/hourly/meters/{m['id']}/retire) or, if it is still in service, "
                     f"clear it (POST /hourly/meters/{m['id']}/correct, active_to: null)")
    return (": " + ", and ".join(calls)) if calls else ""


def _no_start_text(entries: list) -> Optional[str]:
    if not entries:
        return None
    named = _listed(entries, lambda e: f"'{e['metering_point']}' (first hour stored "
                                       f"{e['first_hour']})")
    return (f"Registered by this import with no active_from: {named}. With no start "
            f"recorded, the register expects a meter in every period up to its last "
            f"active day, so each is expected in EVERY period before its first hour stored "
            f"here too, and any earlier period in which it has no load will have its "
            f"hourly total withheld, naming it as a registered meter that sent nothing. "
            f"Giving active_from (the first day the meter was in service) avoids that.")


_NOTE = (
    "Standing in the meter register of each metering point this import stored, relative "
    "to the hours stored for it. The hourly report matches load to registered meters "
    "exactly by (metering point, entity), and Green Button load carries no entity: a "
    "point registered with an entity_id is not this meter. A registered meter is "
    "expected in every hour of each period it was active in.")
_NO_REGISTER = (
    "This organisation has no meter register, so nothing here changes how the hourly "
    "report reads: which meters exist is not verified (meter_set: not_verified), and a "
    "meter with no load rows in a period cannot be seen. Registering every metering "
    "point enables the check: import with register_meters=true to register the points "
    "stored here exactly as stored, and POST /hourly/meters for the others. Once there "
    "is a register, a meter with load that is not in it makes its period's meter set "
    "register_incomplete.")

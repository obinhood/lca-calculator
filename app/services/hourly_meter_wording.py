"""The wording of the meter register's findings in the hourly report: the verdict on a
period's meter set and its notes, the reason and warning that name a registered meter
with no load, and a meter with load that is not registered. Text only;
hourly_meter_register decides what is found.

Each meter outside the register for a period is offered the remedy that applies to it. A
meter that is not registered is told to register; one registered for other dates (an
entry carrying `registered_as`) is registered already, so registering it again is refused
(409): it is told which end of its active days to move (`dates_remedy`).
"""
from typing import Optional

_NAMED = 3

# The verdict on a period's meter set, spliced beside every statement of completeness.
NOT_VERIFIED = "not_verified"                       # the organisation has no register
REGISTER_INCOMPLETE = "register_incomplete"
VERIFIED = "verified_against_register"
# A register, but no meter of it active in the period and no load: nothing was checked.
# Not NOT_VERIFIED, which says there is no register: an empty set is not an absent one.
NO_METER_IN_PERIOD = "no_registered_meter_in_period"

# The way out for load under a metering point the register refuses: registering it, or
# correcting a registration onto it, is refused, so neither is offered for it.
DELETE_LOAD = "DELETE /hourly/loads?metering_point=<the point as stored, URL-encoded>"
_RELOAD = (f"delete its rows ({DELETE_LOAD}) and upload them again under a metering point "
           f"the register accepts")

# The calls for a meter registered for other dates that is not named one by one.
DATES_REMEDY_EACH = (
    "for hours before its first active day, correct that day (POST "
    "/hourly/meters/{id}/correct, active_from); for hours after its last active day, move "
    "that day (POST /hourly/meters/{id}/retire) or, if it is still in service, clear it "
    "(POST /hourly/meters/{id}/correct, active_to: null)")


def dates_remedy(m: dict, early: bool, late: bool) -> str:
    """The calls that put load outside registration `m`'s active days (`m` a view: id,
    active_from, active_to) inside them: `early` for load before its first active day,
    `late` for load after its last. Which end decides the call: retiring moves the last
    day, never the first. Empty if neither."""
    calls = []
    if early:
        calls.append(f"for hours before {m['active_from']}, if it was in service then, "
                     f"correct its first active day (POST /hourly/meters/{m['id']}/"
                     f"correct, active_from)")
    if late:
        calls.append(f"for hours after {m['active_to']}, move its last active day (POST "
                     f"/hourly/meters/{m['id']}/retire) or, if it is still in service, "
                     f"clear it (POST /hourly/meters/{m['id']}/correct, active_to: null)")
    return ", and ".join(calls)


SET_NOTE = {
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
    NO_METER_IN_PERIOD: (
        "not verified: the meter register has no meter active in this period and no "
        "meter sent load in it, so nothing was checked. The register says the "
        "organisation had no meter then; a meter left out of it, or registered with "
        "active days that exclude this period, is not seen; see "
        "hour_coverage.meter_register"),
}

READ_NOTE = (
    "The register is read as it stands now, not as it stood when the period ended or "
    "when this report was last read: the hourly report is computed live, not frozen into "
    "a run, so registering, retiring, correcting or withdrawing a meter changes this "
    "report for every period that meter's days touch, past periods included. "
    "register_last_changed_at is the latest such change (null: nothing was ever "
    "registered); each meter's changes, with who made them, are at GET "
    "/hourly/meters/{id}/history.")


def _free(e: dict) -> bool:
    return "metering_point_refused" not in e


def block_note(status: str, unregistered: list = (), unplaced: list = (),
               calls: Optional[dict] = None) -> str:
    """meter_register.note: `unregistered` meters with load and `unplaced` with unreadable
    rows outside the register for the period (the block's entries); `calls`, the
    `dates_remedy` of each with load that is registered for other dates."""
    n, u = len(unregistered), len(unplaced)
    refused = sum(1 for e in list(unregistered) + list(unplaced) if not _free(e))
    if status == NOT_VERIFIED:
        return (
            "This organisation has no meter register. Completeness is checked only "
            "against the meters that reported: a meter with no load row in this period "
            "cannot be detected, so every figure here, the total included, would leave "
            "its consumption out without any sign. Registering every metering point (POST "
            "/hourly/meters) enables the check: each registered meter active during the "
            "period is then expected in every hour of it.")
    if status == VERIFIED:
        return (
            "Every meter with load in the period is in the meter register, and every "
            "registered meter active during any part of it is expected in every hour of "
            "it (see meters). The register is the organisation's own statement of which "
            "meters it has; a meter left out of it is not seen.")
    if status == NO_METER_IN_PERIOD:
        return (
            "No registered meter was active during any part of this period, and no meter "
            "has load in it: the register states that the organisation had no meter then, "
            "so none is expected and nothing is counted. That is the register's own "
            "statement, not a check of it: a meter left out of the register, or registered "
            "with active days that exclude this period, is not seen. If the organisation "
            "had a meter in this period, register it (POST /hourly/meters) or correct the "
            "active days of the registration meant to cover it (POST "
            "/hourly/meters/{id}/correct).")
    found = " ".join(filter(None, (
        f"{n} meter(s) with load in this period are not in the meter register for it "
        f"(see with_load_not_in_register). Their load is real and is counted." if n
        else None,
        f"{u} meter(s) not in the register for this period have stored load rows whose "
        f"hour cannot be read (see unreadable_load_not_in_register): their load may be "
        f"this period's." if u else None)))
    new = [e for e in list(unregistered) + list(unplaced)
           if _free(e) and "registered_as" not in e]
    dated = [e for e in unregistered if _free(e) and "registered_as" in e]
    unread = [e for e in unplaced if _free(e) and "registered_as" in e]
    remedies = [r for r in (
        ("register each" + (" that is not_registered" if dated or unread else "")
         + " (POST /hourly/meters); or, where a registration was meant to match it, "
         "correct that registration's metering point or entity as the load stores them "
         "(POST /hourly/meters/{id}/correct)") if new else None,
        (f"for each registered for other dates, registering again is refused: "
         f"{_dated_calls(dated, calls or {})}") if dated else None,
        (f"for each registered for other dates whose only rows here cannot be read, "
         f"registering again is refused: correct or delete those rows (DELETE "
         f"/hourly/loads/{{id}}; see malformed_load)") if unread else None) if r]
    return found + (
        " But a register that lacks a meter that reported may lack one that did not, so "
        "which meters exist is not verified") + (
        ": " + "; ".join(remedies) + "." if remedies else ".") + (
        f" The register refuses the metering point of {refused} of them (see "
        f"metering_point_refused), so their load can never be checked against it: for "
        f"each, {_RELOAD}." if refused else "")


def _name(point: str, entity: Optional[int]) -> str:
    return f"meter {point!r}" + ("" if entity is None else f" (entity {entity})")


def _silent_text(silent: list, expected: int, unread: int = 0) -> str:
    named = "; ".join(
        f"{_name(m.metering_point, m.entity_id)} (register id {m.id}"
        + (f", {m.label!r}" if m.label else "")
        + f", active {m.active_from or 'from no recorded start'} to "
          f"{m.active_to or 'no end'})" for m in silent[:_NAMED])
    more = (f"; and {len(silent) - _NAMED} more" if len(silent) > _NAMED else "")
    doubt = (f" {unread} of them hold stored load rows whose hour cannot be read (see "
             f"malformed_load), which may be this period's: for those, no load data "
             f"means none whose hour is known." if unread else "")
    return (f"{len(silent)} of the {expected} registered meter(s) active during the "
            f"period have no load data in it at all: {named}{more}; see "
            f"hour_coverage.meter_register.{doubt} A registered meter is expected in every hour "
            f"of a period it was active in. If it was not active in this one, record its "
            f"last active day (POST /hourly/meters/{{id}}/retire) or correct the day it "
            f"started (POST /hourly/meters/{{id}}/correct); if its load is stored under "
            f"another metering point or entity (\"7\" is not \"007\"), correct the "
            f"registration to match (POST /hourly/meters/{{id}}/correct); if it was never "
            f"this organisation's meter, withdraw it (POST /hourly/meters/{{id}}/"
            f"withdraw); if it was active and drew nothing, upload 0 kWh rows for its "
            f"hours.")


def _refused_text(entries: list) -> str:
    """For the entries under a point the register refuses: what to do instead."""
    refused = [e for e in entries if "metering_point_refused" in e]
    if not refused:
        return ""
    named = "; ".join(_name(e["metering_point"], e["entity_id"]) for e in refused[:_NAMED])
    more = f"; and {len(refused) - _NAMED} more" if len(refused) > _NAMED else ""
    return (f" The register refuses the metering point of {len(refused)} of them "
            f"({named}{more}: {refused[0]['metering_point_refused']}), so registering it "
            f"is refused too: for each, {_RELOAD}.")


def _dated_calls(dated: list, calls: dict) -> str:
    """Each meter registered for other dates, with its registration and the call that
    makes it active for its load (`calls`, by meter; `dates_remedy`)."""
    def one(e):
        m = e["registered_as"]
        call = calls.get((e["metering_point"], e["entity_id"])) or (
            f"correct its active days (POST /hourly/meters/{m['id']}/correct)")
        return (f"{_name(e['metering_point'], e['entity_id'])} (register id {m['id']}, "
                f"active {m['active_from'] or 'from no recorded start'} to "
                f"{m['active_to'] or 'no end'}): {call}")
    more = (f"; and {len(dated) - _NAMED} more (see with_load_not_in_register), each: "
            f"{DATES_REMEDY_EACH}" if len(dated) > _NAMED else "")
    return "; ".join(one(e) for e in dated[:_NAMED]) + more


def _outside_text(unregistered: list, calls: Optional[dict] = None) -> Optional[str]:
    if not unregistered:
        return None
    named = "; ".join(f"{_name(u['metering_point'], u['entity_id'])} ({u['register']})"
                      for u in unregistered[:_NAMED])
    more = (f"; and {len(unregistered) - _NAMED} more"
            if len(unregistered) > _NAMED else "")
    new = [u for u in unregistered if _free(u) and "registered_as" not in u]
    dated = [u for u in unregistered if _free(u) and "registered_as" in u]
    return (f"{len(unregistered)} meter(s) with load in this period are not in the meter "
            f"register for it: {named}{more}; see hour_coverage.meter_register. Their "
            f"load is counted, but which meters exist is not verified."
            + ((" Register each" + (" that is not_registered" if dated else "")
                + " (POST /hourly/meters), or correct the registration meant to match it "
                "(POST /hourly/meters/{id}/correct).") if new else "")
            + (f" {len(dated)} of them {'is' if len(dated) == 1 else 'are'} registered "
               f"already, with active days that "
               f"exclude this period, so registering again is refused: "
               f"{_dated_calls(dated, calls or {})}." if dated else "")
            + _refused_text(unregistered))


def _unplaced_text(unplaced: list) -> Optional[str]:
    if not unplaced:
        return None
    named = "; ".join(f"{_name(u['metering_point'], u['entity_id'])} ({u['register']})"
                      for u in unplaced[:_NAMED])
    more = f"; and {len(unplaced) - _NAMED} more" if len(unplaced) > _NAMED else ""
    # A meter registered for other dates is registered already: registering is refused.
    new = [u for u in unplaced if _free(u) and "registered_as" not in u]
    dated = any(_free(u) and "registered_as" in u for u in unplaced)
    return (f"{len(unplaced)} meter(s) not in the meter register for this period hold "
            f"stored load rows whose hour cannot be read: {named}{more}; see "
            f"hour_coverage.meter_register and malformed_load. Their load may be this "
            f"period's, so which meters exist is not verified. Correct or delete those "
            f"rows" + ("." if not new else
                       ", and register any such meter that is not_registered (POST "
                       "/hourly/meters)." if dated else
                       ", and register any such meter (POST /hourly/meters).")
            + _refused_text(unplaced))

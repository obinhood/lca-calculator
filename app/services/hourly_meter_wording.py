"""The wording of the meter register's findings in the hourly report: the reason and
warning that name a registered meter with no load, and a meter with load that is not
registered. Text only; hourly_meter_register decides what is found.
"""
from typing import Optional

_NAMED = 3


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


def _outside_text(unregistered: list) -> Optional[str]:
    if not unregistered:
        return None
    named = "; ".join(f"{_name(u['metering_point'], u['entity_id'])} ({u['register']})"
                      for u in unregistered[:_NAMED])
    more = (f"; and {len(unregistered) - _NAMED} more"
            if len(unregistered) > _NAMED else "")
    return (f"{len(unregistered)} meter(s) with load in this period are not in the meter "
            f"register for it: {named}{more}; see hour_coverage.meter_register. Their "
            f"load is counted, but which meters exist is not verified. Register each "
            f"(POST /hourly/meters), or correct the registration meant to match it (POST "
            f"/hourly/meters/{{id}}/correct).")


def _unplaced_text(unplaced: list) -> Optional[str]:
    if not unplaced:
        return None
    named = "; ".join(f"{_name(u['metering_point'], u['entity_id'])} ({u['register']})"
                      for u in unplaced[:_NAMED])
    more = f"; and {len(unplaced) - _NAMED} more" if len(unplaced) > _NAMED else ""
    return (f"{len(unplaced)} meter(s) not in the meter register for this period hold "
            f"stored load rows whose hour cannot be read: {named}{more}; see "
            f"hour_coverage.meter_register and malformed_load. Their load may be this "
            f"period's, so which meters exist is not verified. Correct or delete those "
            f"rows, and register any such meter (POST /hourly/meters).")

"""Whether a PACT footprint is still valid for the activity its factor would price.

THE RULE (Tech Specs v3.0.3). Section 4.6.1, validityPeriodEnd: "After this date the
ProductFootprint is not valid for use anymore". Section 7.3: the validity period runs from
validityPeriodStart (including) to validityPeriodEnd (excluding), and "If no validity
period is specified, the ProductFootprint is valid for 3 years starting with
referencePeriodEnd." `pact_validity.validity_period` reads both, the one rule the PACT
host's date filters read too. A footprint may price an activity every day of which lies
before that end: the day an activity ends on (its date, or the end of its declared
coverage window, as `calc.activities_in_scope` reads it) is a UTC day, since an activity's
dates carry no zone, and it must end no later than the validity end does. Nothing was
read: a footprint valid until 2026 priced a purchase made in 2027, as the best-pedigree
primary data in the inventory.

UNKNOWN IS NOT A YES. A validity end the stored period does not determine (a bound with no
zone, a date alone, not a date) shows the footprint valid for no date, and an activity with
no readable date shows nothing about when it was bought: neither is bound. A footprint whose
validity end cannot be read is not materialised at all.

WHERE IT IS ASKED. Every binding a person makes refuses it: POST /pact/factors/{id}/bind
(`pact_factor.bind_activities`), POST /mappings/{id}/approve and /override (app/main.py).
And before every run (`pact_withdrawal.compute_current`), a line already resting on a
footprint that is not valid for its date is released for review and journalled, as the
lines of a withdrawn footprint are, under the same bases: the review queue and the mapping
passes treat the two alike. A footprint's validity is stored once, but an activity's dates
are not (POST /activities/coverage_window rewrites a bound row's window), and a binding
can commit after the release looked (the upload's mapping pass). So the run looks again as
it commits (`lines_outside_validity`, from `pact_withdrawal._last_look`) and computes again
if a line it priced is outside, as the run read the activity or as it stands then.
"""
import json
from typing import Optional

from sqlalchemy import case, func, literal, select
from sqlalchemy.orm import Session

from ..models import (ActivityRecord, EmissionFactor, EmissionLineItem, ProductFootprint,
                      factor_visible_to)
from .activity_void import live
from .pact_validity import Instant, _days_from_civil, validity_period

EXPLICIT_BASIS = "validityPeriodEnd (section 4.6.1)"
DEFAULT_BASIS = "referencePeriodEnd + 3 years (section 7.3)"


def footprint_of(db: Session, factor) -> Optional[ProductFootprint]:
    """The received footprint a PACT factor was materialised from, held by its own tenant
    (an Active one first), or None: for any factor that is not a PACT factor, and for one
    whose footprint is not held, which `withdrawn_footprint` refuses."""
    from .pact_factor import PACT_FACTOR_SOURCE
    if factor is None or factor.source != PACT_FACTOR_SOURCE:
        return None
    pf = ProductFootprint
    return db.query(pf).filter(
        pf.organisation_id == factor.organisation_id, pf.direction == "received",
        func.lower(pf.pf_id) == func.lower(literal(factor.version))).order_by(
        case((pf.status == "Active", 0), else_=1), pf.id).first()


def _civil_from_days(days: int) -> tuple:
    """(year, month, day) of a day number from 1970-01-01, for any year: the inverse of
    `pact_validity._days_from_civil` (H. Hinnant's civil_from_days)."""
    days += 719468
    era = days // 146097
    doe = days - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    month = mp + 3 if mp < 10 else mp - 9
    return yoe + era * 400 + (month <= 2), month, doy - (153 * mp + 2) // 5 + 1


def instant_text(instant: Instant) -> str:
    """An instant as an RFC 3339 UTC date-time: 2026-01-01T00:00:00Z."""
    days, rest = divmod(instant.seconds, 86400)
    year, month, day = _civil_from_days(days)
    fraction = f".{instant.fraction}" if instant.fraction else ""
    return (f"{year:04d}-{month:02d}-{day:02d}T{rest // 3600:02d}:{rest % 3600 // 60:02d}:"
            f"{rest % 60:02d}{fraction}Z")


def validity(row: ProductFootprint) -> dict:
    """The footprint's effective validity end: ``{valid_until, basis}``, valid_until None
    when the stored period does not determine it."""
    end = validity_period(row)[1]
    return {"valid_until": None if end is None else instant_text(end),
            "basis": EXPLICIT_BASIS if row.validity_period_end is not None else DEFAULT_BASIS}


def undetermined(row: ProductFootprint) -> Optional[str]:
    """Why a footprint's validity end cannot be read, or None when it can."""
    if validity_period(row)[1] is not None:
        return None
    field, value = (("validityPeriodEnd", row.validity_period_end)
                    if row.validity_period_end is not None
                    else ("referencePeriodEnd", row.reference_period_end))
    return (f"the footprint's validity end cannot be determined from its {field} {value!r}: "
            f"a date-time with its zone is needed (sections 4.6.1, 7.3), and nothing else "
            f"shows the footprint valid for any date, so it could price nothing")


def last_day(activity) -> Optional[str]:
    """The UTC day an activity ends on: its declared coverage window's end, else its date.
    None when it has no readable date."""
    from .calc import _parse_iso_date, window_declared
    day = (_parse_iso_date(activity.coverage_end) if window_declared(activity)
           else _parse_iso_date(activity.date))
    return None if day is None else day.isoformat()


def outside_validity(row: Optional[ProductFootprint], activity) -> Optional[dict]:
    """Why the footprint may not price this activity, or None if it may (or there is no
    footprint: `withdrawn_footprint` answers for that). ``{reason, pf_id, valid_until,
    validity_basis, activity_id, activity_last_day}``."""
    if row is None:
        return None
    v = validity(row)
    day = last_day(activity)
    out = {"pf_id": row.pf_id, "valid_until": v["valid_until"], "validity_basis": v["basis"],
           "activity_id": activity.id, "activity_last_day": day}
    if v["valid_until"] is None:
        out["reason"] = f"PACT footprint {row.pf_id}: {undetermined(row)}"
        return out
    if day is None:
        out["reason"] = (
            f"activity {activity.id} has no readable date, so nothing shows that PACT "
            f"footprint {row.pf_id}, valid until {v['valid_until']} ({v['basis']}), is "
            f"valid for it")
        return out
    year, month, dd = (int(p) for p in day.split("-"))
    if Instant((_days_from_civil(year, month, dd) + 1) * 86400, "") <= validity_period(row)[1]:
        return None
    out["reason"] = (
        f"PACT footprint {row.pf_id} is valid until {v['valid_until']} ({v['basis']}), and "
        f"activity {activity.id} runs to {day}, after it: after that date the footprint is "
        f"not valid for use, so it cannot price the activity. A footprint the supplier "
        f"published since can be materialised and bound instead")
    return out


def outside_validity_of(db: Session, factor, activity) -> Optional[dict]:
    """`outside_validity` for the footprint of the PACT factor `factor`; None for any
    other factor."""
    return outside_validity(footprint_of(db, factor), activity)


def release_expired_bindings(db: Session, organisation_id: int) -> list:
    """Unbind every activity of this tenant resting on a PACT footprint that is not valid
    for its date, for review, journalled (`pact_withdrawal.release_binding`): action
    `unmapped`, actor `engine`, the validity end and its clause in the note. Returns
    ``[{activity_id, factor_id, pf_id}]``. Does NOT commit: the run it precedes does."""
    from .pact_factor import PACT_FACTOR_SOURCE
    from .pact_withdrawal import release_binding
    acts = db.query(ActivityRecord).join(
        EmissionFactor, EmissionFactor.id == ActivityRecord.factor_id).filter(
        ActivityRecord.organisation_id == organisation_id, live(),
        EmissionFactor.source == PACT_FACTOR_SOURCE).order_by(ActivityRecord.id).all()
    footprints, released = {}, []
    for a in acts:
        fid, before = a.factor_id, a.mapping_status
        if fid not in footprints:
            footprints[fid] = footprint_of(db, db.get(EmissionFactor, fid))
        why = outside_validity(footprints[fid], a)
        if why is not None and release_binding(db, a, fid, before, why["reason"]):
            released.append({"activity_id": a.id, "factor_id": fid, "pf_id": why["pf_id"]})
    return released


def lines_outside_validity(db: Session, organisation_id: int, run_ids: list) -> list:
    """`outside_validity`'s answer for each activity a line of these runs priced on a PACT
    factor whose footprint is not valid for it, as the run read the activity (the session's
    object) or as it stands now (read past the session), or [] if there is none. The factor
    is the one each line froze: the activity may have been released since the run read it."""
    from .pact_factor import PACT_FACTOR_SOURCE
    pact = set(db.scalars(select(EmissionFactor.id).where(
        EmissionFactor.source == PACT_FACTOR_SOURCE, factor_visible_to(organisation_id))))
    if not pact:
        return []
    priced = {}
    for aid, details in db.query(EmissionLineItem.activity_id, EmissionLineItem.details
                                 ).filter(EmissionLineItem.run_id.in_(run_ids)):
        fid = json.loads(details).get("factor_id")
        if fid in pact and aid is not None:
            priced.setdefault(aid, fid)
    now = {row.id: row for row in db.execute(select(
        ActivityRecord.id, ActivityRecord.date, ActivityRecord.coverage_start,
        ActivityRecord.coverage_end).where(ActivityRecord.id.in_(priced)))} if priced else {}
    footprints, found = {}, []
    for aid, fid in sorted(priced.items()):
        if fid not in footprints:
            footprints[fid] = footprint_of(db, db.get(EmissionFactor, fid))
        views = [v for v in (db.get(ActivityRecord, aid), now.get(aid)) if v is not None]
        why = next((w for w in (outside_validity(footprints[fid], v) for v in views) if w), None)
        if why is not None:
            found.append(why)
    return found

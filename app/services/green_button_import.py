"""Store what a Green Button file yields, through the ONE shared load-row rule.

WHICH METER AN HOUR BELONGS TO IS THE DANGEROUS PART
An import must never leave one meter's hours under another meter's name, and following
one of its own refusals must never count a meter twice. So the decision is made per
SOURCE (one UsagePoint in the file), before anything is stored — never per hour. Per
hour, site B could be refused where it collided with site A and accepted where it did
not, leaving one name holding A's 00:00-01:00 and B's 02:00: a single meter, full
coverage, 7 kWh where 10 were used.

A source's identity is (host, path, atom id) from `green_button.source_identity`,
stored as `source_ref`. Against a meter already stored, a source is
  * the SAME usage point — same atom id; or, with no atom id on either side, the same
    host and path;
  * AMBIGUOUS — same host and path, different or missing atom id: a utility that
    re-issued its mRID, or a different meter;
  * DIFFERENT — anything else, including CSV rows, which carry no identity.

Rules, each refusing the WHOLE source and naming the statement that resolves it:
  1. The source is already stored (same or ambiguous) under ANOTHER metering point:
     storing it here too counts it twice. Resolution: metering_point=<that name>.
  2. No metering_point given, and the derived name holds hours from anything but the
     same usage point: they would be replaced or interleaved. Resolution:
     metering_point=<that name> if it is the same meter, a new name if it is not.
A caller who passes metering_point has said which meter this is, so hours already
under that name are replaced — rule 1 still applies, which is what stops a NEW name
from being a second copy of a meter already stored under its old one.

A metering point the meter register refuses (hourly_load_store.point_refusal: over 1,024
characters, or a control character) is never stored: load under it could never be
checked against the register, and registering it would be refused. A caller's point is
refused with the whole import (400, naming it); a usage point whose derived name fails
is refused as a source, naming it, and the file's other usage points are stored. Hours
stored under such a point before this rule can be neither replaced (naming the point is
refused) nor stored again under another name (rule 1: a second copy), so a refusal that
meets them names their deletion (DELETE /hourly/loads?metering_point=...) first, never
the point.
"""
import json
from decimal import Decimal
from typing import Optional

from ..models import HourlyLoad
from .green_button import SOURCE_FORMAT, parse_green_button
from .green_button_register import after_import
from .hourly_load_store import (hours_not_stored_once, insert_new_rows, point_refusal,
                                stored_meanwhile_reason, store_load_row)
from .hourly_meter_register import RegisterRefused
from .hourly_meter_wording import DELETE_LOAD

SAME, AMBIGUOUS, DIFFERENT = "same", "ambiguous", "different"


def _source(ref: Optional[str]) -> Optional[tuple]:
    """(host, path, atom id) from a stored source_ref, or None if it has no identity."""
    try:
        host, path, atom = json.loads(ref)
        return host, path, atom
    except (TypeError, ValueError):
        return None


def relation(incoming: tuple, stored: Optional[tuple]) -> str:
    """How a stored source relates to an incoming one: SAME, AMBIGUOUS or DIFFERENT."""
    if stored is None:
        return DIFFERENT
    if incoming[2] and incoming[2] == stored[2]:
        return SAME
    if incoming[0] and incoming[:2] == stored[:2]:
        return SAME if incoming[2] == stored[2] else AMBIGUOUS
    return DIFFERENT


def _stored_sources(db, organisation_id: int) -> dict:
    """{metering_point: [(source_format, source tuple or None, source_file)]}"""
    out = {}
    for point, fmt, ref, name in db.query(
            HourlyLoad.metering_point, HourlyLoad.source_format, HourlyLoad.source_ref,
            HourlyLoad.source_file).filter(
            HourlyLoad.organisation_id == organisation_id,
            HourlyLoad.entity_id.is_(None)).distinct().all():
        out.setdefault(point, set()).add(
            (fmt, _source(ref) if fmt == SOURCE_FORMAT else None, name))
    return out


def shown(point: str) -> str:
    """A metering point as a message names it: quoted with its escapes, so a control
    character is visible; a long one by its two ends and its length."""
    if len(point) <= 120:
        return repr(point)
    return f"{point[:50]!r} ... {point[-50:]!r} ({len(point)} characters)"


def _stored_as(stored: dict, source: Optional[tuple]) -> dict:
    """{metering point: relations} for each point this usage point is already stored
    under: SAME (the same usage point) or AMBIGUOUS (its href under another atom id)."""
    if source is None:
        return {}
    out = {}
    for other, held in sorted(stored.items()):
        rel = {relation(source, s) for f, s, _ in held if f == SOURCE_FORMAT}
        if rel & {SAME, AMBIGUOUS}:
            out[other] = rel
    return out


def _how(rel: set) -> str:
    """How a usage point is already stored: as itself, or by its href alone."""
    return ("is already stored" if SAME in rel else
            "has its href already stored, under a different atom id,")


def point_refused(point: str, stored: dict, source: Optional[tuple]) -> Optional[str]:
    """Why no hour may be stored under a usage point's derived name, or None. If it is
    already stored under a name the register refuses (stored before its rule), those
    hours are deleted first: under another name as well they would be a second copy."""
    rule = point_refusal(point)
    if not rule:
        return None
    said = (f"metering point {shown(point)}, this usage point's host-qualified href, is "
            f"refused: {rule}. The meter register refuses any other, so its hours could "
            f"never be checked against the register, and none is stored. ")
    held = {p: rel for p, rel in _stored_as(stored, source).items() if point_refusal(p)}
    if not held:
        return said + ("Import it with metering_point=<a name the register accepts> to "
                       "store them.")
    where = ("as that metering point" if list(held) == [point] else
             "as metering point " + ", ".join(shown(p) for p in held))
    return said + (
        f"This usage point {_how(set().union(*held.values()))} {where}, from before that "
        f"rule, and stored under another name as well it would be counted twice: if it is "
        f"the same meter, delete those hours ({DELETE_LOAD}), then import it with "
        f"metering_point=<a name the register accepts>.")


def source_refusal(stored: dict, source: Optional[tuple], point: str,
                   named: bool) -> Optional[str]:
    """Why this whole source may not be stored under `point`, or None."""
    for other, rel in _stored_as(stored, source).items():
        if other == point:
            continue
        refused = point_refusal(other)
        if refused:
            # Naming that point to replace those hours is refused (400), so it is never
            # the advice: deleting them is.
            return (f"this usage point {_how(rel)} as metering point {shown(other)}, which "
                    f"the meter register refuses ({refused}): those hours were stored "
                    f"before that rule, and naming that point to replace them is refused. "
                    f"Storing it as '{point}' as well would count it twice. If it is the "
                    f"same meter, delete those hours ({DELETE_LOAD}), then repeat this "
                    f"import.")
        return (f"this usage point {_how(rel)} as metering point '{other}'. Storing it as "
                f"'{point}' as well would count it twice. If it is the same meter, import "
                f"with metering_point='{other}' to replace those hours.")
    if named:
        return None
    blockers = sorted(
        (f or "provenance not recorded", n or "no file name",
         relation(source, s) if source is not None and f == SOURCE_FORMAT else DIFFERENT)
        for f, s, n in stored.get(point, ()))
    blockers = [b for b in blockers if b[2] != SAME]
    if not blockers:
        return None
    fmt, name, rel = blockers[0]
    what = ("hours from this href under a different atom id — a re-issued mRID, or "
            "a different meter" if rel == AMBIGUOUS else
            f"hours from a different source ({fmt}, {name})")
    return (f"metering point '{point}' already holds {what}. None of this usage point's "
            f"hours are stored under it: replacing or interleaving them would leave one "
            f"meter's load under another's name. If it is the same meter, import with "
            f"metering_point='{point}' to replace them; if it is a different meter, "
            f"import with a new metering_point.")


def nothing_imported_reason(parsed: dict) -> str:
    """Why a file produced no storable hour — always something specific, never silence."""
    statuses = [r["status"] for r in parsed["readings"]]
    if not statuses:
        return "the file contains no MeterReading, so there is no interval data to import"
    if "imported" not in statuses:
        if all(s == "not_consumption" for s in statuses):
            return ("the file carries only reverse-flow (19) readings — energy exported to "
                    "the grid. Export is not consumption and is never netted against it, "
                    "so there is nothing to import as Scope 2 load.")
        return ("no reading in the file can be imported: " + "; ".join(
            sorted({r["reason"] for r in parsed["readings"] if r["reason"]})))
    if not parsed["intervals_read"]:
        if parsed["unlinked_interval_blocks"]:
            return (f"{parsed['unlinked_interval_blocks']} IntervalBlock(s) could not be "
                    "tied to exactly one MeterReading (see unlinked_interval_blocks), so "
                    "no interval of an importable reading was read")
        return "the importable readings contain no IntervalReading"
    return ("no hour was covered completely and unambiguously by forward energy "
            "intervals; see rejections and refused_intervals")


def import_green_button(db, organisation_id: int, raw: bytes, *, filename: Optional[str],
                        grid_region: str, metering_point: Optional[str] = None,
                        registration: Optional[dict] = None) -> dict:
    """Parse, decide per source, then store every complete hour. Does not commit: the
    caller commits only when something was accepted, so a refused file leaves nothing.

    `meter_register` is each stored point's standing in the meter register; with
    `registration` the points not yet registered are registered in the same transaction
    (green_button_register). RegisterRefused if one cannot be, or if the caller's
    metering_point is one the register refuses."""
    if metering_point is not None and point_refusal(metering_point):
        raise RegisterRefused(400, (
            f"metering_point {shown(metering_point)} is refused: "
            f"{point_refusal(metering_point)}. The meter register refuses any other, so "
            f"load stored under it could never be checked against the register. Name the "
            f"meter with a metering point the register accepts."))
    parsed = parse_green_button(raw, metering_point)
    named = metering_point is not None
    stored_sources = _stored_sources(db, organisation_id)
    rejected = list(parsed["rejected_hours"])
    stored, refused_sources, decided = [], [], {}
    replaced = changed = 0
    spellings, new_rows, outcomes = {}, [], []
    for row in parsed["rows"]:
        point, hour, ref = row["metering_point"], row["hour_start"], row["source_ref"]
        if (point, ref) not in decided:
            why = (point_refused(point, stored_sources, _source(ref))
                   or source_refusal(stored_sources, _source(ref), point, named))
            decided[(point, ref)] = why
            if why:
                refused_sources.append({"metering_point": point, "source_ref": ref,
                                        "reason": why})
        if point not in spellings:
            spellings[point] = hours_not_stored_once(db, organisation_id, point)
        if decided[(point, ref)]:
            outcomes.append((row, {"reason": decided[(point, ref)]}, None, None))
            continue
        # The store refuses an hour held under another spelling or more than once; the
        # scan of this meter is done once per import, not once per hour.
        queued = len(new_rows)
        rejection, previous = store_load_row(
            db, organisation_id, hour_start=hour, kwh=row["kwh"],
            grid_region=grid_region, metering_point=point, source_file=filename,
            source_format=SOURCE_FORMAT, estimated_kwh=row["estimated_kwh"],
            source_ref=ref, spellings=spellings[point], new_rows=new_rows)
        outcomes.append((row, rejection, previous,
                         queued if len(new_rows) > queued else None))

    # A new hour is stored once the database takes it: another upload may have stored
    # it since this one looked (hourly_load_store.insert_new_rows).
    refused = insert_new_rows(db, new_rows)
    for row, rejection, previous, new in outcomes:
        point, hour = row["metering_point"], row["hour_start"]
        if new is not None and new in refused:
            rejection = {"reason": stored_meanwhile_reason(
                "Import the file again to replace it.")}
        if rejection is None:
            stored.append(row)
            if previous is not None:
                replaced += 1
                changed += previous != row["kwh"]
        else:
            rejected.append({"metering_point": point, "hour_start": hour,
                             "intervals": row["intervals"], **rejection})

    for r in refused_sources:
        r["hours"] = sum(1 for x in rejected if x["metering_point"] == r["metering_point"]
                         and x["reason"] == r["reason"])
    rejected.sort(key=lambda r: (r["metering_point"] or "", r["hour_start"]))
    hours = sorted(r["hour_start"] for r in stored)
    if stored:
        reason = None
    elif refused_sources:
        reason = " | ".join(r["reason"] for r in refused_sources)
    elif parsed["rows"]:
        reason = "every complete hour in the file was refused at storage; see rejections"
    else:
        reason = nothing_imported_reason(parsed)
    return {
        "format": SOURCE_FORMAT,
        "accepted": len(stored),
        "replaced": replaced,
        "replaced_with_a_different_kwh": changed,
        "rejected": len(rejected),
        "rejections": rejected[:50],
        "refused_sources": refused_sources,
        "grid_region": grid_region,
        "metering_points": sorted({r["metering_point"] for r in stored}),
        "metering_point_named_by_caller": named,
        "meter_register": (after_import(db, organisation_id, stored, registration)
                           if stored else None),
        "first_hour": hours[0] if hours else None,
        "last_hour": hours[-1] if hours else None,
        "kwh_imported": float(sum(Decimal(repr(r["kwh"])) for r in stored)),
        "estimated_kwh_imported": float(sum(Decimal(repr(r["estimated_kwh"]))
                                            for r in stored)),
        "readings": parsed["readings"],
        "intervals_read": parsed["intervals_read"],
        "intervals_refused": len(parsed["refused_intervals"]),
        "refused_intervals": parsed["refused_intervals"][:50],
        "unlinked_interval_blocks": parsed["unlinked_interval_blocks"],
        "quality": parsed["quality"],
        "nothing_imported_reason": reason,
        "note": "Only forward (delivered) electricity is imported; export is never netted "
                "against it. A rejected hour is NOT stored as zero load: it is absent, and "
                "the matching report counts the gap and the estimated share. Whether a "
                "usage point may be stored under a metering point is decided for the "
                "whole usage point, never hour by hour; `replaced` counts every hour that "
                "overwrote one.",
    }

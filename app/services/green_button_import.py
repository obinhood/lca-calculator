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
from being a second copy of a meter already stored under its old one. A metering_point
names ONE usage point: from a file of several, the resolution is that usage point
imported from a file of its own, since the file named whole is refused.

An hour another upload stored while the import ran is rejected (the database holds
it), and the way to replace it is the one the API accepts with what is stored then:
the file again, unless the point now holds another source's hours, which rule 2 would
refuse — then naming the meter (stored_meanwhile_remedy).

A metering point the meter register refuses (hourly_load_store.point_refusal: over 1,024
characters or 2,660 bytes, or a control character) is never stored: load under it could
never be checked against the register, and registering it would be refused. A caller's
point is refused with the whole import (400, naming it); a usage point whose derived name
fails is refused as a source, naming it, and the file's other usage points are stored. Hours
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


def _stored_sources(db, organisation_id: int, points: Optional[set] = None) -> dict:
    """{metering_point: [(source_format, source tuple or None, source_file)]}, for every
    point or only `points`."""
    out, query = {}, db.query(
        HourlyLoad.metering_point, HourlyLoad.source_format, HourlyLoad.source_ref,
        HourlyLoad.source_file).filter(HourlyLoad.organisation_id == organisation_id,
                                       HourlyLoad.entity_id.is_(None))
    if points is not None:
        query = query.filter(HourlyLoad.metering_point.in_(sorted(points)))
    for point, fmt, ref, name in query.distinct().all():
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


def _name_it(what: str, single: bool, verb: str = "import") -> str:
    """The import that names this usage point's meter (`what`: "metering_point='X'", "a
    new metering_point"). A metering_point names ONE usage point, and a file holding more
    is refused with one (400), so from such a file it is this usage point on its own."""
    return (f"{verb} with {what}" if single else
            f"import this usage point from a file of its own with {what}")


def _held_beside(stored: dict, source: Optional[tuple], point: str) -> tuple:
    """(what `point` holds from sources other than this usage point, as rule 2 names
    them, its href under another atom id first; whether it holds this usage point's
    hours too)."""
    held = sorted(
        ((f or "provenance not recorded", n or "no file name",
          relation(source, s) if source is not None and f == SOURCE_FORMAT else DIFFERENT)
         for f, s, n in stored.get(point, ())), key=lambda h: (h[2] != AMBIGUOUS, h))
    return [h for h in held if h[2] != SAME], any(h[2] == SAME for h in held)


def _what(held: tuple) -> str:
    fmt, name, rel = held
    return ("hours from this href under a different atom id — a re-issued mRID, or a "
            "different meter" if rel == AMBIGUOUS else
            f"hours from a different source ({fmt}, {name})")


def _if_different(held: tuple, single: bool, together: Optional[str] = None) -> str:
    """The way on if what the point holds (`held`) is a different meter. Its href under
    another atom id is refused under any other name while that meter is stored (rule 1:
    a second copy, if it is the same one re-issued), so the two cannot both be stored;
    any other source can, each under its own name. `together`: "already" or "now", when
    the two are stored under one name."""
    if held[2] == AMBIGUOUS:
        return (f"if it is a different meter, the two cannot both be stored, since under "
                f"another name its href would be refused as a second copy of the meter "
                f"stored there: storing this one means deleting those hours "
                f"({DELETE_LOAD}) and importing it again")
    if together:
        return (f"if it is a different meter, the two are {together} stored under one "
                f"name: delete them ({DELETE_LOAD}) and store each under its own "
                f"metering point")
    return f"if it is a different meter, {_name_it('a new metering_point', single)}"


def point_refused(point: str, stored: dict, source: Optional[tuple],
                  single: bool = True) -> Optional[str]:
    """Why no hour may be stored under a usage point's derived name, or None. If it is
    already stored under a name the register refuses (stored before its rule), those
    hours are deleted first: under another name as well they would be a second copy.
    `single`: whether the file is one usage point, which a metering_point may name."""
    rule = point_refusal(point)
    if not rule:
        return None
    said = (f"metering point {shown(point)}, this usage point's host-qualified href, is "
            f"refused: {rule}. The meter register refuses any other, so its hours could "
            f"never be checked against the register, and none is stored. ")
    name_it = _name_it("metering_point=<a name the register accepts>", single, "import it")
    held = {p: rel for p, rel in _stored_as(stored, source).items() if point_refusal(p)}
    if not held:
        return said + f"{name_it[0].upper()}{name_it[1:]} to store them."
    where = ("as that metering point" if list(held) == [point] else
             "as metering point " + ", ".join(shown(p) for p in held))
    return said + (
        f"This usage point {_how(set().union(*held.values()))} {where}, from before that "
        f"rule, and stored under another name as well it would be counted twice: if it is "
        f"the same meter, delete those hours ({DELETE_LOAD}), then {name_it}.")


def source_refusal(stored: dict, source: Optional[tuple], point: str,
                   named: bool, single: bool = True) -> Optional[str]:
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
        name_it = _name_it(f"metering_point='{other}'", single)
        return (f"this usage point {_how(rel)} as metering point '{other}'. Storing it as "
                f"'{point}' as well would count it twice. If it is the same meter, "
                f"{name_it} to replace those hours.")
    if named:
        return None
    others, own = _held_beside(stored, source, point)
    if not others:
        return None
    same = _name_it(f"metering_point='{point}'", single)
    if own:
        # Under a new name it would be stored twice (rule 1): it is stored here already.
        return (f"metering point '{point}' already holds {_what(others[0])}, beside hours "
                f"of this usage point stored before. This import stores none of its hours "
                f"there: replacing or interleaving them would leave one meter's load under "
                f"another's name. If it is the same meter, {same} to replace them; "
                f"{_if_different(others[0], single, 'already')}.")
    return (f"metering point '{point}' already holds {_what(others[0])}. None of this "
            f"usage point's hours are stored under it: replacing or interleaving them "
            f"would leave one meter's load under another's name. If it is the same meter, "
            f"{same} to replace them; {_if_different(others[0], single)}.")


def stored_meanwhile_remedy(stored: dict, source: Optional[tuple], point: str,
                            named: bool, single: bool) -> str:
    """How an import replaces an hour another upload stored under `point` while it ran,
    as the API accepts it with what is stored now (`stored`): the file again as it was,
    unless the import did not name its meter and the point now holds another source's
    hours, which rule 2 refuses; then naming the meter, or for another meter's hour,
    separating the two: by a name of its own, or, if this usage point's hours are held
    there too, by deleting them and storing each under its own."""
    if named:
        return f"Import the file again, with metering_point='{point}', to replace it."
    others, own = _held_beside(stored, source, point)
    if not others:
        return "Import the file again to replace it."
    name_it = _name_it(f"metering_point='{point}'", single, "import the file again")
    return (f"The metering point now holds {_what(others[0])}, so importing the file again "
            f"as it was would be refused. If it is the same meter, {name_it} to replace it; "
            f"{_if_different(others[0], single, 'now' if own else None)}.")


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
    named, single = metering_point is not None, parsed["usage_points_if_named"] <= 1
    stored_sources = _stored_sources(db, organisation_id)
    rejected = list(parsed["rejected_hours"])
    stored, refused_sources, decided = [], [], {}
    replaced = changed = 0
    spellings, new_rows, outcomes = {}, [], []
    for row in parsed["rows"]:
        point, hour, ref = row["metering_point"], row["hour_start"], row["source_ref"]
        if (point, ref) not in decided:
            why = (point_refused(point, stored_sources, _source(ref), single)
                   or source_refusal(stored_sources, _source(ref), point, named, single))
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
    # it since this one looked (hourly_load_store.insert_new_rows). How to replace it
    # depends on what that upload left under the point, so that is read now.
    refused = insert_new_rows(db, new_rows)
    now = _stored_sources(db, organisation_id, {new_rows[i]["metering_point"]
                                                for i in refused}) if refused else {}
    for row, rejection, previous, new in outcomes:
        point, hour = row["metering_point"], row["hour_start"]
        if new is not None and new in refused:
            rejection = {"reason": stored_meanwhile_reason(stored_meanwhile_remedy(
                now, _source(row["source_ref"]), point, named, single))}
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

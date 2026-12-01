"""Store what a Green Button file yields, through the ONE shared load-row rule.

WHICH METER AN HOUR BELONGS TO IS THE DANGEROUS PART
The parser names each meter after its UsagePoint's href, host included. That is unique
for absolute hrefs, but not for host-relative ones: two utilities that both number from
1 produce the same `espi/1_1/resource/RetailCustomer/1/UsagePoint/1`, and an upsert keyed
on that name would let the second file silently replace the first meter's load with
the second's — a total of 6 kWh reported where 10 were used.

So every stored hour carries `source_ref`: the UsagePoint's host-qualified href and its
atom id (an mRID, stable across downloads and unique across utilities). An import may
replace an hour only when that hour came from the same source — which keeps a re-import
of the same data idempotent — or when the CALLER named the meter with `metering_point`,
saying in so many words that these are the same meter. Anything else is refused and
reported. Every replaced hour is counted in the response.

The converse is refused too: an hour this usage point already supplied under ANOTHER
metering-point name would be stored twice, and the matcher would sum both.
"""
from decimal import Decimal
from typing import Optional

from .green_button import SOURCE_FORMAT, parse_green_button
from .hourly_load_store import (
    differently_spelled_hours, hours_stored_under_other_points, store_load_row,
)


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
        return ("no reading in the file is forward electricity energy that can be "
                "interpreted: " + "; ".join(sorted({r["reason"] for r in parsed["readings"]
                                                    if r["reason"]})))
    if not parsed["intervals_read"]:
        if parsed["unlinked_interval_blocks"]:
            return (f"{parsed['unlinked_interval_blocks']} IntervalBlock(s) could not be "
                    "tied to exactly one MeterReading (see unlinked_interval_blocks), so "
                    "no interval of an importable reading was read")
        return "the importable readings contain no IntervalReading"
    return ("no hour was covered completely and unambiguously by forward energy "
            "intervals; see rejections and refused_intervals")


def import_green_button(db, organisation_id: int, raw: bytes, *, filename: Optional[str],
                        grid_region: str, metering_point: Optional[str] = None) -> dict:
    """Parse, then store every complete hour. Does not commit: the caller commits only
    when something was accepted, so a file that imports nothing leaves nothing behind."""
    parsed = parse_green_button(raw, metering_point)
    named = metering_point is not None
    rejected = list(parsed["rejected_hours"])
    stored, replaced, changed, spellings, elsewhere = [], 0, 0, {}, {}
    for row in parsed["rows"]:
        point, hour, source = row["metering_point"], row["hour_start"], row["source_ref"]
        if point not in spellings:
            spellings[point] = differently_spelled_hours(db, organisation_id, point)
            elsewhere[point] = hours_stored_under_other_points(
                db, organisation_id, SOURCE_FORMAT, source, point)
        clash, other = spellings[point].get(hour), elsewhere[point].get(hour)
        if clash:
            rejection = {"reason": f"this hour is already stored for this metering point "
                                   f"as {sorted(clash)}; storing it again under another "
                                   f"spelling would double count it"}
        elif other:
            rejection = {"reason": f"this usage point's hour is already stored under "
                                   f"metering point {sorted(other)}; storing it under "
                                   f"'{point}' as well would double count it"}
        else:
            rejection, outcome = store_load_row(
                db, organisation_id, hour_start=hour, kwh=row["kwh"],
                grid_region=grid_region, metering_point=point, source_file=filename,
                source_format=SOURCE_FORMAT, estimated_kwh=row["estimated_kwh"],
                source_ref=source, replace_other_sources=named)
        if rejection is None:
            stored.append(row)
            if outcome is not None:
                replaced += 1
                changed += outcome != row["kwh"]
        else:
            rejected.append({"metering_point": point, "hour_start": hour,
                             "intervals": row["intervals"], **rejection})

    rejected.sort(key=lambda r: (r["metering_point"] or "", r["hour_start"]))
    hours = sorted(r["hour_start"] for r in stored)
    return {
        "format": SOURCE_FORMAT,
        "accepted": len(stored),
        "replaced": replaced,
        "replaced_with_a_different_kwh": changed,
        "rejected": len(rejected),
        "rejections": rejected[:50],
        "grid_region": grid_region,
        "metering_points": sorted({r["metering_point"] for r in stored}),
        "metering_point_named_by_caller": named,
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
        "nothing_imported_reason": None if stored else (
            nothing_imported_reason(parsed) if not parsed["rows"] else
            "every complete hour in the file was refused at storage; see rejections"),
        "note": "Only forward (delivered) electricity is imported; export is never netted "
                "against it. A rejected hour is NOT stored as zero load: it is absent, and "
                "the matching report counts the gap and the estimated share. An hour "
                "stored from a different source is replaced only when metering_point "
                "names the meter; `replaced` counts every hour that overwrote one.",
    }

"""Reading frozen run state without letting one bad row take down a report.

Every renderer in this platform reads the JSON blobs frozen onto a run — line
`details`, `run.notes`, declaration `criteria`. Until now each one called
`json.loads` bare, so a SINGLE malformed blob raised, and the exception took out
`/results/summary` and every framework renderer built on it. Not the affected
line: the whole organisation's reporting, for one corrupt row.

The parsers here fail soft so nothing dies, and `corrupt_details` exists so the
corruption is still VISIBLE. That pairing is the point. A parser that quietly
returned {} would trade a loud failure for a silent one — a line whose factor id
could not be read would simply stop appearing in the factor register, and no
reader would be told. Failing soft is only defensible when something else is
counting.

These are for reading state the engine itself wrote. They are NOT an input
boundary: user-supplied JSON should still be validated and rejected, not coerced.
"""
import json
from typing import Optional

from sqlalchemy.orm import Session


def _parsed(raw):
    """What the JSON text `raw` holds, or None where it is not JSON."""
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def parse_detail(raw) -> dict:
    """A frozen detail blob as a dict; anything unusable becomes {}.

    Also coerces non-object JSON: `[]` and `null` are valid JSON but not a detail
    record, and returning them hands a list to callers doing `.get()`.
    """
    parsed = _parsed(raw)
    return parsed if isinstance(parsed, dict) else {}


def part(detail: dict, key: str) -> dict:
    """The object under `key` of a frozen detail; anything else there is as if it were absent.
    `(d.get(key) or {}).get(...)` raised over a string or a list, and took the report down."""
    value = detail.get(key)
    return value if isinstance(value, dict) else {}


def parse_list(raw) -> list:
    """A frozen list blob (``run.notes``) as a list; anything unusable becomes []."""
    parsed = _parsed(raw)
    return parsed if isinstance(parsed, list) else []


# Beside the list wherever it is served, and in the coverage warning every report prints.
EXCLUSIONS_UNREADABLE = (
    "This run's record of the activities it left out, if any, cannot be read: which they are "
    "and why is not shown. How many there are is counted apart and is unaffected.")


def run_exclusions(raw) -> dict:
    """The `exclusions` key of a run, from `run.notes`: the activities it left out, or null
    with `exclusions_note` beside it where something is stored that is no such list. Read as
    [], that said "none" beside a run's own count of what it left out. Nothing stored is a
    run not computed yet, which has none: every computation writes the list, if empty."""
    if raw and not isinstance(_parsed(raw), list):
        return {"exclusions": None, "exclusions_note": EXCLUSIONS_UNREADABLE}
    return {"exclusions": parse_list(raw)}


def parse_optional(raw) -> Optional[dict]:
    """A frozen blob that is legitimately absent, e.g. a readiness snapshot.

    None means "not present"; {} would mean "present and empty", and the two carry
    different meanings to every caller that tests them.
    """
    parsed = _parsed(raw)
    return parsed if isinstance(parsed, dict) else None


def _unreadable(raw) -> bool:
    """Something is stored, and `parse_detail` can use none of it."""
    return bool(raw) and not parse_detail(raw)


def line_detail(raw) -> dict:
    """The `detail` key of a line in a run's lineage, and `detail_note` beside it when the
    details stored for the line cannot be read. Both lineage routes parsed them bare, and one
    such line answered 500 for the whole run, to the assuror too."""
    out = {"detail": parse_detail(raw)}
    if _unreadable(raw):
        out["detail_note"] = (
            "no calculation detail can be read from what is stored for this line, so its "
            "factor, unit conversion and allocations are not shown. Its co2e is stored apart "
            "from them and is unaffected")
    return out


def corrupt_details(db: Session, run_id: int) -> dict:
    """How many of a run's frozen line details cannot be parsed.

    The counterpart to failing soft. Reports keep rendering, and this says how much
    of the underlying record could not be read — so "the pack rendered" never gets
    mistaken for "every line was legible".
    """
    from ..models import EmissionLineItem
    rows = db.query(EmissionLineItem.id, EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run_id).all()
    bad = [lid for lid, raw in rows if _unreadable(raw)]
    return {
        "lines_total": len(rows),
        "lines_unreadable": len(bad),
        "line_ids": sorted(bad)[:100],
        "clean": not bad,
        "note": None if not bad else (
            f"{len(bad)} of {len(rows)} line detail blobs could not be parsed. Those "
            f"lines still carry their co2e — the totals are unaffected — but their "
            f"factor lineage, GWP set and data quality cannot be read, so they are "
            f"absent from the factor register, the pedigree score and the "
            f"uncertainty propagation."),
    }

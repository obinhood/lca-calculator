"""What a redaction did, said as it happened: never an erasure that did not happen.

`lifecycle.redact_activity` overwrites only the free text a row held, with a tombstone,
and stamps `redacted_at` either way. So a row redacted while it held no free text had
nothing erased, and a request that finds a row redacted already erases nothing at all.
Two readers said otherwise. `DELETE /activities/{id}` with mode=auto, on a row a filed run
froze, answered "its free text was erased" whatever the redaction did, over the honest
note of a row that held none. And `GET /organisations/export` said `redacted_activities`
counts the rows whose free text was erased, while it counts every row with `redacted_at`.
`erased_activities` now counts those rows, by their tombstones, and is null with the reason
while a row redacted before tombstones named their activity is exported: that redaction
stamped both fields whether or not they held text, so such a row cannot say either way.

Free of HTTP, like the rest of services/.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityRecord
from .lifecycle import REDACTED_FIELDS

# How every tombstone `lifecycle.tombstone` writes begins, the activity-id form and the
# earlier one without it alike. A redacted row's free-text field holds one, or is as empty
# as it was: once an activity is stored, the only free text written to it is the reason of
# a void, which may come after a redaction (`text_since_redaction`).
TOMBSTONE_START = "[redacted "

# Why erased_activities is null. Until 6504789 a redaction wrote "[redacted <time> -
# <reason>]", naming no activity, over BOTH fields whether or not they held text, so a row
# it redacted cannot say whether any free text was erased from it.
ERASED_UNKNOWN_REASON = (
    "{unknown} redacted row(s) carry the earlier tombstone, [redacted <time> - <reason>] "
    "with no activity named, which was written over both fields whether or not they held "
    "free text, so whether theirs was erased cannot be told; {erased} other row(s) carry a "
    "tombstone saying it was.")

EXPORT_NOTE = (
    "Rows whose free text was erased carry a [redacted ...] tombstone in each field that "
    "held it, and a redacted_at timestamp; erased_activities counts them, so a reader can "
    "tell erased text from text that was never recorded. redacted_activities counts every "
    "row a redaction was applied to, so it also counts those that held no free text: they "
    "carry the redacted_at timestamp but no tombstone, because nothing was erased from them. "
    "A row redacted before a tombstone named its activity carries [redacted <time> - "
    "<reason>] in both fields, whether or not they held free text, so whether it held any "
    "cannot be told: while one is exported, erased_activities is null and "
    "erased_activities_unknown_reason says how many there are.")


def kept_row_note(out: dict, blocking_runs: int, voided: bool) -> str:
    """The note of a mode=auto erasure that kept the row, because filed runs froze it.

    `out` is what `redact_activity` answered: `already_redacted`, or `redacted` with the
    fields it cleared, none when the row held no free text. A row that is not `voided` goes
    on counting, which a caller deleting a mistyped one had to find in the next run's
    total, so the note says it and names the route that stops it."""
    if out["action"] == "already_redacted":
        did = "it was redacted already, at {}, so this request changed nothing".format(
            out["redacted_at"])
    elif not out["fields_cleared"]:
        did = "it held no free text, so no field was overwritten and nothing was erased"
    else:
        did = "its free text was erased ({})".format(", ".join(out["fields_cleared"]))
    counts = "" if voided else (
        ". Later runs still count it: if it was entered by mistake, void it (POST "
        "/activities/{}/void, with the reason in the JSON body)".format(out["activity_id"]))
    return ("hard delete was not available: {} filed run(s) froze this activity, and the "
            "row was kept so those runs stay reproducible; {}{}".format(
                blocking_runs, did, counts))


def _own_tombstone(activity_id: int, field) -> bool:
    return isinstance(field, str) and field.startswith(TOMBSTONE_START) \
        and field.endswith(f" - activity {activity_id}]")


def text_since_redaction(activity: ActivityRecord) -> bool:
    """Whether a redacted row holds free text again: it was voided afterwards, and the
    void's reason is what somebody typed. Read as redacted already, that text could be
    erased by no request and no retention sweep."""
    return (activity.redacted_at is not None and bool(activity.void_reason)
            and not _own_tombstone(activity.id, activity.void_reason))


def _erased(activity_id: int, fields) -> Optional[bool]:
    """Whether a redaction erased free text from a redacted row: a field carries the
    tombstone `lifecycle.tombstone` writes for this row, or none does. None when all that
    one carries is the earlier tombstone, which named no activity and was written over
    every field."""
    if any(_own_tombstone(activity_id, f) for f in fields):
        return True
    return None if any(isinstance(f, str) and f.startswith(TOMBSTONE_START)
                       for f in fields) else False


def redaction_counts(db: Session, organisation_id: int) -> dict:
    """This organisation's activities a redaction was applied to, and those of them whose
    free text it erased (EXPORT_NOTE): null with the reason while any row cannot say."""
    rows = db.query(ActivityRecord.id, *(getattr(ActivityRecord, f) for f in REDACTED_FIELDS))\
        .filter(ActivityRecord.organisation_id == organisation_id,
                ActivityRecord.redacted_at.isnot(None)).all()
    found = [_erased(r[0], r[1:]) for r in rows]
    unknown, erased = found.count(None), found.count(True)
    return {"redacted_activities": len(rows),
            "erased_activities": None if unknown else erased,
            "erased_activities_unknown_reason": ERASED_UNKNOWN_REASON.format(
                unknown=unknown, erased=erased) if unknown else None}

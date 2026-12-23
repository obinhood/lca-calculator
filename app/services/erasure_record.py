"""What a redaction did, said as it happened: never an erasure that did not happen.

`lifecycle.redact_activity` overwrites only the free text a row held, with a tombstone,
and stamps `redacted_at` either way. So a row redacted while it held no free text had
nothing erased, and a request that finds a row redacted already erases nothing at all.
Two readers said otherwise. `DELETE /activities/{id}` with mode=auto, on a row a filed run
froze, answered "its free text was erased" whatever the redaction did, over the honest
note of a row that held none. And `GET /organisations/export` said `redacted_activities`
counts the rows whose free text was erased, while it counts every row with `redacted_at`.

Free of HTTP, like the rest of services/.
"""
from typing import Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..models import ActivityRecord
from .lifecycle import REDACTED_FIELDS

# How every tombstone `lifecycle.tombstone` writes begins, the activity-id form and the
# earlier one without it alike. A redacted row's free-text field holds one, or is as empty
# as it was: nothing writes free text to an activity once it is stored.
TOMBSTONE_START = "[redacted "

EXPORT_NOTE = (
    "Rows whose free text was erased carry a [redacted ...] tombstone in each field that "
    "held it, and a redacted_at timestamp; erased_activities counts them, so a reader can "
    "tell erased text from text that was never recorded. redacted_activities counts every "
    "row a redaction was applied to, so it also counts those that held no free text: they "
    "carry the redacted_at timestamp but no tombstone, because nothing was erased from them.")


def kept_row_note(out: dict, blocking_runs: int) -> str:
    """The note of a mode=auto erasure that kept the row, because filed runs froze it.

    `out` is what `redact_activity` answered: `already_redacted`, or `redacted` with the
    fields it cleared, none when the row held no free text."""
    if out["action"] == "already_redacted":
        did = "it was redacted already, at {}, so this request changed nothing".format(
            out["redacted_at"])
    elif not out["fields_cleared"]:
        did = "it held no free text, so no field was overwritten and nothing was erased"
    else:
        did = "its free text was erased ({})".format(", ".join(out["fields_cleared"]))
    return ("hard delete was not available: {} filed run(s) froze this activity, and the "
            "row was kept so those runs stay reproducible; {}".format(blocking_runs, did))


def redaction_counts(db: Session, organisation_id: int) -> Tuple[int, int]:
    """(redacted, erased): this organisation's activities a redaction was applied to, and
    those of them that carry a tombstone, whose free text it erased (EXPORT_NOTE)."""
    redacted = db.query(func.count(ActivityRecord.id)).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.redacted_at.isnot(None))
    erased = redacted.filter(or_(*(getattr(ActivityRecord, f).startswith(TOMBSTONE_START)
                                   for f in REDACTED_FIELDS)))
    return int(redacted.scalar() or 0), int(erased.scalar() or 0)

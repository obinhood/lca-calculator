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
from typing import Dict, List, Optional, Tuple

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


# Beside `frozen_as`: null, on a blocking run that cannot say whether it froze the activity.
FROZEN_AS_UNKNOWN = (
    "This run could have covered the activity, and its record of the activities it left out "
    "cannot be read in full, so whether it left this one out cannot be told.")


def held_by(blocking_runs: List[dict]) -> Tuple[List[int], List[int]]:
    """The runs that froze an activity, and those that may have left it out and cannot say:
    the ids of each, in the order given. `lifecycle.runs_freezing_activity` answers with
    both, since neither lets the row be deleted, and no text may say of the second that they
    froze it."""
    return ([b["run_id"] for b in blocking_runs if b["frozen_as"] is not None],
            [b["run_id"] for b in blocking_runs if b["frozen_as"] is None])


def may_have_left_out(run_ids: List[int], what: str = "this activity",
                      it: str = "it") -> str:
    """Why `run_ids`, which cannot say, hold `what`: a clause that names them."""
    return (f"run(s) {', '.join(map(str, run_ids))} could have covered {what}, and what is "
            f"recorded of the activities they left out cannot be read in full, so whether "
            f"they left {it} out cannot be told")


def hard_delete_refused(blocking_runs: List[dict]) -> str:
    """The reason of a refused mode=hard erasure, each run given the one that is its own."""
    froze, may_have = held_by(blocking_runs)
    said = []
    if froze:
        said.append(
            f"{len(froze)} calculation run(s) froze this activity. Hard-deleting it would "
            f"drop its lines from the SECR/ESOS energy total and the evidence pack's "
            f"transaction detail of those filed runs, and would change the activity "
            f"fingerprint every one of them reports freshness against.")
    if may_have:
        said.append(
            f"{may_have_left_out(may_have).capitalize()}. Hard-deleting it could leave a "
            f"filed run naming an activity that no longer exists.")
    return " ".join(said + ["Use mode=redact to erase the personal data while keeping the "
                            "run reproducible."])


def unreadable_exclusions(unsure: Dict[int, List[int]]) -> dict:
    """The `unreadable_exclusions` key of a retention answer, or nothing where it has no such
    row. `unsure` is {activity: the runs that cannot say} for the rows redacted for that
    reason alone: a row a run is known to have frozen is redacted whatever these hold."""
    if not unsure:
        return {}
    runs = sorted({r for ids in unsure.values() for r in ids})
    return {"unreadable_exclusions": {
        "activity_ids": sorted(unsure), "run_ids": runs,
        "reason": ("Redacted, not deleted, although no run is known to have frozen them: "
                   + may_have_left_out(runs, "these activities", "any of them") + ".")}}


def kept_row_note(out: dict, blocking_runs: List[dict], voided: bool) -> str:
    """The note of a mode=auto erasure that kept the row, because filed runs froze it or may
    have (`held_by`).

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
    froze, may_have = held_by(blocking_runs)
    why = ["{} filed run(s) froze this activity, and the row was kept so those runs stay "
           "reproducible".format(len(froze))] if froze else []
    if may_have:
        why.append(may_have_left_out(may_have) + ", and the row was kept in case one did")
    return "hard delete was not available: {}; {}{}".format("; ".join(why), did, counts)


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

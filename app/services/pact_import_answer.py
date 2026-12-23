"""What a PACT import's answer says of the pass it makes after its commit.

`pact_store.import_footprint` commits the footprint, then looks again
(`pact_store._after_commit`): supersession both ways, the release of activities bound to
a footprint now withdrawn, the look for partners to notify, each committed in turn. Any
step can fail after an earlier one committed. Each figure here is reported as the pass
DETERMINED it: what a step committed is reported, failure or not, and a figure whose
step never completed reads null with a note saying why and what is known. An empty
list or a 0 there would say there was nothing to do, which nobody looked to see.
"""
from typing import Optional

RECHECK_FAILED = ("document stored; the holder check did not complete; re-importing the "
                  "identical document retries it")
_AGAIN = "Re-importing the identical document looks again."


def report_released(out: dict, released: Optional[list]) -> dict:
    """Say what the post-commit pass unbound. A count: the activities are in the review
    queue, under the basis that says why. None when the pass failed before its release
    committed: unknown, said so, never 0."""
    if released is None:
        out["bindings_released"] = None
        out["bindings_released_note"] = (
            "not determined: the pass that releases activities bound to a footprint its "
            "supplier has withdrawn did not complete. Re-importing the identical document "
            "runs it again, and every calculation run releases them before it computes.")
        return out
    n = len(released)
    out["bindings_released"] = n
    out["bindings_released_note"] = (
        f"{n} {'activity was' if n == 1 else 'activities were'} bound to a footprint its "
        f"supplier has withdrawn: unbound, journalled, and waiting in GET /mappings/review "
        f"to be bound to the current footprint's factor."
    ) if n else None
    return out


def _ids(ids: list) -> str:
    return ", ".join(ids) or "none"


def _arrival_note(by: list) -> Optional[str]:
    return (f"a footprint already held ({', '.join(by)}) declares this one among those "
            f"it replaces, so it arrived already superseded and is stored Deprecated. It "
            f"is kept, because a filed run that used it must still be able to show what "
            f"it used.") if by else None


def report_pass(out: dict, again: dict, *, first: Optional[dict] = None,
                queued_with_import: int = 0) -> dict:
    """Say what supersession and the notices did. `again` is the pass after the commit;
    a figure it did not determine is None. `first` is the look the import made in its own
    transaction, committed with it: None for an identical re-import, which stored nothing
    and names a list only when there is something to say of it: what the pass found, or
    that it did not finish looking."""
    stored = first is not None
    first = first or {"deprecated": [], "superseded_by": []}
    if again["deprecated"] is None:          # supersession never committed: both lists
        out["deprecated_superseded"] = out["deprecated_on_arrival_by"] = None
        out["deprecated_superseded_note"] = (
            "not determined: the look after the commit, for footprints this one replaces "
            "that committed meanwhile, did not complete." + (
                f" Deprecated with the import itself: {_ids(first['deprecated'])}."
                if stored else "") + f" {_AGAIN}")
        out["deprecated_on_arrival_note"] = (
            "not determined: the look after the commit, for a footprint committed "
            "meanwhile that replaces this one, did not complete." + (
                f" Found with the import itself, naming this one among those they "
                f"replace: {_ids(first['superseded_by'])}." if stored else "") + f" {_AGAIN}")
    else:
        deprecated = list(dict.fromkeys([*first["deprecated"], *again["deprecated"]]))
        by = list(dict.fromkeys([*first["superseded_by"], *again["superseded_by"]]))
        if stored:
            out.update({"deprecated_superseded": deprecated,
                        "deprecated_superseded_note": None,
                        "deprecated_on_arrival_by": by,
                        "deprecated_on_arrival_note": _arrival_note(by)})
        else:
            if deprecated:
                out["deprecated_superseded"] = deprecated
            if by:
                out["deprecated_on_arrival_by"] = by
    # A count, not names: which partners hold what is admin-only access state, and the
    # import takes any write credential.
    if again["queued"] is None:
        n = queued_with_import
        out["published_events_queued"] = None
        out["published_events_queued_note"] = (
            "not determined: the look after the commit, for partners holding a footprint "
            "this one replaces, did not complete." + (
                f" {n} {'event was' if n == 1 else 'events were'} queued with the import "
                f"itself." if stored else "") + f" {_AGAIN} A partner is told once.")
    else:
        out["published_events_queued"] = queued_with_import + again["queued"]
        out["published_events_queued_note"] = None
    return out


def incomplete(out: dict, failed: str) -> dict:
    """Mark an import whose post-commit pass failed. The route answers 503."""
    out["holder_check_completed"] = False
    out["reason"] = f"{RECHECK_FAILED} ({failed})"
    return out

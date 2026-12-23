"""The automatic mapping pass, the one way it writes (compare-and-set), and the lock a
person's decision on a line takes.

An upload's pass is org-wide by design: it proposes a factor for every unmapped and
needs_review activity of the organisation, not only the file's own, so a better catalogue
entry upgrades an earlier upload's suggestion. So two uploads in flight at once (on two
workers, or on one now that handlers run in the threadpool) read the same rows, and each
then wrote what it had decided over whatever had been written since: a row journalled
`auto_mapped` twice, from `unmapped` both times, and counted by both uploads. A person's
approval landing mid-pass had its basis rewritten, a binding the release had put back in
the queue for a person was swapped for an industry average, and a row erased mid-pass
failed the whole pass.

EACH WRITE NAMES WHAT IT READ: ``UPDATE ... WHERE id = ? AND`` every column the proposal
replaces or was computed from ``IS`` what the pass read. The status alone is not enough: a
needs_review row keeps its status when it is re-proposed, and so does a line the release
put back in the queue. A row that changed meanwhile is skipped, neither written, journalled
nor counted: it was another writer's decision. Only a write that took is journalled, as
in `pact_withdrawal.release_withdrawn_bindings`.

AND ONLY WHILE ITS FACTOR IS USABLE. The proposal read the factor as usable; a supplier's
correction committing before the write left an automatic binding on the withdrawn figure,
the correction's release having looked before the binding existed. So the write carries
`usable_factor_clause(lock=True)`: on PostgreSQL it share-locks the footprint until the
write commits, as `withdrawn_footprint(lock=True)` does for a person's bind.

NO LOCK IS HELD WHILE THE PASS PROPOSES. Locking the organisation around the pass would
hold SQLite's database-wide write lock through all of it (about 35 s for 50,000 rows), and
every other writer would fail at the 5 s busy timeout. The pass proposes for every row
first, only reading, and its first write takes the lock, as the flush at commit did.
"""
from functools import lru_cache

from sqlalchemy import bindparam, lambda_stmt, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ..models import ActivityRecord, EmissionFactor

# What a pass writes...
MAPPING_COLUMNS = ("factor_id", "suggested_factor_id", "mapping_status", "mapping_basis",
                   "mapping_confidence")
# ...and what its proposal is computed from (resolver.proposed_state). Fixed at upload but
# for `description`, which an erasure redacts.
INPUT_COLUMNS = ("category", "subcategory", "description", "geo", "unit")
READ_COLUMNS = MAPPING_COLUMNS + INPUT_COLUMNS

# The column naming the factor a new state rests on, by the journal action for it.
_RESTS_ON = {"auto_mapped": "factor_id", "suggested": "suggested_factor_id"}

_CHUNK = 500

# How many skipped rows the upload's note names.
_NAMED = 20


def read_state(activity: ActivityRecord) -> dict:
    """The columns a write compares, as `activity` holds them."""
    return {c: getattr(activity, c) for c in READ_COLUMNS}


def _postgresql(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


@lru_cache(maxsize=None)
def _compare_and_set(rests_on_a_factor: bool):
    """The write, one statement for each shape, bound for each row.

    The pass holds SQLite's write lock from its first write to its commit, and the base
    pass flushed 5,001 rows in 0.19 s. Built from each row's values, the statement was
    compiled for each, and the lock was held 2.3 s; bound, 1.2 s, nearly all of it spent
    generating the statement's cache key from its tree for every row. As a lambda
    statement its key is the lambda's code: 0.37 s. Against the table, not the entity, so
    the ORM's bulk-update machinery stays out of a loop over every row."""
    if rests_on_a_factor:
        return lambda_stmt(lambda: _statement(True))
    return lambda_stmt(lambda: _statement(False))


def _statement(rests_on_a_factor: bool):
    """UPDATE activities SET <MAPPING_COLUMNS> WHERE id = ? AND each of READ_COLUMNS IS
    what was read [AND the factor the new state rests on is usable, share-locking it]."""
    from .pact_factor import usable_factor_clause
    t = ActivityRecord.__table__
    where = [t.c.id == bindparam("cas_id"),
             *(t.c[c].is_not_distinct_from(bindparam(f"was_{c}")) for c in READ_COLUMNS)]
    if rests_on_a_factor:       # and only while the factor may still price a line
        where.append(select(EmissionFactor.id).where(
            EmissionFactor.id == bindparam("cas_on"),
            usable_factor_clause(lock=True)).exists())
    return t.update().where(*where).values(
        {t.c[c]: bindparam(f"now_{c}") for c in MAPPING_COLUMNS})


def write_mapping(db: Session, activity: ActivityRecord, read: dict, new: dict,
                  action: str) -> bool:
    """Write `new` (the MAPPING_COLUMNS) over `activity` if its row is still as `read` and
    the factor `new` rests on is still usable, and journal `action` if that moved the
    binding or the status. Returns whether the write took; if not, `activity` is expired,
    so whoever reads it next in this session reads it as it is now. Uncommitted."""
    from .mapping_audit import record as _audit
    params = {"cas_id": activity.id, **{f"was_{c}": read[c] for c in READ_COLUMNS},
              **{f"now_{c}": new[c] for c in MAPPING_COLUMNS}}
    rests_on = new[_RESTS_ON[action]] if action in _RESTS_ON else None
    if rests_on is not None:
        params["cas_on"] = rests_on
    if db.execute(_compare_and_set(rests_on is not None), params).rowcount != 1:
        db.expire(activity)
        return False
    for column in MAPPING_COLUMNS:
        set_committed_value(activity, column, new[column])
    db.expire(activity, ["factor", "suggested_factor"])
    if (new["factor_id"], new["mapping_status"]) == (read["factor_id"],
                                                     read["mapping_status"]):
        return True             # a refreshed suggestion: nothing moved, not a decision
    _audit(db, activity, action, from_factor_id=read["factor_id"],
           from_status=read["mapping_status"],
           # "engine", not NULL. NULL is reserved for rows written before identity existed,
           # and a machine binding is a DIFFERENT fact from an unknown one: the journal must
           # keep them apart, or an assuror reading an unattributed event cannot tell
           # "nobody knows who" from "no human was involved".
           actor="engine",
           note=f"automatic mapping: basis={new['mapping_basis']!r} "
                f"confidence={new['mapping_confidence']!r}",
           commit=False)
    return True


def still_as_read(db: Session, reads: dict) -> set:
    """Of `reads` ({activity id: read_state}), the ids whose rows are still as read."""
    ids, same = list(reads), set()
    columns = [getattr(ActivityRecord, c) for c in READ_COLUMNS]
    for i in range(0, len(ids), _CHUNK):
        for row in db.execute(select(ActivityRecord.id, *columns).where(
                ActivityRecord.id.in_(ids[i:i + _CHUNK]))):
            if dict(zip(READ_COLUMNS, row[1:])) == reads[row[0]]:
                same.add(row[0])
    return same


def settle(db: Session, plans: list) -> dict:
    """Carry out proposals made before any of them is written: each plan, ``(activity, the
    state read, the state proposed, its journal action)``, that changes its row is written
    by `write_mapping`, and the row of each that does not is read again. Returns ``{activity
    id: the status the activity is left in}``, or None for one that was not this caller's to
    decide: its row changed after it was read, or its factor was withdrawn meanwhile."""
    left, unchanged = {}, {}
    for a, read, new, action in plans:
        aid = a.id              # before the write: one that fails expires `a`, and a row
        if all(new[c] == read[c] for c in MAPPING_COLUMNS):     # gone cannot be reloaded
            unchanged[aid] = (a, read)
        elif write_mapping(db, a, read, new, action):
            left[aid] = new["mapping_status"]
        else:
            left[aid] = None
    same = still_as_read(db, {aid: read for aid, (_, read) in unchanged.items()})
    for aid, (a, read) in unchanged.items():
        if aid in same:
            left[aid] = read["mapping_status"]
        else:
            db.expire(a)
            left[aid] = None
    return left


def map_pending(db: Session, organisation_id: int, gwp_set: str = "AR6") -> dict:
    """The automatic mapping pass over one organisation's activities that are not bound,
    are unmapped or awaiting review, and were not released for a person to rebind
    (`pact_withdrawal.reproposable`): exact matches bind, coarser ones are suggested.

    Returns ``{"mapping": {status: count}, "skipped": [activity id, ...]}``. `mapping`
    counts the rows this pass decided, by the status it left them in: each it wrote, and
    each it found already as the policy leaves it and, read again after its writes, still
    so. `skipped` names the rest, in id order: rows that changed after the pass read them,
    or whose proposed factor was withdrawn meanwhile. Uncommitted: the caller commits, or
    rolls back.
    """
    from . import resolver
    from .pact_withdrawal import reproposable
    db.flush()
    rows = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.factor_id.is_(None),
        # As before; note that NULL in an IN list matches nothing, so a NULL status is not
        # selected.
        ActivityRecord.mapping_status.in_(["unmapped", "needs_review", None]),
        reproposable()).order_by(ActivityRecord.id).populate_existing().all()
    left = settle(db, [(a, read_state(a), *resolver.proposed_state(db, a, gwp_set))
                       for a in rows])
    counts = {"auto": 0, "needs_review": 0, "unmapped": 0}
    for status in left.values():
        if status is not None:
            counts[status] += 1
    return {"mapping": counts, "skipped": sorted(a for a, s in left.items() if s is None)}


def skipped_note(ids: list) -> str:
    """What an upload says of the rows its pass left alone (`map_pending`'s `skipped`).

    Only what holds for every one of them. It said the next upload's pass proposes for
    each again, which a line released for a person to rebind never is, and that whoever
    changed a row journalled it, which an erasure does not."""
    n = len(ids)
    named = ", ".join(str(i) for i in ids[:_NAMED]) + (
        f", and {n - _NAMED} more" if n > _NAMED else "")
    if n == 1:
        return (f"1 row was left as it is by this upload's mapping pass and is not counted "
                f"in `mapping`: activity {named}. After the pass read it, another writer "
                f"changed or erased it (another mapping pass, a person's decision, "
                f"a supplier correction's release, or an erasure), or its supplier "
                f"withdrew the factor the pass proposed for it. GET /mappings/audit?"
                f"activity_id={ids[0]} shows its mapping journal while it exists.")
    return (f"{n} rows were left as they are by this upload's mapping pass and are not "
            f"counted in `mapping`: activities {named}. After the pass read them, another "
            f"writer changed or erased each (another mapping pass, a person's decision, "
            f"a supplier correction's release, or an erasure), or its supplier "
            f"withdrew the factor the pass proposed for it. GET /mappings/audit?"
            f"activity_id=<id> shows the mapping journal of each that still exists.")


def read_to_decide(db: Session, organisation_id: int, ids) -> dict:
    """The organisation's activities among `ids` ({id: activity}), read under the lock
    their write takes, held to the commit: for a person's approval, override or PACT bind.

    Each read the line and then wrote it unconditionally, so an upload whose pass bound the
    line in between was written over: two transitions out of one state in the journal, and
    an approval keeping the pass's basis and confidence on the suggestion it bound. Read
    under the lock, the decision is on the line as it is, and a pass writing it meanwhile
    waits for the decision and then finds the line decided (its compare-and-set no longer
    matches). PostgreSQL locks the rows, in id order, as the write would (FOR NO KEY
    UPDATE). SQLite drops the clause and admits one writer: the lock there is
    `lock_organisation`'s, a write that changes nothing."""
    from ..database import lock_organisation
    q = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.id.in_(list(ids))).order_by(ActivityRecord.id).populate_existing()
    if _postgresql(db):
        return {a.id: a for a in q.with_for_update(key_share=True)}
    lock_organisation(db, organisation_id)
    return {a.id: a for a in q}

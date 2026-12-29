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

EACH WRITE NAMES WHAT IT READ: ``UPDATE ... WHERE id = ? AND`` every mapping column ``IS``
what the pass read. The status alone is not enough: a needs_review row keeps its
status when it is re-proposed, and so does a line the release put back in the queue. A row
that changed meanwhile is skipped, neither written, journalled nor counted: it was another
writer's decision. Only a write that took is journalled, as in
`pact_withdrawal.release_withdrawn_bindings`.

THE INPUTS ARE NOT COMPARED. The proposal is computed from category, subcategory,
description, geo and unit, and no writer changes any of them after the upload but the
erasure, which rewrites the description (services/lifecycle.redact_activity) and nothing a
write compares. A binding written after it leaves the row as the pass and then the erasure
would, one after the other; compared, the description only made the pass skip a correct
exact binding (tests/test_automap_writers.py).

AND ONLY WHILE ITS FACTOR IS USABLE. The proposal read the factor as usable; a supplier's
correction committing before the write left an automatic binding on the withdrawn figure,
the correction's release having looked before the binding existed. So the write carries
`usable_factor_clause(lock=True)`: on PostgreSQL it share-locks the footprint until the
write commits, as `withdrawn_footprint(lock=True)` does for a person's bind.

NO LOCK IS HELD WHILE THE PASS PROPOSES, AND IT WRITES ALL ITS ROWS IN ONE STATEMENT.
Locking the organisation around the pass would hold SQLite's database-wide write lock
through all of it (about 35 s for 50,000 rows), and every other writer would fail at the
5 s busy timeout. The pass proposes for every row first, only reading, and does before it
writes whatever it can. Then it takes the lock (`hold_rows` on PostgreSQL, which locks rows
as each statement reaches them: its rows, in id order, as their UPDATE would lock them, so
two passes cannot each hold a row the other waits for; SQLite's one writer, through
`lock_organisation`), reads its rows again under it, and writes those still as read with
one compare-and-set run over each of them (executemany). Under the lock only the pass can
move them, so the rows it reads as proposed afterwards are the ones it wrote, and the rest
found their factor withdrawn; then it journals them in one statement. Nothing uses
RETURNING, which SQLite has only since 3.35. The cost was per statement, not per row: at
50,000 rows over 1,000 factors one statement per row held SQLite's lock 3.4 s, one per
group of rows read and proposed alike 7 to 9.4 s, and a writer waiting on it failed at the
5 s busy timeout; the flush it replaced held it 1.2 s, and this run 1.0 to 1.2 s, however
many factors the rows propose.
"""
from functools import lru_cache

from sqlalchemy import bindparam, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ..models import ActivityRecord, EmissionFactor
from .activity_void import live

# What a pass writes, and all a write compares (see THE INPUTS ARE NOT COMPARED).
MAPPING_COLUMNS = ("factor_id", "suggested_factor_id", "mapping_status", "mapping_basis",
                   "mapping_confidence")

# The column naming the factor a new state rests on, by the journal action for it.
_RESTS_ON = {"auto_mapped": "factor_id", "suggested": "suggested_factor_id"}

# Rows a lock or a read names at a time: 500 ids, under SQLite's oldest variable limit.
_BATCH = 500

# How many skipped rows the upload's note names.
_NAMED = 20


def read_state(activity: ActivityRecord) -> dict:
    """The columns a write compares, as `activity` holds them."""
    return {c: getattr(activity, c) for c in MAPPING_COLUMNS}


def _postgresql(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def hold_rows(db: Session, ids) -> None:
    """On PostgreSQL, lock the activities `ids` as an UPDATE of them would, held to the
    commit: FOR NO KEY UPDATE (a run's lines and the journal's events referencing them do
    not wait), `_BATCH` at a time, in id order. Two transactions that each lock what they
    write this way, before writing any of it, cannot each hold a row the other waits for.
    SQLite drops the clause and admits one writer: nothing is read there."""
    if not _postgresql(db):
        return
    t, ids = ActivityRecord.__table__, sorted(ids)
    for i in range(0, len(ids), _BATCH):
        db.execute(select(t.c.id).where(t.c.id.in_(ids[i:i + _BATCH]))
                   .order_by(t.c.id).with_for_update(key_share=True))


@lru_cache(maxsize=None)
def _compare_and_set(rests_on_a_factor: bool):
    """UPDATE activities SET <MAPPING_COLUMNS> WHERE id = ? AND it is not voided AND each of
    MAPPING_COLUMNS IS what was read [AND the factor the new state rests on is usable,
    share-locking it]: run over many rows at once (executemany). Against the table, not the
    entity, so the ORM's bulk-update machinery stays out of it."""
    from .pact_factor import usable_factor_clause
    t = ActivityRecord.__table__
    where = [t.c.id == bindparam("cas_id"), t.c.voided_at.is_(None),
             *(t.c[c].is_not_distinct_from(bindparam(f"was_{c}")) for c in MAPPING_COLUMNS)]
    if rests_on_a_factor:       # and only while the factor may still price a line
        where.append(select(EmissionFactor.id).where(
            EmissionFactor.id == bindparam("cas_on"),
            usable_factor_clause(lock=True)).exists())
    return t.update().where(*where).values(
        {t.c[c]: bindparam(f"now_{c}") for c in MAPPING_COLUMNS})


def write_mapping(db: Session, writes: list) -> None:
    """Write each of `writes`, ``(activity id, the state read, the state proposed, its
    journal action)``, over its row if the row is still as read and the factor the new
    state rests on is still usable. One statement for the rows whose new state rests on a
    factor and one for the rest, each run over all of them (executemany). Uncommitted, and
    not journalled: `settle` reads which took, and journals them."""
    shapes = {True: [], False: []}
    for aid, read, new, action in writes:
        params = {"cas_id": aid, **{f"was_{c}": read[c] for c in MAPPING_COLUMNS},
                  **{f"now_{c}": new[c] for c in MAPPING_COLUMNS}}
        rests_on = new[_RESTS_ON[action]] if action in _RESTS_ON else None
        if rests_on is not None:
            params["cas_on"] = rests_on
        shapes[rests_on is not None].append(params)
    for rests_on_a_factor, params in shapes.items():
        if params:
            db.execute(_compare_and_set(rests_on_a_factor), params)


def _event(activity: ActivityRecord, read: dict, new: dict, action: str):
    """The journal row (mapping_audit.record_many) of writing `new` over `read`, but for
    its `at`, or None when that moves neither the binding nor the status: a refreshed
    suggestion is not a decision."""
    if (new["factor_id"], new["mapping_status"]) == (read["factor_id"],
                                                     read["mapping_status"]):
        return None
    return {"organisation_id": activity.organisation_id, "activity_id": activity.id,
            "action": action, "from_factor_id": read["factor_id"],
            "to_factor_id": new["factor_id"], "from_status": read["mapping_status"],
            "to_status": new["mapping_status"], "basis": new["mapping_basis"],
            "confidence": new["mapping_confidence"],
            "note": f"automatic mapping: basis={new['mapping_basis']!r} "
                    f"confidence={new['mapping_confidence']!r}",
            # "engine", not NULL. NULL is reserved for rows written before identity
            # existed, and a machine binding is a DIFFERENT fact from an unknown one: the
            # journal must keep them apart, or an assuror reading an unattributed event
            # cannot tell "nobody knows who" from "no human was involved".
            "actor": "engine", "actor_user_id": None}


def still_as_read(db: Session, reads: dict) -> set:
    """Of `reads` ({activity id: read_state}), the ids whose rows are still as read. A row
    voided meanwhile is not: a void leaves every mapping column, so the columns alone would
    bind it, or count it as one this pass decided."""
    ids, same = list(reads), set()
    columns = [getattr(ActivityRecord, c) for c in MAPPING_COLUMNS]
    for i in range(0, len(ids), _BATCH):
        for row in db.execute(select(ActivityRecord.id, *columns).where(
                ActivityRecord.id.in_(ids[i:i + _BATCH]), live())):
            if dict(zip(MAPPING_COLUMNS, row[1:])) == reads[row[0]]:
                same.add(row[0])
    return same


def settle(db: Session, plans: list) -> dict:
    """Carry out proposals made before any of them is written: each plan, ``(activity, the
    state read, the state proposed, its journal action)``, in id order. The plans that
    change their row are written together by `write_mapping`, under the lock, if their row
    is still as read; the row of each that does not is read again. Returns ``{activity id:
    the status the activity is left in}``, or None for one that was not this caller's to
    decide: its row changed after it was read, or its factor was withdrawn meanwhile. A row
    not written is expired, so whoever reads it next in this session reads it as it is now.

    What can be done for each row is done BEFORE the lock, which holds SQLite's one writer
    until the commit: the state each write leaves is set on its activity as committed (and
    expired again if the write does not take), its journal row is made, and the rows it
    leaves as they are are read again.
    """
    from ..database import lock_organisation
    from .calc import _utcnow_iso
    from .mapping_audit import record_many
    left, unchanged, changes = {}, {}, []
    for a, read, new, action in plans:
        aid = a.id              # now: a write that fails leaves `a` expired, and a row
        if all(new[c] == read[c] for c in MAPPING_COLUMNS):     # gone cannot be reloaded
            unchanged[aid] = (a, read)
            continue
        changes.append((aid, a, read, new, action, _event(a, read, new, action)))
        for column in MAPPING_COLUMNS:
            set_committed_value(a, column, new[column])
        db.expire(a, ["factor", "suggested_factor"])
    same = still_as_read(db, {aid: read for aid, (_, read) in unchanged.items()})
    for aid, (a, read) in unchanged.items():
        if aid in same:
            left[aid] = read["mapping_status"]
        else:
            db.expire(a)
            left[aid] = None
    took = set()
    if changes:
        # The lock, held to the commit: on PostgreSQL the rows, in id order, so two passes
        # cannot deadlock; on SQLite the one writer, by a write that changes nothing.
        hold_rows(db, [c[0] for c in changes])
        if not _postgresql(db):
            for organisation_id in sorted({c[1].organisation_id for c in changes}):
                lock_organisation(db, organisation_id)
        # Under it only this pass moves its rows: it writes those still as read, and those
        # it then reads as proposed are the ones it wrote (the rest found their factor
        # withdrawn).
        mine = still_as_read(db, {aid: read for aid, _, read, _, _, _ in changes})
        writes = [(aid, read, new, action) for aid, _, read, new, action, _ in changes
                  if aid in mine]
        write_mapping(db, writes)
        took = still_as_read(db, {aid: new for aid, _, new, _ in writes})
    at, events = _utcnow_iso(), []      # stamped under the write, as `record` stamps
    for aid, a, _, new, _, event in changes:
        if aid not in took:
            db.expire(a)
            left[aid] = None
            continue
        left[aid] = new["mapping_status"]
        if event is not None:
            events.append({**event, "at": at})
    record_many(db, events)
    return left


def map_pending(db: Session, organisation_id: int, gwp_set: str = "AR6") -> dict:
    """The automatic mapping pass over one organisation's activities that are not voided,
    not bound, are unmapped or awaiting review, and were not released for a person to rebind
    (`pact_withdrawal.reproposable`): exact matches bind, coarser ones are suggested.

    Returns ``{"mapping": {status: count}, "skipped": [activity id, ...]}``. `mapping`
    counts the rows this pass decided, by the status it left them in: each it wrote, and
    each it found already as the policy leaves it and, read again before it writes, still
    so. `skipped` names the rest, in id order: rows that changed after the pass read them,
    or whose proposed factor was withdrawn meanwhile. Uncommitted: the caller commits, or
    rolls back.
    """
    from . import resolver
    from .pact_withdrawal import reproposable
    db.flush()
    rows = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id, live(),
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
                f"a supplier correction's release, a void, or an erasure), or its supplier "
                f"withdrew the factor the pass proposed for it. GET /mappings/audit?"
                f"activity_id={ids[0]} shows its mapping journal while it exists.")
    return (f"{n} rows were left as they are by this upload's mapping pass and are not "
            f"counted in `mapping`: activities {named}. After the pass read them, another "
            f"writer changed or erased each (another mapping pass, a person's decision, "
            f"a supplier correction's release, a void, or an erasure), or its supplier "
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
    UPDATE), and the pass locks its rows the same way. SQLite drops the clause and admits one
    writer: the lock there is `lock_organisation`'s, a write that changes nothing."""
    from ..database import lock_organisation
    q = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.id.in_(list(ids))).order_by(ActivityRecord.id).populate_existing()
    if _postgresql(db):
        return {a.id: a for a in q.with_for_update(key_share=True)}
    lock_organisation(db, organisation_id)
    return {a.id: a for a in q}

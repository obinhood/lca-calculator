"""Every writer of a line's mapping, against the automatic pass: each transition once.

tests/test_automap_transitions.py races the pass against the writers that land while it
proposes. These pin what the first round of that left open: what the upload says of the
rows its pass left alone; a binding the pass made, released by a supplier's withdrawal,
with nothing as good to bind it to; a person whose request read the line before a pass
wrote it; how long the pass's writes keep SQLite's one writer to itself, and an erasure
mid-pass; and on PostgreSQL, the order rows are locked in, by the pass, by a person and by
a hard delete. Same harness: the real app, on a file database the migrations built, behind
the engine the app builds. Where a case has a control, it differs in the cause alone.
"""
import sys
import threading
from contextlib import contextmanager

import pytest
from sqlalchemy import event

from app import database
from app import main as main_mod
from app.models import ActivityRecord, EmissionFactor, MappingAuditEvent
from app.services import units
from tests.test_automap_transitions import (  # noqa: F401  (live, migrated: fixtures)
    NAMED, X, Y, _add_factor, _as_uploads_once_bound_footprints, _correction, _id, _import,
    _materialised, _post, _queue, _row, _skip_notes, _upload, _upload_response,
    _write_lock_free, live, migrated, parked)


def _events(live, aid):
    """The journal of one activity, oldest first."""
    with live["Session"]() as db:
        return [(e.action, e.from_factor_id, e.from_status, e.to_factor_id, e.to_status)
                for e in db.query(MappingAuditEvent).filter(
                    MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id)]


def _a_chain(events):
    """Each transition starts where the one before it left the line: none is made twice."""
    return all(nxt[1:3] == (prev[3], prev[4]) for prev, nxt in zip(events, events[1:]))


# --- what the upload says of the rows it left alone ---------------------------------------

def _race(live, monkeypatch, kind):
    """Run one race that leaves rows to another writer. Returns (the upload's body, the
    ids of the rows its pass left alone)."""
    if kind == "another_upload":
        with parked(monkeypatch, "X two", lambda: _upload(live, "Y", *Y)):
            body = _upload(live, "X", *X)
        return body, sorted(_id(live, d) for d in ("X one", "X two"))
    if kind == "a_released_persons_binding":
        a, fa = _materialised(live, category="polymer")
        _upload(live, "R", NAMED)
        aid = _id(live, "named PP purchase")

        def decided_then_withdrawn():
            assert _post(live, f"/mappings/{aid}/approve").status_code == 200
            assert _import(live, _correction(a))["bindings_released"] == 1
        with parked(monkeypatch, "named PP purchase", decided_then_withdrawn):
            body = _upload(live, "P", "2027-04-01,steel,,P purchase,5,kg,GB")
        return body, [aid]
    _upload(live, "S", "2025-01-01,steel,,old steel,5,kg,GB")
    _add_factor(live, "steel", "GB", "kg", 2.0)
    sid = _id(live, "old steel")
    with parked(monkeypatch, "old steel", lambda: live["client"].delete(
            f"/activities/{sid}", headers=live["hdr"], params={"mode": "hard"})):
        body = _upload(live, "X", X[0])
    return body, [sid]


# The note, whole: a claim it must not make fails the test however it is worded.
_NOTE_ONE = ("1 row was left as it is by this upload's mapping pass and is not counted in "
             "`mapping`: activity {first}. After the pass read it, another writer changed or "
             "erased it (another mapping pass, a person's decision, a supplier correction's "
             "release, a void, or an erasure), or its supplier withdrew the factor the pass proposed "
             "for it. GET /mappings/audit?activity_id={first} shows its mapping journal while "
             "it exists.")
_NOTE_MANY = ("{n} rows were left as they are by this upload's mapping pass and are not "
              "counted in `mapping`: activities {named}. After the pass read them, another "
              "writer changed or erased each (another mapping pass, a person's decision, a "
              "supplier correction's release, a void, or an erasure), or its supplier withdrew the "
              "factor the pass proposed for it. GET /mappings/audit?activity_id=<id> shows the "
              "mapping journal of each that still exists.")


@pytest.mark.parametrize("kind", ["another_upload", "a_released_persons_binding",
                                  "a_hard_delete"])
def test_the_upload_names_the_rows_its_pass_left_alone_and_claims_nothing_untrue(
        live, monkeypatch, kind):
    """The note promised that a row left alone is proposed again by the next upload's pass,
    and that whoever changed it journalled it. A person's binding the release put back in
    the queue waits for a person; a hard delete takes the row's journal with it. The note
    now names the rows, so each can be looked up, and says only what holds for every one.
    Pinned whole: a ban on phrases let the same promise through in other words."""
    from app.services.mapping_pass import skipped_note
    body, ids = _race(live, monkeypatch, kind)
    assert _skip_notes(body) == [
        _NOTE_ONE.format(first=ids[0]) if len(ids) == 1 else
        _NOTE_MANY.format(n=len(ids), named=", ".join(str(i) for i in ids))], (ids, body)
    assert skipped_note(list(range(1, 23))) == _NOTE_MANY.format(n=22, named=(
        "1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, and 2 more"))


# --- a binding the pass made, released, with nothing as good to replace it ----------------

@pytest.mark.parametrize("meanwhile", ["nothing_matches", "an_industry_average_matches"])
def test_a_released_automatic_binding_waits_in_the_queue_until_one_as_good_is_found(
        live, meanwhile):
    """A's correction releases a line the pass bound to A's factor, and another file is
    uploaded before the correction is materialised. The pass may bind the line again, as
    it bound it before; with nothing to bind it to, it demoted the line to `unmapped`, out
    of the review queue, and an industry average replaced the reason it was queued with a
    suggestion. Until the pass can bind it, the line stays as released. The binding is one
    an upload made before uploads stopped binding footprints (pact-numbers-02).
    tests/test_automap_transitions.py pins the binding once a reference factor is there."""
    a, fa = _materialised(live, category="polymer")
    with _as_uploads_once_bound_footprints():
        _upload(live, "B", "2027-03-01,polymer,Acme Chemicals GmbH,the line,100,kg,DE")
    assert _row(live, "the line")["factor_id"] == fa
    assert _import(live, _correction(a))["bindings_released"] == 1
    if meanwhile == "an_industry_average_matches":
        _add_factor(live, "polymer", "DE", "kg", 1.5)
    aid, released = _id(live, "the line"), _row(live, "the line")
    assert released == {"factor_id": None, "status": "needs_review", "suggested": None,
                        "basis": "pact_footprint_withdrawn_auto", "confidence": None}
    journal = _events(live, aid)
    nxt = _upload(live, "U", "2027-04-01,steel,,unrelated purchase,5,kg,DE")
    assert _row(live, "the line") == released
    assert _events(live, aid) == journal
    assert aid in _queue(live)
    assert nxt["mapping"] == {"auto": 0, "needs_review": 1, "unmapped": 1}, nxt
    r = _post(live, f"/mappings/{aid}/approve")
    assert r.status_code == 400, r.text
    assert "withdrawn" in r.json()["detail"] and "no suggestion" in r.json()["detail"]


# --- a person deciding while a pass runs --------------------------------------------------

_ACTION = {"approve": "approved", "override": "overridden", "bind": "pact_bound"}


def _decide(live, how, aid, fa):
    return {"approve": lambda: _post(live, f"/mappings/{aid}/approve"),
            "override": lambda: _post(live, f"/mappings/{aid}/override", factor_id=fa),
            "bind": lambda: _post(live, f"/pact/factors/{fa}/bind", activity_ids=str(aid)),
            }[how]()


def _while_deciding(monkeypatch, how, action):
    """Run `action` once inside the person's request, after it has read the line and before
    it writes: where approve and override look at the footprint, where bind converts units."""
    fired = []

    def once(real):
        def hooked(*args, **kw):
            if not fired:
                fired.append(None)      # first: the upload `action` starts calls this too
                fired[0] = action()
            return real(*args, **kw)
        return hooked
    if how == "bind":
        monkeypatch.setattr(units, "convert", once(units.convert))
    else:
        monkeypatch.setattr(main_mod, "_refuse_a_withdrawn_footprint",
                            once(main_mod._refuse_a_withdrawn_footprint))
    return fired


def _upload_meanwhile(live, monkeypatch, line):
    """Upload `line` on another thread. Return once its first write is being waited for, or,
    if nothing holds it back, once the upload is done: {"took_its_first_write": bool,
    "join": () -> the upload's body}."""
    real, here, took, out = database.lock_organisation, threading.Event(), threading.Event(), []

    def lock(session, organisation_id):
        mine = sys._getframe(1).f_code.co_name == "upload_activities"   # not the person's
        if mine:
            here.set()
        real(session, organisation_id)
        if mine:
            took.set()
    monkeypatch.setattr(database, "lock_organisation", lock)
    worker = threading.Thread(target=lambda: out.append(_upload_response(live, "P", line)))
    worker.start()
    assert here.wait(30), "the upload never reached its first write"
    went = took.wait(1.0)       # one UPDATE: unless it is waiting for a lock, it is done
    if went:
        worker.join(30)         # nothing held it: let it map the line before the decision

    def join():
        worker.join(30)
        assert out and out[0].status_code == 200, out and out[0].text
        return out[0].json()
    return {"took_its_first_write": went, "join": join}


@pytest.mark.parametrize("how", ["approve", "override", "bind"])
@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_a_persons_decision_reads_the_line_it_writes_over(live, monkeypatch, racing, how):
    """A person's approval, override or PACT bind read the line and then wrote it
    unconditionally. An upload whose pass bound the line in between was written over: the
    journal held two transitions out of one state, and an approval kept the pass's basis
    and confidence on the suggestion it bound. The decision now reads the line under the
    lock its write takes, so the upload waits for it, then finds the line decided.
    Control: the upload after the decision."""
    a, fa = _materialised(live, category="polymer")
    _upload(live, "R", NAMED)
    aid, before = _id(live, "named PP purchase"), _row(live, "named PP purchase")
    assert (before["suggested"], before["status"]) == (fa, "needs_review")
    # An exact reference factor: the next pass binds the line to this.
    _add_factor(live, "polymer", "GB", "kg", 1.5, "Acme Chemicals GmbH")
    line, meanwhile = "2027-04-01,steel,,P purchase,5,kg,GB", []
    if racing:
        fired = _while_deciding(monkeypatch, how, lambda: meanwhile.append(
            _upload_meanwhile(live, monkeypatch, line)))
    r = _decide(live, how, aid, fa)
    assert r.status_code == 200, r.text
    if racing:
        assert fired, "the upload never started inside the decision"
        assert not meanwhile[0]["took_its_first_write"], "an upload wrote while a person decided"
        p = meanwhile[0]["join"]()
    else:
        p = _upload(live, "P", line)
    events = _events(live, aid)
    assert [e[0] for e in events] == ["suggested", _ACTION[how]], events
    assert _a_chain(events), events
    row = _row(live, "named PP purchase")
    assert (row["factor_id"], row["status"]) == (
        fa, "approved" if how == "approve" else "overridden"), row
    if how == "approve":                # the basis and confidence it was approved on
        assert (row["basis"], row["confidence"]) == (before["basis"], before["confidence"])
    assert p["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 1}, p


# --- how long the pass keeps the one writer -----------------------------------------------

@contextmanager
def _updates_of_activities(live):
    """The UPDATE activities statements the engine executes meanwhile."""
    engine, seen = live["Session"].kw["bind"], []

    def count(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE ACTIVITIES"):
            seen.append(statement)
    event.listen(engine, "before_cursor_execute", count)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", count)


def _two_kinds(live):
    """1,201 new rows, alternating two categories each with an exact factor: {description:
    (the factor its pass binds it to, the state it is read in)}."""
    steel, gb = _add_factor(live, "steel", "GB", "kg", 2.0), _row_factor(live, "electricity")
    lines = [f"2025-01-15,electricity,,e{i},10,kWh,GB" if i % 2 else
             f"2025-01-15,steel,,s{i},10,kg,GB" for i in range(1201)]
    return lines, {line.split(",")[3]: ((gb if "electricity" in line else steel), "unmapped")
                   for line in lines}


def _a_factor_for_each_category(live):
    """520 rows over 260 categories, read in two states (half suggested an industry
    average, half unmapped), then each category given its own exact factor: every row of
    a 500-row batch proposes a factor of its own."""
    k = 260
    for c in range(0, k, 2):
        _add_factor(live, f"mix{c}", "GB", "kg", 1.0, "virgin")      # coarse: suggested
    rows = [f"2025-01-15,mix{i % k},,m{i},10,kg,GB" for i in range(2 * k)]
    _upload(live, "EARLIER", *rows)
    exact = {c: _add_factor(live, f"mix{c}", "GB", "kg", 2.0 + c) for c in range(k)}
    return ["2025-02-01,electricity,,the new row,10,kWh,GB"], {
        f"m{i}": (exact[i % k], "needs_review" if (i % k) % 2 == 0 else "unmapped")
        for i in range(2 * k)}


def _row_factor(live, category):
    with live["Session"]() as db:
        return db.query(EmissionFactor.id).filter(EmissionFactor.category == category).one()[0]


@pytest.mark.parametrize("mix", ["two_kinds", "a_factor_for_each_category"])
def test_the_pass_writes_its_rows_with_a_statement_or_two_whatever_they_propose(live, mix):
    """SQLite admits one writer: from a pass's first write to its commit every other writer
    waits, and gives up at the 5 s busy timeout. The base pass flushed its writes as one
    executemany. At 50,000 rows over 1,000 factors that held the lock 1.2 s; a
    compare-and-set per row held it 3.4 s, and one per group of rows read and proposed
    alike 7 to 9.4 s, while a request to create an organisation failed at the timeout. The
    cost is per statement, not per row. So one compare-and-set is run over every row
    (executemany), 1.0 to 1.2 s, and the statements do not grow with the mix. None of
    them needs RETURNING, which SQLite has only since 3.35."""
    lines, expected = {"two_kinds": _two_kinds,
                       "a_factor_for_each_category": _a_factor_for_each_category}[mix](live)
    with _updates_of_activities(live) as updates:
        body = _upload(live, "BIG", *lines)
    changed = len(expected) + (1 if mix == "a_factor_for_each_category" else 0)
    assert body["mapping"] == {"auto": changed, "needs_review": 0, "unmapped": 0}, body
    assert len(updates) <= 2, len(updates)
    assert not any("RETURNING" in s.upper() for s in updates), updates
    with live["Session"]() as db:
        rows = {d: (f, s, b) for d, f, s, b in db.query(
            ActivityRecord.description, ActivityRecord.factor_id,
            ActivityRecord.mapping_status, ActivityRecord.mapping_basis)}
        last = {}
        for d, action, frm, frm_f, to in db.query(
                ActivityRecord.description, MappingAuditEvent.action,
                MappingAuditEvent.from_status, MappingAuditEvent.from_factor_id,
                MappingAuditEvent.to_factor_id).join(
                ActivityRecord, ActivityRecord.id == MappingAuditEvent.activity_id).order_by(
                MappingAuditEvent.id):
            last[d] = (action, frm, frm_f, to)
    for d, (factor, read_as) in expected.items():     # 2025 rows on 2024 factors (CC-04)
        assert rows[d] == (factor, "auto", "year_fallback"), (d, rows[d])
        assert last[d] == ("auto_mapped", read_as, None, factor), (d, last[d])


def test_the_pass_reads_its_rows_again_under_the_lock_it_writes_them_under(live,
                                                                            monkeypatch):
    """Written all at once, the rows are no longer told apart by what each statement
    matched: the pass reads them again to write only those still as read, and once more
    to find those it wrote (the rest found their factor withdrawn). Both reads are true
    only under the lock its writes take, held from before the first: read outside it,
    another pass could commit the same proposal in between, and the row be journalled
    twice. On SQLite the lock is the one writer. Control: the read of the rows the pass
    leaves as they are, which comes before the lock."""
    from app.services import mapping_pass
    _upload(live, "S", "2025-01-01,steel,,old steel,5,kg,GB")          # nothing fits yet
    _add_factor(live, "steel", "GB", "kg", 2.0)                         # now it does
    real, free = mapping_pass.still_as_read, []

    def looked(db, reads):
        free.append(_write_lock_free(live))
        return real(db, reads)
    monkeypatch.setattr(mapping_pass, "still_as_read", looked)
    body = _upload(live, "X", X[0])
    assert body["mapping"] == {"auto": 2, "needs_review": 0, "unmapped": 0}, body
    assert free == [True, False, False], free


# --- an erasure mid-pass ------------------------------------------------------------------

@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_a_row_redacted_mid_pass_is_mapped_all_the_same(live, monkeypatch, racing):
    """A redaction rewrites only the description, which a binding rests on nowhere, and
    the pass's write after it leaves the row as the pass and then the redaction would.
    Compared as an input, it made the pass skip a correct exact binding until the next
    upload, if one came. Control: the redaction lands first."""
    _upload(live, "S", "2025-01-01,steel,,old steel for Jane Doe,5,kg,GB")    # nothing fits
    steel = _add_factor(live, "steel", "GB", "kg", 2.0)                         # now it does
    sid = _id(live, "old steel for Jane Doe")

    def redacted():
        r = live["client"].delete(f"/activities/{sid}", headers=live["hdr"],
                                  params={"mode": "redact"})
        assert r.status_code == 200 and r.json()["action"] == "redacted", r.text

    if racing:
        with parked(monkeypatch, "old steel for Jane Doe", redacted) as fired:
            body = _upload(live, "X", X[0])
        assert fired, "the redaction never ran inside the pass"
    else:
        redacted()
        body = _upload(live, "X", X[0])
    with live["Session"]() as db:
        row = db.get(ActivityRecord, sid)
        assert "Jane Doe" not in row.description and row.redacted_at is not None
        assert (row.factor_id, row.mapping_status, row.mapping_basis) == (
            steel, "auto", "year_fallback")             # a 2025 row on the 2024 factor
    assert _events(live, sid) == [("auto_mapped", None, "unmapped", steel, "auto")]
    assert body["mapping"] == {"auto": 2, "needs_review": 0, "unmapped": 0}, body
    assert _skip_notes(body) == []


# --- on PostgreSQL, the order rows are locked in ------------------------------------------

@contextmanager
def _as_postgresql_receives_them(live, values=False):
    """The statements the app's sessions execute meanwhile, compiled for PostgreSQL [each
    with the values it binds]."""
    from sqlalchemy.dialects import postgresql
    seen = []

    def capture(state):
        compiled = state.statement.compile(dialect=postgresql.dialect())
        sql = " ".join(str(compiled).split())
        seen.append((sql, compiled.params) if values else sql)
    event.listen(live["Session"], "do_orm_execute", capture)
    try:
        yield seen
    finally:
        event.remove(live["Session"], "do_orm_execute", capture)


@pytest.mark.parametrize("on_postgresql", [True, False], ids=["postgresql", "control_sqlite"])
def test_a_pass_and_a_decision_lock_their_rows_in_id_order_on_postgresql(live, monkeypatch,
                                                                        on_postgresql):
    """PostgreSQL locks rows as each statement reaches them. Written one statement at a
    time, the rows resting on a factor first, a pass takes its rows out of id order, and two
    passes could each hold a row the other waits for. So its rows are locked in id order
    before any is written, as their UPDATE would lock them (FOR NO KEY UPDATE: a run's lines
    referencing the rows need not wait), and read again under that lock; a person's
    decision locks the lines it reads the same way. SQLite admits one writer and drops the
    clause: there the decision takes the organisation's lock. Control: the dialect the
    suite runs on."""
    from app.services import mapping_pass
    _upload(live, "R", "2025-01-01,steel,,R one,5,kg,GB", "2025-01-01,steel,,R two,5,kg,GB")
    steel, aid = _add_factor(live, "steel", "GB", "kg", 2.0), _id(live, "R one")
    if on_postgresql:
        monkeypatch.setattr(mapping_pass, "_postgresql", lambda db: True, raising=False)
    with _as_postgresql_receives_them(live) as passed:
        _upload(live, "P", "2025-02-01,steel,,P one,5,kg,GB")
    with _as_postgresql_receives_them(live) as decided:
        assert _post(live, f"/mappings/{aid}/override", factor_id=steel).status_code == 200
    held = "ORDER BY activities.id FOR NO KEY UPDATE"
    writes = [i for i, s in enumerate(passed) if s.startswith("UPDATE activities SET")]
    locks = [i for i, s in enumerate(passed)
             if s.startswith("SELECT activities.id FROM activities") and s.endswith(held)]
    rereads = [i for i, s in enumerate(passed)
               if s.startswith("SELECT activities.id, activities.factor_id, ")]
    reads = [s for s in decided if s.startswith("SELECT activities.id AS activities_id")
             and " FROM activities WHERE" in s and "AND activities.id IN (" in s]
    org_lock = [s for s in decided if s.startswith("UPDATE organisations SET name = name")]
    assert writes and reads, (passed, decided)
    if on_postgresql:
        assert locks and rereads and locks[0] < rereads[0] < writes[0], passed
        assert reads[0].endswith(held) and not org_lock, decided
    else:
        assert not locks, passed
        assert not any(s.endswith(("FOR UPDATE", "UPDATE")) for s in reads), decided
        assert org_lock, decided


@pytest.mark.parametrize("mode", ["hard", "redact"], ids=["hard_delete", "control_redaction"])
def test_a_hard_delete_waits_for_whoever_is_journalling_the_row_on_postgresql(live, mode):
    """A hard delete deletes the row's journal, then the row. On PostgreSQL a pass, or a
    person, that wrote the row and has not committed holds it: the journal DELETE missed the
    event about to be committed, the row's DELETE waited for it, then failed on the foreign
    key, a 500 (reproduced on PostgreSQL 16). The delete now locks the row first, and
    deletes the journal as committed. SQLite admits one writer and drops the clause: there
    the first DELETE waits. Control: a redaction deletes nothing and locks nothing."""
    _upload(live, "S", "2025-01-01,steel,,the row,5,kg,GB")
    aid = _id(live, "the row")
    with _as_postgresql_receives_them(live) as erased:
        r = live["client"].delete(f"/activities/{aid}", headers=live["hdr"],
                                  params={"mode": mode})
    assert r.status_code == 200, r.text
    assert r.json()["action"] == ("deleted" if mode == "hard" else "redacted"), r.text
    locks = [i for i, s in enumerate(erased) if s.startswith("SELECT activities.id ")
             and "FROM activities WHERE activities.id =" in s and s.endswith("FOR UPDATE")]
    journal = [i for i, s in enumerate(erased)
               if s.startswith("DELETE FROM mapping_audit_events")]
    if mode == "hard":
        assert locks and journal and locks[0] < journal[0], erased
    else:
        assert not locks and not journal, erased


@pytest.mark.parametrize("on_postgresql", [True, False], ids=["postgresql", "control_sqlite"])
def test_retention_locks_every_row_it_writes_in_id_order_before_it_writes(live, monkeypatch,
                                                                          on_postgresql):
    """Retention hard-deletes the rows no run froze and redacts those one did, and locked
    each as its write reached it: the delete's lock on a later row was held while the
    redaction of an earlier one, flushed at the commit, waited for a mapping pass holding
    the earlier row and waiting for the later. PostgreSQL 16 found a deadlock in 4 runs of
    4: a 500 for the retention or a 207 for the upload. Every row it writes is now locked
    first, in id order, as the pass locks its rows. SQLite admits one writer and drops the
    clause: nothing is locked first there. Control: the dialect the suite runs on."""
    from app.services import mapping_pass
    _upload(live, "D", "2025-03-01,electricity,,d line,100,kWh,GB")     # priced, then frozen
    assert _post(live, "/calculate/run").status_code == 200
    _upload(live, "H", "2025-03-02,steel,,h line,5,kg,GB")               # in no run
    d, h = _id(live, "d line"), _id(live, "h line")
    assert _post(live, "/organisations/retention", retention_days=30).status_code == 200
    if on_postgresql:
        monkeypatch.setattr(mapping_pass, "_postgresql", lambda db: True)
    with _as_postgresql_receives_them(live, values=True) as applied:
        r = _post(live, "/retention/apply", confirm="true")
    assert r.status_code == 200, r.text
    assert (r.json()["hard_deleted"], r.json()["redacted"]) == ([h], [d]), r.json()
    held = "ORDER BY activities.id FOR NO KEY UPDATE"
    locks = [(i, sorted(v for vs in p.values() for v in vs)) for i, (s, p) in enumerate(applied)
             if s.startswith("SELECT activities.id FROM activities") and s.endswith(held)]
    writes = [i for i, (s, _) in enumerate(applied)
              if s.startswith(("DELETE ", "UPDATE ")) or s.endswith(" FOR UPDATE")]
    assert writes, applied
    if on_postgresql:
        assert locks and locks[0][0] < writes[0], applied
        assert [v for _, vs in locks for v in vs] == [d, h], locks
    else:
        assert not locks, applied

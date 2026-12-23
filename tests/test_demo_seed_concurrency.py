"""POST /demo/seed while another load of the sample is still running.

`load_sample_data` writes in ONE transaction. These tests hold one request INSIDE it,
every write made and the commit not, while a second request runs: the window two clicks
of 'Load sample data' meet in (two tabs, a page changed while the seed was slow, an API
client retrying), and the one two visitors seeding at once meet in.

Each runs on SQLite, a file behind the engine the app builds, and on PostgreSQL
(tests/postgres_util.py: a database scripts.init_db built, as the container builds one).
PostgreSQL is what production runs, and there nothing makes the second request wait unless
the seed does: under READ COMMITTED its count of the organisation's activities cannot see
the first's uncommitted ones, so it wrote the sample again.
"""
import shutil
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from app.services import calc
from tests.postgres_util import (
    AtStatement, BACKENDS, InFlight, until_waiting_for_a_lock, waiting_for_a_lock)
from tests.test_demo_seed import _SEEDED, _org, migrated_db  # noqa: F401  (fixture)

_SAMPLE = {"activities": len(main_mod._DEMO_ACTIVITIES), "calculation_runs": 2,
           "reporting_periods": 2, "hourly_loads": 24, "granular_certificates": 11,
           "scope3_category_declarations": 15,
           "mapping_audit_events": len(main_mod._DEMO_ACTIVITIES)}


@pytest.fixture(params=BACKENDS)
def api(request, tmp_path):
    """The API over a database of its own, behind the engine the app builds with the
    arguments app/database.py gives that engine."""
    if request.param == "sqlite":
        path = tmp_path / "seed.db"
        shutil.copy(request.getfixturevalue("migrated_db"), path)
        engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    else:
        engine = request.getfixturevalue("seeded_postgres_engine")
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    saved = main_mod.app.dependency_overrides.get(main_mod.get_db)
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield engine
    finally:
        if saved is None:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        else:
            main_mod.app.dependency_overrides[main_mod.get_db] = saved
        engine.dispose()


def _client():
    # A 500 is an answer under test here, so it is returned rather than re-raised.
    return TestClient(main_mod.app, raise_server_exceptions=False)


def _rows(engine, org_id):
    with engine.connect() as c:
        return {t: c.execute(text(f'SELECT COUNT(*) FROM "{t}" WHERE organisation_id = :o'),
                             {"o": org_id}).scalar_one() for t in _SEEDED}


class _Interleaving:
    """Request A held inside its transaction, every write made and the commit not, and
    what request B does meanwhile.

    The seed calls `calc.compute_co2e` twice: a first pass, after it has read what the
    organisation holds and written its activities, and the final run, just before the
    commit. A runs alone first, so the second call is A's final run, and A is held as it
    returns. Every later call is B's, and B's first is the moment B has read the
    organisation: B is held there too, until A has committed.
    """

    def __init__(self, engine, monkeypatch):
        self.engine, self.mutex, self.calls = engine, threading.Lock(), 0
        self.a_held, self.release_a = threading.Event(), threading.Event()
        self.b_read, self.release_b = threading.Event(), threading.Event()
        self.b_began_writing = threading.Event()
        real = calc.compute_co2e

        def compute(*a, **kw):
            with self.mutex:
                self.calls += 1
                n = self.calls
            if n == 3:
                self.b_read.set()
                self._wait(self.release_b)
            out = real(*a, **kw)
            if n == 2:
                self.a_held.set()
                self._wait(self.release_a)
            return out
        monkeypatch.setattr(calc, "compute_co2e", compute)
        self.listeners = [(engine, "before_cursor_execute", self._sent)]
        for target, name, fn in self.listeners:
            event.listen(target, name, fn)

    @staticmethod
    def _wait(released):
        if not released.wait(60):
            raise RuntimeError("the test never released this request")

    def _sent(self, conn, cursor, statement, *_):
        # A, held in Python, sends nothing: once it is held, every statement is B's.
        if self.a_held.is_set() and statement.strip().upper() == "BEGIN IMMEDIATE":
            self.b_began_writing.set()

    def b_meanwhile(self, b, timeout=60.0):
        """What B did while A was held, and what it waited on: ('read the organisation',
        []), ('finished', []), or ('waited for A', statements), as the database shows it,
        never guessed from how long a statement has run: a statement slow for any reason
        read as a wait, and the test passed without the seed's lock. On PostgreSQL the
        server shows which of B's statements waits for a lock. SQLite admits one writer: B
        has sent BEGIN IMMEDIATE while A holds the write lock, and it cannot return before
        A commits."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.b_read.is_set():
                return "read the organisation", []
            if not b.is_alive():
                return "finished", []
            if self.engine.dialect.name == "postgresql":
                waiting = waiting_for_a_lock(self.engine)
                if waiting:
                    return "waited for A", waiting
            elif self.b_began_writing.is_set():
                return "waited for A", ["BEGIN IMMEDIATE"]
            time.sleep(0.01)
        raise AssertionError("request B neither waited, read the organisation, nor finished")

    def close(self):
        for target, name, fn in self.listeners:
            event.remove(target, name, fn)


def _in_thread(answers, key, hdr):
    t = threading.Thread(target=lambda: answers.__setitem__(
        key, _client().post("/demo/seed", headers=hdr)), daemon=True)
    t.start()
    return t


@pytest.mark.parametrize("second", ["the same organisation", "another organisation"])
def test_a_load_that_starts_while_another_is_unfinished_gets_what_it_would_after_it(
        api, monkeypatch, second):
    """The second request is answered as if it had come a moment later. For the same
    organisation: it finds the sample and adds only its two runs (the documented second
    click). For another: it gets its own whole sample.

    On PostgreSQL the same organisation's second request counted no activities (the
    first's were not yet committed), wrote the sample again, and found the hourly day the
    first had committed by then, so nothing collided: 122 activities, both answers 200.
    On SQLite a request that read before another's write could not write at all
    (a read lock cannot be raised while another connection holds the write lock), so the
    second answered 500, unless the transaction is opened as a writer and waits."""
    engine = api
    client = _client()
    a_id, a_hdr = _org(client, "Alpha")
    b_id, b_hdr = (a_id, a_hdr) if second == "the same organisation" \
        else _org(client, "Bravo")
    held = _Interleaving(engine, monkeypatch)
    answers = {}
    try:
        a = _in_thread(answers, "A", a_hdr)
        while not held.a_held.wait(0.05):
            assert a.is_alive(), f"A finished before its commit: {answers['A'].text[:300]}"
        b = _in_thread(answers, "B", b_hdr)
        meanwhile, waited_on = held.b_meanwhile(b)
        held.release_a.set()
        a.join(60)
        held.release_b.set()
        b.join(60)
    finally:
        held.release_a.set()
        held.release_b.set()
        held.close()
    assert not a.is_alive() and not b.is_alive()
    seen = f"while A was held, B {meanwhile} {waited_on}"
    # What made B answer as if it came later: on SQLite, its writer's BEGIN, whatever the
    # organisation; on PostgreSQL, its organisation's row lock, which another
    # organisation's load does not wait for. Either strength that makes one load wait for
    # another: FOR UPDATE, which holds off the organisation's own inserts too, or FOR NO
    # KEY UPDATE. A weaker one (FOR SHARE, FOR KEY SHARE) lets B through.
    if engine.dialect.name == "sqlite":
        assert (meanwhile, waited_on) == ("waited for A", ["BEGIN IMMEDIATE"]), seen
    elif second == "the same organisation":
        assert meanwhile == "waited for A" and waited_on and all(
            q.startswith("SELECT ORGANISATIONS.ID ")
            and q.endswith((" FOR UPDATE", " FOR NO KEY UPDATE")) for q in waited_on), seen
    else:
        assert meanwhile == "read the organisation", seen
    assert [answers["A"].status_code, answers["B"].status_code] == [200, 200], (
        seen, answers["A"].text[:300], answers["B"].text[:300])
    if second == "the same organisation":
        second_click = answers["B"].json()
        assert (second_click["seeded_activities"],
                second_click["already_had_activities"]) == (0, True), seen
        assert _rows(engine, a_id) == dict(_SAMPLE, calculation_runs=4), seen
    else:
        assert _rows(engine, a_id) == _SAMPLE, seen
        assert _rows(engine, b_id) == _SAMPLE, seen


@pytest.mark.parametrize("api", ["sqlite"], indirect=True)
def test_the_seed_locks_its_organisation_before_reading_what_it_holds(api):
    """The case above needs a PostgreSQL server for the lock to matter (CI runs one;
    elsewhere it may be skipped). This one runs on SQLite and reads what the seed actually
    asked the database, compiled for PostgreSQL by SQLAlchemy's own dialect: before its
    first read of the organisation's activities, it locked the organisation's row."""
    from sqlalchemy.dialects import postgresql
    engine = api
    _id, hdr = _org(_client(), "Alpha")
    asked = []

    def record(conn, clause, *_):
        asked.append(clause)
    event.listen(engine, "before_execute", record)
    try:
        assert _client().post("/demo/seed", headers=hdr).status_code == 200
    finally:
        event.remove(engine, "before_execute", record)

    said = []          # up to its first read of the activities, as PostgreSQL gets it
    for clause in asked:
        said.append(" ".join((clause if isinstance(clause, str) else str(
            clause.compile(dialect=postgresql.dialect()))).split()))
        if "FROM activities " in said[-1]:
            break
    assert "FROM activities " in said[-1], said
    assert any("FROM organisations WHERE organisations.id = " in s
               and s.endswith(" FOR NO KEY UPDATE") for s in said[:-1]), said


def test_a_run_computed_again_for_a_withdrawn_figure_keeps_the_sample_it_prices(
        api, monkeypatch):
    """The seed computes through POST /calculate/run's wrapper, pact_withdrawal.
    compute_current, which discards a run that priced a PACT figure withdrawn while it
    computed, by a rollback to the last savepoint, and computes it again. Inside the seed's
    one transaction that savepoint must open after the sample is written: one opened
    before it made the retry discard the sample too, and the seed answered 200 with
    seeded_activities the sample's size over runs that priced none of it, the
    organisation left without the activities it was told were loaded. On PostgreSQL too,
    where `one_transaction`'s savepoints nest inside the psycopg2 transaction."""
    from app.services import pact_withdrawal
    engine = api
    org_id, hdr = _org(_client(), "Alpha")
    real, met = pact_withdrawal._withdrawn_lines, []

    def once(db, organisation_id, run_ids):
        if not met:                     # the first run's last look meets a withdrawal
            met.append(run_ids)
            return [{"factor_id": None, "pf_id": "a-footprint", "reason": "withdrawn"}]
        return real(db, organisation_id, run_ids)
    monkeypatch.setattr(pact_withdrawal, "_withdrawn_lines", once)
    r = _client().post("/demo/seed", headers=hdr)
    assert met, "the first run's last look never looked"
    assert r.status_code == 200, r.text
    assert r.json()["seeded_activities"] == _SAMPLE["activities"]
    assert _rows(engine, org_id) == _SAMPLE
    assert r.json()["total_co2e_kg"] > 0


@pytest.mark.parametrize("api", ["postgresql"], indirect=True)
def test_two_organisations_loading_at_once_each_get_their_sample_over_one_grid_day(api):
    """Two organisations load the sample into a fresh database at once, and on PostgreSQL
    nothing orders them: each seed locks its own organisation's row only. Both read the
    demo day's grid hours (reference data every organisation shares) as missing, and the
    second's insert waits for the first's uncommitted rows, as a unique index waits for the
    transaction that holds a key, then collides once the first commits. The savepoint
    undoes that insert alone, the hours are read again and found, and the second's sample
    loads whole. Without the savepoint PostgreSQL aborts the whole transaction at the
    collision, and the second answered 500 naming the hourly step, with nothing loaded.
    SQLite cannot meet this race: `one_transaction` opens with BEGIN IMMEDIATE, so the
    second seed waits for the first before its first statement."""
    engine, grid = api, "INSERT INTO HOURLY_GRID_INTENSITIES"
    client = _client()
    a_id, a_hdr = _org(client, "Alpha")
    b_id, b_hdr = _org(client, "Bravo")
    with AtStatement(engine, grid, hold=True) as a_wrote:
        a = InFlight(lambda: _client().post("/demo/seed", headers=a_hdr))
        assert a_wrote.reached.wait(60), f"Alpha's seed never wrote the grid day: {a!r}"
        b = InFlight(lambda: _client().post("/demo/seed", headers=b_hdr))
        waited = until_waiting_for_a_lock(engine, lambda: not b.is_alive())
        a_wrote.release()
        a, b = a.answered(), b.answered()
    assert [a.status_code, b.status_code] == [200, 200], (a.text[:300], b.text[:300])
    assert waited and all(q.startswith(grid) for q in waited), waited
    assert _rows(engine, a_id) == _SAMPLE
    assert _rows(engine, b_id) == _SAMPLE
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM hourly_grid_intensities")).scalar_one() == 24

"""POST /demo/seed while another load of the sample, or a write of the organisation's
own data, is still running.

`load_sample_data` writes in ONE transaction. These tests hold one request INSIDE it,
every write made and the commit not, while a second request runs: the window two clicks
of 'Load sample data' meet in (two tabs, a page changed while the seed was slow, an API
client retrying), and the one two visitors seeding at once meet in. And the window in
which the organisation's own data is written while the sample loads.

They run on SQLite, a file behind the engine the app builds, and on PostgreSQL when
TEST_POSTGRES_URL names a server whose user may create databases. PostgreSQL is what
production runs, and there nothing makes the second request wait unless the seed does:
under READ COMMITTED its count of the organisation's activities cannot see the first's
uncommitted ones, so it wrote the sample again.
"""
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from app.services import calc
from tests.test_demo_seed import ROOT, _SEEDED, _org, migrated_db  # noqa: F401  (fixture)

_PG = os.environ.get("TEST_POSTGRES_URL")
_SAMPLE = {"activities": len(main_mod._DEMO_ACTIVITIES), "calculation_runs": 2,
           "reporting_periods": 2, "hourly_loads": 24, "granular_certificates": 11,
           "scope3_category_declarations": 15,
           "mapping_audit_events": len(main_mod._DEMO_ACTIVITIES)}


def _pg_url(database):
    return make_url(_PG).set(database=database).render_as_string(hide_password=False)


def _pg_admin(sql):
    engine = _make_engine(_PG, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as c:
            c.execute(text(sql))
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def pg_template():
    """A database scripts.init_db built on the server, as the container builds one."""
    if not _PG:
        pytest.skip("TEST_POSTGRES_URL names no PostgreSQL server")
    name = f"demo_seed_tmpl_{uuid.uuid4().hex[:8]}"
    _pg_admin(f'CREATE DATABASE "{name}"')
    try:
        run = subprocess.run([sys.executable, "-m", "scripts.init_db"], cwd=ROOT,
                             env={**os.environ, "DATABASE_URL": _pg_url(name)},
                             capture_output=True, text=True, timeout=300)
        assert run.returncode == 0, run.stderr[-3000:]
        yield name
    finally:
        _pg_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(params=["sqlite", "postgresql"])
def api(request, tmp_path):
    """The API over a database of its own, behind the engine the app builds with the
    arguments app/database.py gives that engine."""
    dropped = None
    if request.param == "sqlite":
        path = tmp_path / "seed.db"
        shutil.copy(request.getfixturevalue("migrated_db"), path)
        url, kwargs = f"sqlite:///{path}", {"connect_args": {"check_same_thread": False}}
    else:
        dropped = f"demo_seed_{uuid.uuid4().hex[:8]}"
        _pg_admin(f'CREATE DATABASE "{dropped}" TEMPLATE '
                  f'"{request.getfixturevalue("pg_template")}"')
        url, kwargs = _pg_url(dropped), {"pool_pre_ping": True}
    engine = _make_engine(url, **kwargs)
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
        if dropped:
            _pg_admin(f'DROP DATABASE IF EXISTS "{dropped}" WITH (FORCE)')


def _client():
    # A 500 is an answer under test here, so it is returned rather than re-raised.
    return TestClient(main_mod.app, raise_server_exceptions=False)


def _rows(engine, org_id):
    with engine.connect() as c:
        return {t: c.execute(text(f'SELECT COUNT(*) FROM "{t}" WHERE organisation_id = :o'),
                             {"o": org_id}).scalar_one() for t in _SEEDED}


class _Statements:
    """The statements in flight on `engine`, by connection: a request waiting for a lock
    is one whose statement has not returned."""

    def __init__(self, engine):
        self.mutex, self.in_flight = threading.Lock(), {}
        self.listeners = [(engine, "before_cursor_execute", self._started),
                          (engine, "after_cursor_execute", self._returned),
                          (engine, "handle_error", self._failed)]
        for target, name, fn in self.listeners:
            event.listen(target, name, fn)

    def _started(self, conn, *_):
        with self.mutex:
            self.in_flight[conn] = time.monotonic()

    def _returned(self, conn, *_):
        with self.mutex:
            self.in_flight.pop(conn, None)

    def _failed(self, ctx):
        with self.mutex:
            self.in_flight.pop(ctx.connection, None)

    def waiting(self, blocked):
        """Whether a statement has not returned for `blocked` seconds."""
        with self.mutex:
            started = list(self.in_flight.values())
        return any(time.monotonic() - t > blocked for t in started)

    def close(self):
        for target, name, fn in self.listeners:
            event.remove(target, name, fn)


class _Interleaving(_Statements):
    """Request A held inside its transaction, every write made and the commit not, and
    what request B does meanwhile.

    The seed calls `calc.compute_co2e` twice: a first pass, after it has read what the
    organisation holds and written its activities, and the final run, just before the
    commit. A runs alone first, so the second call is A's final run, and A is held as it
    returns. Every later call is B's, and B's first is the moment B has read the
    organisation: B is held there too, until A has committed.
    """

    def __init__(self, engine, monkeypatch):
        super().__init__(engine)
        self.calls = 0
        self.a_held, self.release_a = threading.Event(), threading.Event()
        self.b_read, self.release_b = threading.Event(), threading.Event()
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

    @staticmethod
    def _wait(released):
        if not released.wait(60):
            raise RuntimeError("the test never released this request")

    def b_meanwhile(self, b, blocked=1.0, timeout=60.0):
        """What B did while A was held: 'read the organisation', 'finished', or 'waited'
        (a statement has not returned for `blocked` seconds while A, held in Python, runs
        none: B is waiting for A's transaction)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.b_read.is_set():
                return "read the organisation"
            if not b.is_alive():
                return "finished"
            if self.waiting(blocked):
                return "waited"
            time.sleep(0.01)
        raise AssertionError("request B neither waited, read the organisation, nor finished")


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
        meanwhile = held.b_meanwhile(b)
        held.release_a.set()
        a.join(60)
        held.release_b.set()
        b.join(60)
    finally:
        held.release_a.set()
        held.release_b.set()
        held.close()
    assert not a.is_alive() and not b.is_alive()
    seen = f"while A was held, B {meanwhile}"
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
    """The suite CI runs has no PostgreSQL server, so the cases here that need the lock
    are skipped there. This one runs on SQLite and reads what the seed actually asked the
    database, compiled for PostgreSQL by SQLAlchemy's own dialect: before its first read
    of the organisation's activities, it locked the organisation's row FOR UPDATE. FOR NO
    KEY UPDATE let another request write a row of the organisation's own while the
    sample loaded (test_own_data_written_while_the_sample_loads_lands_after_it)."""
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
               and s.endswith(" FOR UPDATE") for s in said[:-1]), said


@pytest.mark.parametrize("api", ["sqlite"], indirect=True)
def test_a_run_computed_again_for_a_withdrawn_figure_keeps_the_sample_it_prices(
        api, monkeypatch):
    """The seed computes through POST /calculate/run's wrapper, pact_withdrawal.
    compute_current, which discards a run that priced a PACT figure withdrawn while it
    computed, by a rollback to the last savepoint, and computes it again. Inside the seed's
    one transaction that savepoint must open after the sample is written: one opened
    before it made the retry discard the sample too, and the seed answered 200 with
    seeded_activities the sample's size over runs that priced none of it, the
    organisation left without the activities it was told were loaded."""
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


# --- the organisation's own data, written while the sample loads ----------------------------

def _own_nature_site(c, hdr, _org_id=None):
    return c.post("/nature/sites", headers=hdr, params={"name": "Wetland"})


def _own_writes():
    from tests.test_demo_seed_own_data import _own_certificate, _own_load, _own_period
    return {"a certificate": (_own_certificate, "granular_certificates", 1),
            "a reporting period": (_own_period, "reporting_periods", 1),
            "an hourly load": (_own_load, "hourly_loads", 24),
            "a nature site": (_own_nature_site, "nature_sites", 1)}


@pytest.mark.parametrize("api", ["postgresql"], indirect=True)
@pytest.mark.parametrize("kind", ["a certificate", "a reporting period", "an hourly load",
                                  "a nature site"])
def test_own_data_written_while_the_sample_loads_lands_after_it(api, monkeypatch, kind):
    """The seed looks at what the organisation holds, then writes the sample: between
    the two, on PostgreSQL, another request of the organisation's own wrote a
    certificate, a period, an hourly load or a nature site and committed while the seed
    was still loading. The seed's lock, FOR NO KEY UPDATE, left free the FOR KEY SHARE
    lock that every insert referencing the organisation takes. The sample was loaded
    beside the organisation's own data under a 200, and after an hourly load the
    seed skipped the sample's day, its answer shaped by data that was not the sample's.

    Now the write waits for the seed to commit, then lands after the sample, as a write
    made a moment later would, and the next load of the sample is refused for it."""
    from app.services import demo_sample
    write, table, written = _own_writes()[kind]
    engine = api
    org_id, hdr = _org(_client(), "Alpha")
    looked, release = threading.Event(), threading.Event()
    real = demo_sample.refusal

    def look_then_hold(db, organisation_id):
        out = real(db, organisation_id)
        looked.set()
        if not release.wait(60):
            raise RuntimeError("the test never released the seed")
        return out
    monkeypatch.setattr(demo_sample, "refusal", look_then_hold)
    statements, answers = _Statements(engine), {}
    try:
        a = _in_thread(answers, "A", hdr)
        assert looked.wait(60), "the seed never looked at what the organisation holds"
        b = threading.Thread(target=lambda: answers.__setitem__(
            "B", write(_client(), hdr, org_id)), daemon=True)
        b.start()
        end, meanwhile = time.monotonic() + 60, None
        while meanwhile is None and time.monotonic() < end:
            meanwhile = "finished" if not b.is_alive() else \
                "waited" if statements.waiting(1.0) else None
            time.sleep(0.01)
        release.set()
        a.join(60)
        b.join(60)
    finally:
        release.set()
        statements.close()
    assert not a.is_alive() and not b.is_alive()
    assert meanwhile == "waited", (
        f"while the seed was loading, the organisation's own write {meanwhile}")
    assert answers["A"].status_code == 200, answers["A"].text[:300]
    assert answers["A"].json()["also_seeded"]["hourly_scope2"]["seeded"] is True
    assert answers["B"].status_code == 200, answers["B"].text[:300]
    expected = dict(_SAMPLE)
    if table in expected:
        expected[table] += written
    assert _rows(engine, org_id) == expected
    again = _client().post("/demo/seed", headers=hdr)
    assert again.status_code == 409, again.text[:300]
    assert again.json()["error"]["context"]["own_data"] == {table: written}


def test_every_table_the_seed_reads_for_own_data_references_the_organisation():
    """The seed's FOR UPDATE holds off a write of the organisation's own only through the
    key-share lock its foreign key takes: a table counted as own data without one would
    be written while the sample loads. alembic check keeps the migrations to the models."""
    from app.models import Base
    from app.services.demo_sample import _NOT_DATA
    from app.services.lifecycle import MIXED_TENANCY, TENANT_DIRECT
    counted = [t for t in TENANT_DIRECT if t not in _NOT_DATA] + list(MIXED_TENANCY)
    assert len(counted) > 20, counted
    unreferenced = [t for t in counted if "organisations.id" not in {
        fk.target_fullname for fk in Base.metadata.tables[t].c.organisation_id.foreign_keys}]
    assert unreferenced == []

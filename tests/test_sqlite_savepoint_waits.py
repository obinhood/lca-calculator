"""A write whose transaction a savepoint opens waits for another writer, as every write does.

`database.savepoint` opened the transaction with a deferred BEGIN, which takes no lock:
the first read under it takes a reader's lock, and the first write must upgrade it. While
another connection holds the write lock, SQLite refuses that upgrade at once rather than
wait (waiting could deadlock two readers that both want to write), so the request failed
with "database is locked" (a 500), where every other write waits the busy timeout for
the lock.

A Green Button re-import with register_meters=true meets it: its hours are stored as they
are, so it writes no load, and its first write is a point's registration under a
savepoint, after reading the register. Reproduced on 9671389 by execution: 500 at once
while another connection held the lock for a second. The savepoint now opens the
transaction IMMEDIATE, which waits for the lock before it reads, as
`database.one_transaction` does.

On the app's own engine (database._make_engine, SessionLocal's settings), over a SQLite
FILE: the tests' in-memory StaticPool has one connection and no second writer.
"""
import sqlite3
import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy import text

from app import main as main_mod
from tests.green_button_util import URL, feed
from tests.test_green_button_meter_register import _day
from tests.test_hourly_meter_register_race import POINT, _app_engine_api

HOLD = 1.0      # seconds another connection holds the write lock: well inside the timeout


def _another_writer_holds_the_lock(path, seconds=HOLD):
    """Another connection takes the write lock and commits `seconds` later. Returns once
    it holds the lock, with the thread and the time it committed."""
    held, committed = threading.Event(), []

    def run():
        c = sqlite3.connect(path, timeout=10)
        c.execute("BEGIN IMMEDIATE")
        held.set()
        time.sleep(seconds)
        c.commit()
        committed.append(time.monotonic())
        c.close()
    t = threading.Thread(target=run)
    t.start()
    assert held.wait(5), "the other writer never took the lock"
    return t, committed


def _import(hdr, raw, **params):
    # A 500 is an answer under test here, so it is returned rather than re-raised.
    return TestClient(main_mod.app, raise_server_exceptions=False).post(
        URL, headers=hdr, params={"grid_region": "GB", **params},
        files={"file": ("gb.xml", raw, "application/atom+xml")})


def _live_points(engine):
    with engine.connect() as c:
        return [r[0] for r in c.execute(text(
            "SELECT metering_point FROM hourly_meters WHERE withdrawn_at IS NULL"))]


def test_a_reimport_that_registers_its_point_waits_for_another_writer(tmp_path):
    try:
        _client, hdr, engine = _app_engine_api(tmp_path)
        raw = feed(_day("UPA"))
        assert _import(hdr, raw).status_code == 200          # the hours, stored once
        t, committed = _another_writer_holds_the_lock(tmp_path / "app.db")
        r = _import(hdr, raw, register_meters="true")
        answered = time.monotonic()
        t.join()
        assert r.status_code == 200, r.text
        assert committed and answered >= committed[0], "it did not wait for the lock"
        assert r.json()["meter_register"]["registered_by_this_import"] == [POINT + "UPA"]
        assert _live_points(engine) == [POINT + "UPA"]
    finally:
        main_mod.app.dependency_overrides.clear()


def test_an_import_whose_first_write_is_its_load_waited_already(tmp_path):
    """The control: the same lock held while an import of NEW hours runs. The first
    statement of its transaction is a load row's INSERT (flushed as the savepoint opens),
    which asks for the write lock holding no lock at all, so it waited the busy timeout on
    main too, and it registers its point after."""
    try:
        _client, hdr, engine = _app_engine_api(tmp_path)
        t, committed = _another_writer_holds_the_lock(tmp_path / "app.db")
        r = _import(hdr, feed(_day("UPA")), register_meters="true")
        answered = time.monotonic()
        t.join()
        assert r.status_code == 200, r.text
        assert committed and answered >= committed[0], "it did not wait for the lock"
        assert _live_points(engine) == [POINT + "UPA"]
    finally:
        main_mod.app.dependency_overrides.clear()

"""Two uploads of one meter's hours at once, on PostgreSQL as production runs them.

The hours an upload's look found absent are inserted together (hourly_load_store.
insert_new_rows), and the database refuses one it holds already
(uq_hourly_load_point_hour_no_entity). Reproduced on 0ecb8f7, through the API:

  * ONE LOCK PER REFUSED HOUR. A refused bulk insert fell back to one savepoint per row,
    and a savepoint rolled back is never released, so on PostgreSQL each next one nested
    inside it: 300 hours another upload stored meanwhile left the request holding 301
    transaction locks. A 17,520-hour file answered 500 at its 12,881st savepoint ("out of
    shared memory"), and other sessions of the cluster failed beside it.
  * DEADLOCK. Each upload inserted its hours in file order, a thousand to a statement.
    Two uploads of the same 2,400 hours, one in the reverse order, each held what the
    other's next statement needed: PostgreSQL broke the deadlock by failing one, a 500.

Now the hours are inserted in one order, the meter's and the hour's, every upload alike,
by a statement that skips an hour the database holds already, so a refused hour is read
from what the statement returns, with no savepoint at all.

The first test forces the window by storing the hours from inside it; the second holds
each upload after its first statement until the other has made its own. Each runs on
SQLite too, where one writer at a time holds the database: there they are controls.

The same nesting held a lock per point in a Green Button import's registration of its
meters (database.savepoint, one per point): 60 points another request registered while
the import ran, each refused under its savepoint, then 40 it registered, left it holding
61 transaction locks. A savepoint is now released whatever happens under it.
"""
import io
import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, text

import app.services.green_button_import as gbi
import app.services.green_button_register as gbr
import app.services.hourly_load_store as hls
from app.services.calc import _utcnow_iso
from app.services.hourly_meter_register import add
from tests.green_button_util import URL, feed
from tests.test_green_button_meter_register import _day
from tests.test_hourly_load_uniqueness import api  # noqa: F401  (fixture)

T0 = datetime(2027, 1, 1)


def _hours(n):
    return [(T0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S") for i in range(n)]


def _csv(client, hdr, hours, name, kwh=5.0, point="A"):
    body = "\n".join(["hour_start,kwh,grid_region,metering_point"]
                     + [f"{h},{kwh},GB,{point}" for h in hours]).encode()
    return client.post("/hourly/loads", headers=hdr,
                       files={"file": (name, io.BytesIO(body), "text/csv")})


def _held(env):
    with env["engine"].connect() as c:
        return [tuple(r) for r in c.execute(text(
            "SELECT hour_start, COUNT(*), MIN(source_file) FROM hourly_loads "
            "GROUP BY hour_start ORDER BY hour_start"))]


def _locks(db):
    return db.execute(text("SELECT COUNT(*) FROM pg_locks WHERE pid = pg_backend_pid() "
                           "AND locktype = 'transactionid'")).scalar()


def test_hours_another_upload_stored_meanwhile_take_no_lock_each(api, monkeypatch):
    """300 hours of one file, every one stored by another upload after this one looked:
    each is reported already stored, and on PostgreSQL the request holds a bounded
    number of transaction locks for them, not one per hour."""
    hours, seen = _hours(300), {}
    real = hls.insert_new_rows

    def insert(db, rows):
        if seen:                              # the other upload's own insert
            return real(db, rows)
        seen["looked"] = len(rows)
        with api["Session"]() as other:       # stores every hour, after this one looked
            out = hls.store_csv_rows(other, api["org_id"],
                                     [(i, h, 7.0, "GB", "A") for i, h in enumerate(hours)],
                                     "other.csv")
            assert out["accepted"] == 300, out
            other.commit()
        refused = real(db, rows)
        if db.get_bind().dialect.name == "postgresql":
            seen["locks"] = _locks(db)
        return refused
    monkeypatch.setattr(hls, "insert_new_rows", insert)

    r = _csv(api["client"], api["hdr"], hours, "l.csv")
    assert seen.get("looked") == 300, "the other upload did not run inside the window"
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["accepted"], body["rejected"]) == (0, 300), body
    assert all("another upload stored it while this one ran" in x["reason"]
               for x in body["rejections"])
    assert _held(api) == [(h, 1, "other.csv") for h in hours]
    if "locks" in seen:
        assert seen["locks"] <= 2, f"{seen['locks']} transaction locks for 300 hours"


def test_two_uploads_of_one_meter_in_opposite_orders_both_answer(api):
    """2,000 hours, one file ascending and the other descending, posted together, each
    held after its first insert statement until the other has made its first. Both
    answer 200, and every hour is stored once."""
    hours = _hours(2000)
    gate, firsts, held = threading.Barrier(2, timeout=3), set(), set()

    def _insert(conn, statement):
        return (statement.lstrip().upper().startswith("INSERT INTO HOURLY_LOADS"),
                id(conn.connection.dbapi_connection))

    def started(conn, cursor, statement, parameters, context, executemany):
        insert, key = _insert(conn, statement)
        if insert:
            firsts.add(key)

    def hold(conn, cursor, statement, parameters, context, executemany):
        insert, key = _insert(conn, statement)
        if not insert or key in held:
            return
        held.add(key)
        try:
            gate.wait()       # each upload made its first statement before either goes on
        except threading.BrokenBarrierError:
            pass              # the other is waiting for this one's hours: go on
    event.listen(api["engine"], "before_cursor_execute", started)
    event.listen(api["engine"], "after_cursor_execute", hold)

    answers = [None, None]

    def upload(i):
        from fastapi.testclient import TestClient
        from app import main as main_mod
        client = TestClient(main_mod.app, raise_server_exceptions=False)
        answers[i] = _csv(client, api["hdr"], hours if i == 0 else hours[::-1], f"{i}.csv")
    try:
        threads = [threading.Thread(target=upload, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
    finally:
        event.remove(api["engine"], "before_cursor_execute", started)
        event.remove(api["engine"], "after_cursor_execute", hold)
    assert len(firsts) == 2, "the two uploads did not both insert"
    assert [a.status_code for a in answers] == [200, 200], [a.text[:300] for a in answers]
    stored = [a.json() for a in answers]
    assert sorted(s["accepted"] for s in stored) == [0, 2000], stored
    assert sum(s["rejected"] for s in stored) == 2000
    held = _held(api)
    assert len(held) == 2000 and {n for _, n, _ in held} == {1}


@pytest.mark.parametrize("api", ["postgresql"], indirect=True)   # SQLite: one writer
def test_meters_registered_meanwhile_take_no_lock_each(api, monkeypatch):
    """A file of 100 usage points imported with register_meters: 60 of the points are
    registered by another request after the import read the register, so each is refused
    under its savepoint, and the import registers the other 40."""
    raw, seen = feed(*[_day(f"UP{i:03d}", hours=1) for i in range(100)]), {}
    real_start, real_after = gbr._refuse_a_start_after_the_load, gbi.after_import

    def start(todo, hours, active_from):
        with api["Session"]() as other:
            for p in todo[:60]:
                add(other, api["org_id"], metering_point=p, entity_id=None, label=None,
                    active_from=None, active_to=None, reason="registered meanwhile",
                    actor="test", actor_user_id=None, now=_utcnow_iso())
            other.commit()
        seen["todo"] = len(todo)
        return real_start(todo, hours, active_from)

    def after(db, *a, **k):
        out = real_after(db, *a, **k)
        seen["locks"] = _locks(db)
        return out
    monkeypatch.setattr(gbr, "_refuse_a_start_after_the_load", start)
    monkeypatch.setattr(gbi, "after_import", after)
    r = api["client"].post(URL, headers=api["hdr"],
                           params={"grid_region": "GB", "register_meters": "true"},
                           files={"file": ("gb.xml", raw, "application/atom+xml")})
    assert seen.get("todo") == 100, "the other request did not run inside the window"
    assert r.status_code == 200, r.text
    assert len(r.json()["meter_register"]["registered_by_this_import"]) == 40
    assert seen["locks"] <= 2, f"{seen['locks']} transaction locks for 60 refused points"

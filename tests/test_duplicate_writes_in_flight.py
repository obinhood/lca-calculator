"""Two identical writes in flight at once store one thing, and the other is told so.

Every handler now runs in the threadpool (tests/test_handlers_off_event_loop.py), so two
requests overlap on ONE worker as they always could on two. The upload looked for a row
and then inserted one, and nothing made the pair one step. Reproduced on a live
single-worker server after the handlers left the event loop:

  * POST /activities/upload_csv, one file twice: 200 and 200 and every row stored twice,
    where the route promises "The same file uploaded twice is refused (409)".

Each race is made deterministic by PARKING one request at a known point on an event the
test holds while the other runs, so no outcome depends on how fast anything is. The
server is the real app on a real uvicorn, over a SQLite FILE behind the app's own engine
factory, so each request has its own connection and transaction, as in production. The
tests' usual StaticPool shares ONE connection between sessions: two requests in flight
there share one transaction, and no race can be shown.
"""
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import app.database as database
import app.services.attribution as attribution
from app import main as main_mod
from app.database import Base, _make_engine

CSV = (b"date,category,subcategory,description,quantity,unit,geo\n"
       b"2025-01-15,electricity,,Head office,1000,kWh,GB\n"
       b"2025-02-15,electricity,,Head office,900,kWh,GB\n")


@pytest.fixture
def server(tmp_path):
    engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                          # A request waiting for SQLite's write lock waits out the busy
                          # timeout. 60 s, so that only a lock never released can end it.
                          connect_args={"check_same_thread": False, "timeout": 60})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)  # SessionLocal's

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))           # bound before uvicorn starts: no port race
    srv = uvicorn.Server(uvicorn.Config(main_mod.app, lifespan="off",
                                        log_config=None, log_level="warning"))
    thread = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not srv.started:
            assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        key = httpx.post(base + "/organisations", params={"name": "In flight"},
                         timeout=60).json()["api_key"]
        yield SimpleNamespace(base=base, headers={"X-API-Key": key}, engine=engine)
    finally:
        srv.should_exit = True
        thread.join(30)
        sock.close()
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


class _InFlight(threading.Thread):
    """One request on its own thread: `.response` once it is answered."""

    def __init__(self, send):
        super().__init__(daemon=True)
        self.send, self.response, self.error = send, None, None
        self.start()

    def run(self):
        try:
            self.response = self.send()
        except Exception as exc:          # reported by the assertions
            self.error = repr(exc)

    def __repr__(self):
        r = self.response
        return self.error or (f"{r.status_code} {r.text[:300]}" if r else "unanswered")


def _park_first_call(monkeypatch, module, name):
    """The FIRST call of `module.name` waits on an event the test holds; later calls run
    as they would. Returns (entered, release)."""
    real, calls = getattr(module, name), []
    entered, release = threading.Event(), threading.Event()

    def parked(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            release.wait(120)
        return real(*args, **kwargs)
    monkeypatch.setattr(module, name, parked)
    return entered, release


def _count(server, table):
    with server.engine.connect() as c:
        return c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()


def _upload(server):
    return httpx.post(server.base + "/activities/upload_csv", headers=server.headers,
                      files={"file": ("same.csv", CSV, "text/csv")}, timeout=120)


def _statuses(*requests):
    return sorted(r.response.status_code if r.response is not None else None
                  for r in requests)


# --- POST /activities/upload_csv ---------------------------------------------------------

def test_the_same_file_uploaded_while_the_first_is_being_stored_is_refused(server,
                                                                          monkeypatch):
    """The first upload is parked just after its duplicate check passed (in
    `actor_fields`, called before anything is stored); the same file is then uploaded
    again and runs to the end. Released, the first stored the file a second time: 200
    and 200, four rows for a two-row file."""
    entered, release = _park_first_call(monkeypatch, attribution, "actor_fields")
    first = _InFlight(lambda: _upload(server))
    second = None
    try:
        assert entered.wait(30), f"the first upload never passed its check: {first!r}"
        second = _InFlight(lambda: _upload(server))
        second.join(30)
    finally:
        release.set()
        first.join(120)
        if second is not None:
            second.join(120)
    assert _statuses(first, second) == [200, 409], (first, second)
    refused = first if first.response.status_code == 409 else second
    assert refused.response.json()["detail"] == \
        "this exact file was already uploaded for this organisation"
    assert _count(server, "activities") == 2          # the file's two rows, once


def test_the_same_file_waits_for_the_upload_storing_it_and_is_then_refused(server,
                                                                          monkeypatch):
    """The first upload is parked HOLDING the organisation's lock, before its check and
    insert. The same file sent again reaches the lock and must wait there: answered while
    the first holds it, it had checked before the first stored anything. Released, the
    first stores the file and the second, checking after it, is refused."""
    real = getattr(database, "lock_organisation", None)
    holding, release, second_waits = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def lock(db, organisation_id):
        calls.append(organisation_id)
        if len(calls) == 1:
            real(db, organisation_id)
            holding.set()
            release.wait(120)
        else:
            second_waits.set()
            real(db, organisation_id)
    monkeypatch.setattr(database, "lock_organisation", lock, raising=False)
    first = _InFlight(lambda: _upload(server))
    second = None
    try:
        assert holding.wait(30), f"the upload never took the organisation's lock: {first!r}"
        second = _InFlight(lambda: _upload(server))
        assert second_waits.wait(30), f"the second upload never reached the lock: {second!r}"
        second.join(2)
        assert second.is_alive(), (
            f"the second upload was answered while the first held the lock: {second!r}")
    finally:
        release.set()
        first.join(120)
        if second is not None:
            second.join(120)
    assert _statuses(first, second) == [200, 409], (first, second)
    assert first.response.status_code == 200          # the one holding the lock stored it
    assert _count(server, "activities") == 2

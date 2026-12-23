"""No request handler runs its work on the event loop.

Starlette runs a plain `def` endpoint in a worker thread. An `async def` one runs ON the
event loop, so any synchronous work inside it — the SQLAlchemy Session, pandas, a JSON
parse, a key derivation — holds up every other request on that worker until it ends.
`POST /activities/upload_csv` was one: a 40,000-row upload (28 s) left an unrelated
`GET /sectors` waiting 27.5 s behind it (review of PR #153, reproduced on a single
uvicorn worker). Nine more did the same: seven with the Session, two by parsing and
validating a document on the loop.

Every handler is now a plain `def`. A body a handler needs is read by an async
DEPENDENCY that only awaits the request (`_request_body`, `_request_form`); FastAPI
awaits those, then runs the handler in the threadpool. The first two tests pin that
structurally; the third shows it on a live server.
"""
import asyncio
import inspect
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import Request
from fastapi.routing import APIRoute
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base

# Async dependencies allowed to run on the loop: each only awaits the request it is
# given. Adding one here is a decision a reviewer should see.
AWAIT_ONLY_DEPENDENCIES = {"_request_body", "_request_form"}


def _routes():
    return [r for r in main_mod.app.routes if isinstance(r, APIRoute)]


def _dependency_calls(dependant):
    for d in dependant.dependencies:
        yield d.call
        yield from _dependency_calls(d)


def test_no_route_handler_is_a_coroutine():
    """FastAPI decides with `asyncio.iscoroutinefunction(endpoint)`: True means the
    handler runs on the event loop."""
    on_loop = sorted(f"{'/'.join(sorted(r.methods))} {r.path} ({r.endpoint.__name__})"
                     for r in _routes() if asyncio.iscoroutinefunction(r.endpoint))
    assert on_loop == [], "handlers that run on the event loop:\n" + "\n".join(on_loop)


def test_async_dependencies_only_await_the_request():
    """An async dependency runs on the loop too, so only the pinned await-only ones may
    exist, and each takes the Request and nothing else — no Session can reach it."""
    found = {}
    for r in _routes():
        for call in _dependency_calls(r.dependant):
            if asyncio.iscoroutinefunction(call) or inspect.isasyncgenfunction(call):
                found[call.__name__] = call
    assert set(found) <= AWAIT_ONLY_DEPENDENCIES, sorted(set(found) - AWAIT_ONLY_DEPENDENCIES)
    for name, fn in found.items():
        params = list(inspect.signature(fn).parameters.values())
        assert [p.annotation for p in params] == [Request], (name, params)


# --- a live server ------------------------------------------------------------------------

CSV = (b"date,category,subcategory,description,quantity,unit,geo\n"
       b"2025-01-15,electricity,,Head office,1000,kWh,GB\n")


@pytest.fixture
def live_server():
    """The real app on a real uvicorn, on a socket bound to a random free port before the
    server starts (no port race), in this process so the test can park a handler."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    # log_config=None: uvicorn must not reconfigure logging for the rest of the suite.
    server = uvicorn.Server(uvicorn.Config(main_mod.app, lifespan="off",
                                           log_config=None, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(30)
        sock.close()
        main_mod.app.dependency_overrides.clear()


def test_a_small_request_is_answered_while_an_upload_is_being_processed(live_server,
                                                                         monkeypatch):
    """Deterministic, not timed: the upload is PARKED inside its CSV parse on an event
    the test holds, and GET /sectors must be answered before the test releases it. With
    the handler on the event loop the park holds the loop itself, so GET /sectors cannot
    be answered at all and its 10 s timeout fails the test; off the loop it is answered
    at once. No outcome depends on how fast anything runs."""
    base = live_server
    entered, release = threading.Event(), threading.Event()
    real_parse = main_mod.parse_csv

    def parked_parse(*args, **kwargs):
        entered.set()
        release.wait(60)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(main_mod, "parse_csv", parked_parse)
    key = httpx.post(base + "/organisations", params={"name": "Loop"},
                     timeout=60).json()["api_key"]
    outcome = {}

    def upload():
        try:
            outcome["status"] = httpx.post(
                base + "/activities/upload_csv", headers={"X-API-Key": key},
                files={"file": ("acts.csv", CSV, "text/csv")}, timeout=120).status_code
        except Exception as exc:          # reported by the final assertion
            outcome["error"] = repr(exc)

    uploader = threading.Thread(target=upload, daemon=True)
    uploader.start()
    try:
        assert entered.wait(30), f"the upload never reached the CSV parser: {outcome}"
        try:
            answered = httpx.get(base + "/sectors", timeout=10).status_code
        except httpx.TimeoutException:
            answered = None
        assert answered == 200, (
            "GET /sectors was not answered while the upload was being processed: the "
            "upload's work is holding the event loop")
        assert uploader.is_alive(), "the upload finished before the probe: nothing was shown"
    finally:
        release.set()
        uploader.join(120)
    assert outcome == {"status": 200}, outcome

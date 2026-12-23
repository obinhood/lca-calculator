"""The suite's one way to get a PostgreSQL database: `postgres_engine`,
`seeded_postgres_engine`, and `empty_postgres_url` for a test that migrates one itself.

TEST_POSTGRES_URL names a server whose user may create databases, for example
postgresql+psycopg2://lca:lca@localhost:5432/lca. CI's backend job runs a postgres:16
service and sets it on the step that runs the suite (.github/workflows/ci.yml), so under CI
a case that needs the server FAILS without one: a pin that skips where it runs is no pin.
Anywhere else it skips.

Each test gets a database of its own, dropped afterwards. It is a copy (CREATE DATABASE
... TEMPLATE) of one the session builds once, on first use, the way production's is built:
`alembic upgrade head` for `postgres_engine`, and `scripts.init_db` (the migration chain,
then the demo factor catalogue, as the container's boot command runs it) for
`seeded_postgres_engine`. Copying costs a file copy; migrating each test's database would
cost the whole chain every time. `empty_postgres_url` is a new database with nothing in it,
for a test that runs the migration chain itself, to a revision before head.

The engine is built by the app's own factory (database._make_engine) with the server
branch's pre-ping. Its sessions carry a `lock_timeout`, so that a test whose interleaving
is wrong ends in an error instead of waiting forever: no correct test waits that long.

`until_waiting_for_a_lock` is how a race test knows, from the server, that a request is
waiting for another's lock, rather than guessing from how long it has been running.
"""
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.database import _make_engine

ROOT = pathlib.Path(__file__).resolve().parents[1]
URL = os.environ.get("TEST_POSTGRES_URL")
BACKENDS = ["sqlite", "postgresql"]
LOCK_TIMEOUT_MS = 60_000
BUILD_TIMEOUT_S = 600

_BUILD = {
    "migrated": [sys.executable, "-m", "alembic", "upgrade", "head"],
    "seeded": [sys.executable, "-m", "scripts.init_db"],
}


def require_server():
    """Skip without a server, or fail under CI, which provides one."""
    if URL:
        return
    why = "TEST_POSTGRES_URL names no PostgreSQL server"
    if os.environ.get("CI"):
        pytest.fail(f"{why}, and CI's backend job provides one (.github/workflows/"
                    f"ci.yml): a PostgreSQL case that skips there pins nothing")
    pytest.skip(why)


def url_of(database: str) -> str:
    return make_url(URL).set(database=database).render_as_string(hide_password=False)


_admin_engine = []


def _admin():
    """AUTOCOMMIT, on the server's own database, for CREATE and DROP DATABASE and for
    reading pg_stat_activity: never one of the engines a test hooks."""
    if not _admin_engine:
        _admin_engine.append(_make_engine(URL, isolation_level="AUTOCOMMIT",
                                          poolclass=NullPool))
    return _admin_engine[0]


def _admin_do(sql: str):
    with _admin().connect() as c:
        c.execute(text(sql))


def _admin_rows(sql: str, **params) -> list:
    with _admin().connect() as c:
        return c.execute(text(sql), params).fetchall()


def _drop(name: str):
    _admin_do(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _build(kind: str, name: str):
    """Why building the `kind` template into database `name` failed, or None."""
    command = " ".join(_BUILD[kind])
    try:
        run = subprocess.run(_BUILD[kind], cwd=ROOT, capture_output=True, text=True,
                             env={**os.environ, "DATABASE_URL": url_of(name)},
                             timeout=BUILD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return (f"the {kind} template database did not finish building in "
                f"{BUILD_TIMEOUT_S} s: {command}")
    if run.returncode:
        return (f"the {kind} template database could not be built: {command} exited "
                f"{run.returncode}:\n{run.stderr[-3000:]}")
    return None


class Templates:
    """The session's template databases, each built on first use and dropped at the end.
    A build that fails fails every test that asks for that template, with what it said:
    a copy of a database it left unbuilt is no database to test on."""

    def __init__(self):
        self.built, self.failed = {}, {}

    def __call__(self, kind: str) -> str:
        if kind not in self.built:
            name = f"lca_test_tmpl_{kind}_{uuid.uuid4().hex[:8]}"
            _admin_do(f'CREATE DATABASE "{name}"')
            self.built[kind] = name             # recorded first: a failed build is dropped
            why = _build(kind, name)
            if why:
                self.failed[kind] = why
        if kind in self.failed:
            pytest.fail(self.failed[kind], pytrace=False)
        return self.built[kind]

    def drop_all(self):
        for name in self.built.values():
            _drop(name)


@pytest.fixture(scope="session")
def postgres_templates():
    require_server()
    made = Templates()
    try:
        yield made
    finally:
        made.drop_all()
        for engine in _admin_engine:
            engine.dispose()
        _admin_engine.clear()


@contextmanager
def postgres_database(templates: Templates, kind: str):
    """An engine over a new database copied from the `kind` template, then dropped."""
    name = f"lca_test_{uuid.uuid4().hex[:12]}"
    _admin_do(f'CREATE DATABASE "{name}" TEMPLATE "{templates(kind)}"')
    engine = _make_engine(url_of(name), pool_pre_ping=True, connect_args={
        "options": f"-c lock_timeout={LOCK_TIMEOUT_MS}"})
    try:
        yield engine
    finally:
        engine.dispose()
        _drop(name)


@pytest.fixture
def postgres_engine(postgres_templates):
    """A database of this test's own, migrated to head by alembic."""
    with postgres_database(postgres_templates, "migrated") as engine:
        yield engine


@pytest.fixture
def seeded_postgres_engine(postgres_templates):
    """A database of this test's own, built by scripts.init_db as the container builds
    one: migrated to head, then the demo factor catalogue."""
    with postgres_database(postgres_templates, "seeded") as engine:
        yield engine


@pytest.fixture
def empty_postgres_url(postgres_templates):
    """The URL of a database of this test's own with nothing in it, not even the
    migration chain, then dropped: for a test that runs `alembic` on it itself."""
    name = f"lca_test_{uuid.uuid4().hex[:12]}"
    _admin_do(f'CREATE DATABASE "{name}"')
    try:
        yield url_of(name)
    finally:
        _drop(name)


def waiting_for_a_lock(engine) -> list:
    """What each session of `engine`'s database that is waiting for a lock another
    session holds is running (pg_stat_activity, wait_event_type 'Lock'), whitespace
    folded and upper case."""
    return [" ".join(q.split()).upper() for (q,) in _admin_rows(
        "SELECT query FROM pg_stat_activity WHERE datname = :d AND wait_event_type = 'Lock'",
        d=engine.url.database)]


def until_waiting_for_a_lock(engine, finished, timeout: float = 60.0) -> list:
    """What waits, once a session of `engine`'s database waits for a lock; [] if
    `finished()` holds first (whatever was to wait ran to its end without waiting). Polls
    the server, so neither answer depends on how fast anything runs."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        waiting = waiting_for_a_lock(engine)
        if waiting:
            return waiting
        if finished():
            return waiting_for_a_lock(engine)
        time.sleep(0.02)
    raise AssertionError(f"nothing waited for a lock, and nothing finished, in {timeout}s")


# --- holding a request at a statement, on either backend -----------------------------------

class InFlight(threading.Thread):
    """`send()` on a thread of its own: `.response` once answered, `.error` if it raised."""

    def __init__(self, send):
        super().__init__(daemon=True)
        self.send, self.response, self.error = send, None, None
        self.start()

    def run(self):
        try:
            self.response = self.send()
        except Exception as exc:              # reported by the assertions
            self.error = repr(exc)

    def answered(self):
        self.join(LOCK_TIMEOUT_MS / 1000)
        assert not self.is_alive(), f"never answered: {self!r}"
        assert self.response is not None, self.error
        return self.response

    def __repr__(self):
        r = self.response
        return self.error or (f"{r.status_code} {r.text[:300]}" if r else "unanswered")


class AtStatement:
    """The first statement sent on `engine` (after `skip` earlier matches, and once
    `when()` holds) that starts with `starts` (a string or a tuple of them) and contains
    every string in `has` and none in `lacks`, whitespace folded and upper case. `sent` is
    set as it is sent. With `hold`, the request sending it is held, and `reached` set,
    until `release()`: `after` the statement ran (its locks taken, nothing committed), or
    before it is sent. Enter every one before the first request starts: SQLAlchemy's
    event dispatch does not survive a listener added while another thread is held in it."""

    def __init__(self, engine, starts, *, has=(), lacks=(), skip=0, hold=False,
                 after=True, when=lambda: True):
        self.engine, self.starts, self.has, self.lacks = engine, starts, has, lacks
        self.skip, self.hold, self.after, self.when = skip, hold, after, when
        self.sent, self.reached, self._go = (threading.Event(), threading.Event(),
                                             threading.Event())
        self._mutex, self._seen, self._key = threading.Lock(), 0, ("held here", id(self))

    def _matches(self, statement):
        s = " ".join(statement.split()).upper()
        return (s.startswith(self.starts) and all(h in s for h in self.has)
                and not any(x in s for x in self.lacks) and self.when())

    def _before(self, conn, cursor, statement, *_):
        if not self._matches(statement):
            return
        with self._mutex:
            self._seen += 1
            mine = self._seen == self.skip + 1
        if mine:
            conn.info[self._key] = True
            self.sent.set()
            if self.hold and not self.after:
                self._wait()

    def _after(self, conn, *_):
        if conn.info.pop(self._key, False) and self.hold and self.after:
            self._wait()

    def _wait(self):
        self.reached.set()
        if not self._go.wait(LOCK_TIMEOUT_MS / 1000):
            raise RuntimeError("the test never released the request it held")

    def release(self):
        self._go.set()

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._before)
        event.listen(self.engine, "after_cursor_execute", self._after)
        return self

    def __exit__(self, *exc):
        self._go.set()
        event.remove(self.engine, "before_cursor_execute", self._before)
        event.remove(self.engine, "after_cursor_execute", self._after)


def until_it_waits(engine, would_wait: AtStatement, finished) -> list:
    """Whether a request is waiting for a lock another holds, as the database shows it:
    PostgreSQL, from pg_stat_activity (what waits; [] if `finished()` first); SQLite, which
    admits one writer, once the request has SENT `would_wait`'s statement, a write, while
    another transaction holds the write lock (['SENT'], or [] if `finished()` first)."""
    if engine.dialect.name == "postgresql":
        return until_waiting_for_a_lock(engine, finished)
    end = time.monotonic() + LOCK_TIMEOUT_MS / 1000
    while time.monotonic() < end:
        if would_wait.sent.is_set():
            return ["SENT"]
        if finished():
            return ["SENT"] if would_wait.sent.is_set() else []
        time.sleep(0.01)
    raise AssertionError("the request neither sent its write nor finished")

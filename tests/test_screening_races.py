"""A screen, and a run, while an activity they read is erased (DELETE /activities/{id}).

Each answered 500 when a hard delete committed between its read of the activities and
its write: the screen's new finding, and the run's line, referenced a row no longer there
(a foreign-key violation), and a finding the screen re-opened had been deleted with its
row. A screen now takes the organisation's write lock before it reads (as an upload does,
and so does the erasure), so the erasure waits for it, then deletes the findings with the
row; a run that meets an erasure is computed again from what is committed now
(pact_withdrawal.compute_current).

The real app over the real migration, on SQLite and, where TEST_POSTGRES_URL names a
server whose user may create databases, on PostgreSQL. A statement hook starts the
erasure on a thread of its own at the moment named, and waits until it has committed or
one of its statements has waited a second for a lock. Each case is paired with its
control: the same erasure committed before the request starts.
"""
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from app.models import ActivityFinding, ActivityRecord, CalculationRun, EmissionFactor
from tests.screening_env import NOTE, alembic, org, upload

_PG = os.environ.get("TEST_POSTGRES_URL")
ROOT = pathlib.Path(__file__).resolve().parents[1]
ROWS = [("2025-01-15", "electricity", "Site", 8000),
        ("2025-02-15", "electricity", "Feb invoice", 100),
        ("2025-02-15", "electricity", "Feb invoice", 100)]


def _pg(sql, database=None):
    url = _PG if database is None else make_url(_PG).set(database=database)
    e = _make_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with e.connect() as c:
            c.execute(text(sql))
    finally:
        e.dispose()


@pytest.fixture(scope="module")
def templates(tmp_path_factory):
    path = tmp_path_factory.mktemp("races") / "head.db"
    alembic(path, "upgrade", "head")
    built = {"sqlite": path}
    if _PG:
        name = f"races_tmpl_{uuid.uuid4().hex[:8]}"
        _pg(f'CREATE DATABASE "{name}"')
        url = make_url(_PG).set(database=name).render_as_string(hide_password=False)
        done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT,
                              env={**os.environ, "DATABASE_URL": url}, capture_output=True,
                              text=True, timeout=600)
        assert done.returncode == 0, done.stderr[-2000:]
        built["postgresql"] = name
    yield built
    if "postgresql" in built:
        _pg(f'DROP DATABASE IF EXISTS "{built["postgresql"]}" WITH (FORCE)')


@pytest.fixture(params=["sqlite", "postgresql"])
def live(request, templates, tmp_path):
    dropped = None
    if request.param == "sqlite":
        path = tmp_path / "app.db"
        path.write_bytes(templates["sqlite"].read_bytes())
        engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    else:
        if not _PG:
            pytest.skip("TEST_POSTGRES_URL names no PostgreSQL server")
        dropped = f"races_{uuid.uuid4().hex[:8]}"
        _pg(f'CREATE DATABASE "{dropped}" TEMPLATE "{templates["postgresql"]}"')
        engine = _make_engine(make_url(_PG).set(database=dropped), pool_pre_ping=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with Session() as s:
        s.add(EmissionFactor(source="TEST", version="1", geography="GB", year=2024,
                             category="electricity", subcategory="", unit="kWh",
                             gwp_set="AR6", value=0.2, method_type="average_data"))
        s.commit()

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app, raise_server_exceptions=False)
        hdr, oid = org(c, "Races")
        upload(c, hdr, ROWS)
        with Session() as s:
            ids = [a.id for a in s.query(ActivityRecord).filter(
                ActivityRecord.organisation_id == oid).order_by(ActivityRecord.id)]
        yield {"c": c, "hdr": hdr, "Session": Session, "engine": engine, "org_id": oid,
               "ids": ids}
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()
        if dropped:
            _pg(f'DROP DATABASE IF EXISTS "{dropped}" WITH (FORCE)')


class _Erasure:
    """DELETE /activities/{id}?mode=hard on a thread of its own, sent by a statement hook
    the moment the request under test is about to run the statement named. The request
    is held there until the erasure has committed, or one of the erasure's statements has
    been in flight `blocked` seconds while the held request runs none: it is waiting for
    a lock the request holds."""

    def __init__(self, live, activity_id, starts, has=""):
        self.live, self.aid, self.starts, self.has = live, activity_id, starts, has
        self.answer = self.thread = self.held = self.meanwhile = None
        self.in_flight = {}

    def __call__(self):
        return self.live["c"].delete(f"/activities/{self.aid}", headers=self.live["hdr"],
                                     params={"mode": "hard"})

    def _started(self, conn, cursor, statement, *_):
        if self.thread is not None:
            if threading.get_ident() != self.held:
                self.in_flight[conn] = time.monotonic()
        elif self._names(" ".join(statement.split()).upper()):
            self.held = threading.get_ident()
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()
            self.meanwhile = self._watch()

    def _names(self, s):
        return s.startswith(self.starts) and self.has in s

    def _returned(self, conn, *_):
        self.in_flight.pop(conn, None)

    def _failed(self, ctx):
        self.in_flight.pop(ctx.connection, None)

    def _run(self):
        self.answer = self()

    def _watch(self, blocked=1.0, timeout=30.0):
        """'committed' inside the request's window, or 'waited' for the request's lock."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.thread.is_alive():
                return "committed"
            if any(time.monotonic() - t > blocked for t in list(self.in_flight.values())):
                return "waited"
            time.sleep(0.01)
        raise AssertionError("the erasure neither committed nor waited")

    def send(self, path, raced):
        """POST `path` with the erasure raced inside it, or committed before it (the
        control)."""
        if not raced:
            assert self().status_code == 200
            return self.live["c"].post(path, headers=self.live["hdr"])
        hooks = [("before_cursor_execute", self._started),
                 ("after_cursor_execute", self._returned), ("handle_error", self._failed)]
        for name, fn in hooks:
            event.listen(self.live["engine"], name, fn)
        try:
            return self.live["c"].post(path, headers=self.live["hdr"])
        finally:
            if self.thread is not None:
                self.thread.join(60)
            for name, fn in hooks:
                event.remove(self.live["engine"], name, fn)


def _left(live):
    with live["Session"]() as s:
        org = live["org_id"]
        return ([a.id for a in s.query(ActivityRecord).filter(
                    ActivityRecord.organisation_id == org).order_by(ActivityRecord.id)],
                sorted(f.activity_id for f in s.query(ActivityFinding).filter(
                    ActivityFinding.organisation_id == org)),
                s.query(CalculationRun).filter(CalculationRun.organisation_id == org).count())


def _screened_once_and_corrected(live):
    c, hdr = live["c"], live["hdr"]
    assert c.post("/activities/screen", headers=hdr).status_code == 200
    (dup,) = [f for f in c.get("/activities/findings", headers=hdr).json()["findings"]
              if f["check_code"] == "duplicate_row"]
    r = c.post(f"/activities/findings/{dup['id']}/dispose", headers=hdr,
               params={"status": "corrected", "reason_code": "corrected_at_source"},
               json=NOTE)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("raced", [True, False])
@pytest.mark.parametrize("finding,starts,has", [
    ("filed by this screen", "SELECT", "FROM ACTIVITY_FINDINGS"),   # it reads the register
    ("re-opened by this screen", "UPDATE ACTIVITY_FINDINGS", ""),
])
def test_a_screen_never_fails_on_an_erasure_meanwhile(live, finding, starts, has, raced):
    """The copy the duplicate finding is filed on is erased. Raced, the erasure waits for
    the screen and then deletes the finding with the row; the control erases it first, so
    the screen sees one invoice and files nothing. Either way: a 200, and no finding left
    on a row that is gone."""
    site, copy, other = live["ids"]
    if finding.startswith("re-opened"):
        _screened_once_and_corrected(live)
    erasure = _Erasure(live, copy, starts, has)
    r = erasure.send("/activities/screen", raced)
    assert r.status_code == 200, (erasure.meanwhile, r.text[:300])
    if raced:
        assert (erasure.meanwhile, erasure.answer.status_code) == ("waited", 200), \
            erasure.answer.text
    assert _left(live) == ([site, other], [], 0)


@pytest.mark.parametrize("raced", [True, False])
def test_a_run_that_meets_an_erasure_is_computed_again(live, raced):
    """A Feb copy is erased as the run is about to write: (8000 + 100) x 0.2 = 1620 kg is
    what remains, and what the run reports; the control erases it before the run."""
    site, copy, other = live["ids"]
    erasure = _Erasure(live, copy, "INSERT INTO CALCULATION_RUNS")
    r = erasure.send("/calculate/run", raced)
    assert r.status_code == 200, (erasure.meanwhile, r.text[:300])
    assert r.json()["total_co2e"] == pytest.approx(8100 * 0.2)
    if raced:
        assert (erasure.meanwhile, erasure.answer.status_code) == ("committed", 200)
    assert _left(live) == ([site, other], [], 1)

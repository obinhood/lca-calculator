"""One hour of a meter's load with no entity is stored once, however two uploads interleave.

hourly_loads was unique on (organisation, entity, metering point, hour), and a unique
index treats NULLs as distinct, on SQLite and PostgreSQL alike: two rows for one hour of
a meter with NO entity (every CSV and Green Button row) were never refused by the
database. The store looks for the hour, then inserts if it found nothing, so two uploads
of one hour that both looked before either committed both inserted. Reproduced on
9671389 through the API, the interleaving forced: the upload answered 200 with the hour
accepted, two rows held it, and every later write into that hour was refused as "already
stored 2 times", while the report withheld it as ambiguous.

Now the database refuses the second row (uq_hourly_load_point_hour_no_entity, partial on
entity_id IS NULL), and the upload that meets the refusal reports that hour as already
stored, stores its other hours, and the next upload replaces the hour as any upload does.

Each race test runs on the app's own engine over a SQLite FILE, and on PostgreSQL when
TEST_POSTGRES_URL names a server whose user may create databases. The migration tests run
the real chain with `alembic` in a subprocess.
"""
import io
import os
import sqlite3
import subprocess
import sys
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import app.services.calc as calc
import app.services.hourly_load_store as hls
from app import main as main_mod
from app.database import Base, _make_engine
from app.models import HourlyLoad, ReportingEntity
from tests.green_button_util import URL, feed
from tests.test_demo_seed_concurrency import _PG, _pg_admin, _pg_url
from tests.test_green_button_meter_register import _day
from tests.test_hourly_meter_register_race import POINT, ROOT, _ddl

INDEX = "uq_hourly_load_point_hour_no_entity"
# Upgraded TO, never to head where a test reads the revision: a later one is head in
# its turn.
MIGRATION, PREVIOUS = "d41c7a9e2b10", "475c1d8c7c00"
H0, H1 = "2027-01-01T00:00:00", "2027-01-01T01:00:00"
DAY = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]


@pytest.fixture(params=["sqlite", "postgresql"])
def api(request, tmp_path):
    """The API over a database of its own, behind the engine the app builds with the
    arguments app/database.py gives that engine, and SessionLocal's settings."""
    dropped = None
    if request.param == "sqlite":
        url, kwargs = (f"sqlite:///{tmp_path / 'app.db'}",
                       {"connect_args": {"check_same_thread": False}})
    else:
        if not _PG:
            pytest.skip("TEST_POSTGRES_URL names no PostgreSQL server")
        dropped = f"hourly_load_{uuid.uuid4().hex[:8]}"
        _pg_admin(f'CREATE DATABASE "{dropped}"')
        url, kwargs = _pg_url(dropped), {"pool_pre_ping": True}
    engine = _make_engine(url, **kwargs)
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    saved = main_mod.app.dependency_overrides.get(main_mod.get_db)
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    # A 500 is an answer under test here, so it is returned rather than re-raised.
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    made = client.post("/organisations", params={"name": "Loads"}).json()
    try:
        yield {"client": client, "hdr": {"X-API-Key": made["api_key"]},
               "org_id": made["id"], "Session": Session, "engine": engine}
    finally:
        if saved is None:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        else:
            main_mod.app.dependency_overrides[main_mod.get_db] = saved
        engine.dispose()
        if dropped:
            _pg_admin(f'DROP DATABASE IF EXISTS "{dropped}" WITH (FORCE)')


def _csv(env, rows, name="l.csv"):
    body = "\n".join(["hour_start,kwh,grid_region,metering_point"]
                     + [f"{h},{kwh},GB,{p}" for h, kwh, p in rows]).encode()
    return env["client"].post("/hourly/loads", headers=env["hdr"],
                              files={"file": (name, io.BytesIO(body), "text/csv")})


def _rows(env, point, hour):
    with env["engine"].connect() as c:
        return [tuple(r) for r in c.execute(text(
            "SELECT kwh, source_file FROM hourly_loads WHERE metering_point = :p AND "
            "hour_start = :h ORDER BY id"), {"p": point, "h": hour})]


def _another_upload_stores_the_hour_meanwhile(monkeypatch, env, point, hour, kwh=7.0):
    """Between this request's look at the hour (no row there) and its write, another
    upload stores the same hour of the same meter, in its own session, and commits: the
    window two uploads of one file meet in (a double click, a retry). Fires once, on the
    first row the store writes as new."""
    real, fired = calc._utcnow_iso, []

    def now():
        if sys._getframe(1).f_code.co_name == "store_load_row" and not fired:
            fired.append(hour)
            with env["Session"]() as other:
                out = hls.store_csv_rows(other, env["org_id"],
                                         [(2, hour, kwh, "GB", point)], "other.csv")
                assert out["accepted"] == 1, out
                other.commit()
        return real()
    monkeypatch.setattr(calc, "_utcnow_iso", now)
    return fired


# --- the database itself ------------------------------------------------------------------

def test_the_database_refuses_a_second_row_for_one_hour_of_a_meter_with_no_entity(api):
    org = api["org_id"]
    with api["Session"]() as s:
        s.add(HourlyLoad(organisation_id=org, metering_point="P", hour_start=H0, kwh=1.0,
                         grid_region="GB"))
        s.commit()
        s.add(HourlyLoad(organisation_id=org, metering_point="P", hour_start=H0, kwh=2.0,
                         grid_region="GB"))
        try:
            s.commit()
            refused = False
        except IntegrityError:
            refused = True
            s.rollback()
        assert refused, "a second no-entity row for one meter-hour was stored"
        # Another hour, another point, and the point under an entity are other rows.
        e = ReportingEntity(organisation_id=org, name="Site", accounting_category="subsidiary")
        s.add(e)
        s.flush()
        s.add_all([HourlyLoad(organisation_id=org, metering_point="P", hour_start=H1,
                              kwh=1.0, grid_region="GB"),
                   HourlyLoad(organisation_id=org, metering_point="Q", hour_start=H0,
                              kwh=1.0, grid_region="GB"),
                   HourlyLoad(organisation_id=org, entity_id=e.id, metering_point="P",
                              hour_start=H0, kwh=1.0, grid_region="GB")])
        s.commit()
    assert _rows(api, "P", H0) == [(1.0, None), (1.0, None)]   # no entity, and the site's


# --- two uploads of one hour at once ------------------------------------------------------

def test_a_csv_upload_that_meets_another_reports_the_hour_as_already_stored(api, monkeypatch):
    fired = _another_upload_stores_the_hour_meanwhile(monkeypatch, api, "A", H0)
    r = _csv(api, [(h, 5.0, "A") for h in DAY])
    assert fired == [H0], "the other upload did not run inside the window"
    assert r.status_code == 200, r.text
    assert _rows(api, "A", H0) == [(7.0, "other.csv")]       # stored once: the other's
    body = r.json()
    assert (body["accepted"], body["replaced"], body["rejected"]) == (23, 0, 1)
    (refused,) = body["rejections"]
    assert (refused["row"], refused["hour_start"]) == (0, H0)
    assert "already stored" in refused["reason"] and "another upload" in refused["reason"]
    assert "Upload this row again to replace it" in refused["reason"]
    assert all(_rows(api, "A", h) == [(5.0, "l.csv")] for h in DAY[1:])
    # The way on is the ordinary one: the next upload of the hour replaces it.
    monkeypatch.undo()
    again = _csv(api, [(H0, 9.0, "A")], name="again.csv")
    assert again.status_code == 200, again.text
    assert (again.json()["accepted"], again.json()["replaced"],
            again.json()["rejected"]) == (1, 1, 0)
    assert _rows(api, "A", H0) == [(9.0, "again.csv")]


def test_a_green_button_import_that_meets_another_reports_the_hour_and_keeps_the_rest(
        api, monkeypatch):
    point = POINT + "UPA"
    fired = _another_upload_stores_the_hour_meanwhile(monkeypatch, api, point, H0)
    r = api["client"].post(URL, headers=api["hdr"],
                           params={"grid_region": "GB", "register_meters": "true"},
                           files={"file": ("gb.xml", feed(_day("UPA")),
                                           "application/atom+xml")})
    assert fired == [H0], "the other upload did not run inside the window"
    assert r.status_code == 200, r.text
    assert _rows(api, point, H0) == [(7.0, "other.csv")]
    body = r.json()
    assert body["accepted"] == 23 and body["kwh_imported"] == 23.0
    (refused,) = [x for x in body["rejections"] if x["hour_start"] == H0]
    assert "already stored" in refused["reason"], refused
    (p,) = body["meter_register"]["points"]
    assert (p["metering_point"], p["hours_stored"], p["first_hour"]) == (point, 23, H1)
    assert all(len(_rows(api, point, h)) == 1 for h in DAY)


# --- the migration ------------------------------------------------------------------------

def _alembic(url, *args, ok=True):
    run = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": url},
                         capture_output=True, text=True, timeout=300)
    assert (run.returncode == 0) == ok, run.stderr[-3000:]
    return run.stderr


def test_upgrade_head_builds_the_index_with_its_where_clause(tmp_path):
    """`alembic check` does not compare a partial index's WHERE clause, so read it."""
    from sqlalchemy import create_engine
    from sqlalchemy.schema import CreateIndex
    db = tmp_path / "head.db"
    _alembic(f"sqlite:///{db}", "upgrade", "head")
    assert _ddl(db, INDEX) == (
        f"CREATE UNIQUE INDEX {INDEX} ON hourly_loads (organisation_id, metering_point, "
        f"hour_start) WHERE entity_id IS NULL")
    model = next(i for i in HourlyLoad.__table__.indexes if i.name == INDEX)
    assert _ddl(db, INDEX) == " ".join(
        str(CreateIndex(model).compile(create_engine("sqlite://"))).split())


# id, organisation, entity, point, hour, kwh, source_file, source_format, source_ref,
# estimated_kwh. Copies: 1-3 and 10-11. Conflicts: 7/8 (kWh) and 12/13 (estimated_kwh
# unknown on one, 0.0 on the other). Not duplicates to the index: 4 (an entity's), 5 and
# 6 (another point, another organisation), 9 (another spelling of the hour).
_SEEDED = [
    (1, 1, None, "A", H0, 5.0, "a.csv", "csv", None, None),
    (2, 1, None, "A", H0, 5.0, "a.csv", "csv", None, None),
    (3, 1, None, "A", H0, 5.0, "a.csv", "csv", None, None),
    (4, 1, 1, "A", H0, 5.0, "a.csv", "csv", None, None),
    (5, 1, None, "B", H0, 6.0, "a.csv", "csv", None, None),
    (6, 2, None, "A", H0, 5.0, "a.csv", "csv", None, None),
    (7, 1, None, "A", H1, 1.0, "a.csv", "csv", None, None),
    (8, 1, None, "A", H1, 2.0, "b.csv", "csv", None, None),
    (9, 1, None, "A", H0 + "Z", 5.0, "a.csv", "csv", None, None),
    (10, 1, None, "C", H0, 3.0, "gb.xml", "green_button_espi", '["h", "/p", "u"]', 0.0),
    (11, 1, None, "C", H0, 3.0, "gb.xml", "green_button_espi", '["h", "/p", "u"]', 0.0),
    (12, 1, None, "C", H1, 3.0, "gb.xml", "green_button_espi", '["h", "/p", "u"]', None),
    (13, 1, None, "C", H1, 3.0, "gb.xml", "green_button_espi", '["h", "/p", "u"]', 0.0),
]


def _seed(url):
    engine = _make_engine(url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO organisations (id, name) VALUES (1, 'A'), (2, 'B')"))
            c.execute(text("INSERT INTO reporting_entities (id, organisation_id, name, "
                           "accounting_category) VALUES (1, 1, 'Site', 'subsidiary')"))
            c.execute(text(
                "INSERT INTO hourly_loads (id, organisation_id, entity_id, metering_point, "
                "hour_start, kwh, grid_region, source_file, source_format, source_ref, "
                "estimated_kwh, created_at) VALUES (:id, :org, :e, :p, :h, :kwh, 'GB', "
                ":f, :fmt, :ref, :est, '2026-06-01')"),
                [dict(zip(("id", "org", "e", "p", "h", "kwh", "f", "fmt", "ref", "est"), r))
                 for r in _SEEDED])
    finally:
        engine.dispose()


def _ids_and_index(url):
    """(row ids, revision, the index's WHERE clause as the database holds it, or None
    when there is no such index). `alembic check` does not compare the clause."""
    engine = _make_engine(url)
    try:
        with engine.connect() as c:
            ids = [r[0] for r in c.execute(text("SELECT id FROM hourly_loads ORDER BY id"))]
            version = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
            ddl = c.execute(text(
                "SELECT sql FROM sqlite_master WHERE name = :n" if url.startswith("sqlite")
                else "SELECT indexdef FROM pg_indexes WHERE indexname = :n"),
                {"n": INDEX}).scalar()
        where = ddl.split(" WHERE ", 1)[1].strip().strip("()") if ddl else None
        return ids, version, where
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def database_url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'dups.db'}"
        return
    if not _PG:
        pytest.skip("TEST_POSTGRES_URL names no PostgreSQL server")
    name = f"hourly_load_mig_{uuid.uuid4().hex[:8]}"
    _pg_admin(f'CREATE DATABASE "{name}"')
    try:
        yield _pg_url(name)
    finally:
        _pg_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_the_migration_stops_on_conflicting_figures_then_deletes_only_exact_copies(
        database_url):
    _alembic(database_url, "upgrade", PREVIOUS)
    _seed(database_url)

    # Two figures for one meter-hour: which is right is unknown, so the upgrade stops,
    # before any change, naming each row and the way to resolve it.
    said = _alembic(database_url, "upgrade", MIGRATION, ok=False)
    assert "Nothing was changed" in said
    assert "organisation 1, metering point 'A', hour '2027-01-01T01:00:00': rows 7 (1.0 " \
           "kWh), 8 (2.0 kWh)" in said
    assert "organisation 1, metering point 'C', hour '2027-01-01T01:00:00': rows 12" in said
    assert "DELETE /hourly/loads/{id}" in said
    assert _ids_and_index(database_url) == (list(range(1, 14)), PREVIOUS, None)

    # Resolved as it says: the upgrade deletes the exact copies, keeping the oldest of
    # each, says which, and builds the index.
    engine = _make_engine(database_url)
    with engine.begin() as c:
        c.execute(text("DELETE FROM hourly_loads WHERE id IN (8, 13)"))
    engine.dispose()
    said = _alembic(database_url, "upgrade", MIGRATION)
    assert "deleted 3 exact copies" in said and "ids 2, 3, 11" in said, said
    assert "kept ids 1, 10" in said, said
    assert _ids_and_index(database_url) == ([1, 4, 5, 6, 7, 9, 10, 12], MIGRATION,
                                            "entity_id IS NULL")

    # The downgrade drops the index and restores nothing; the upgrade builds it again.
    _alembic(database_url, "downgrade", PREVIOUS)
    assert _ids_and_index(database_url) == ([1, 4, 5, 6, 7, 9, 10, 12], PREVIOUS, None)
    _alembic(database_url, "upgrade", MIGRATION)
    assert _ids_and_index(database_url)[1:] == (MIGRATION, "entity_id IS NULL")


def test_a_database_with_no_duplicates_upgrades_with_nothing_deleted(tmp_path):
    db = tmp_path / "clean.db"
    _alembic(f"sqlite:///{db}", "upgrade", PREVIOUS)
    _seed(f"sqlite:///{db}")
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM hourly_loads WHERE id IN (2, 3, 8, 11, 13)")
    said = _alembic(f"sqlite:///{db}", "upgrade", MIGRATION)
    assert "deleted" not in said
    assert _ids_and_index(f"sqlite:///{db}") == ([1, 4, 5, 6, 7, 9, 10, 12], MIGRATION,
                                                "entity_id IS NULL")

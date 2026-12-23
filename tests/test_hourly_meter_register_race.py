"""Two requests that register one metering point at once, with no entity: the database
refuses the second, and every writer says so instead of storing it twice or failing.

Reproduced on main (3a9c2bc) through the API, the race simulated deterministically: the
duplicate check (`live_duplicate`) misses the other request's row on its first call (it
ran before that request committed); every later read sees the database. With no entity:
  * POST /hourly/meters twice: 200 and 200, two live registrations of one point;
  * a Green Button import with register_meters=true: 200, the point registered by the
    import AND by the other request, two live rows;
  * a correction onto a point registered meanwhile: 200, two live rows.
The unique index on (organisation, entity, point) sees two NULL entities as distinct, so
nothing at the database refused any of them.

The tests below assert status codes and row counts, so on main they FAIL rather than
error. The migration tests run the real chain with `alembic` in a subprocess.

Two refusals that said the wrong thing, reproduced on 9671389:
  * a Green Button point derived with surrounding space (an href with a space after the
    scheme) and registered meanwhile: the import asked who registered it under the
    unstripped name, found nobody, and answered 500 with every load rolled back;
  * POST /hourly/meters for an entity deleted after the check: the database refused the
    row's foreign key, and the answer was 409 "already registered", with nothing
    registered at all.
"""
import json
import os
import pathlib
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

import app.services.green_button_register as gbr
import app.services.hourly_meter_corrections as corrections
import app.services.hourly_meter_register as reg
from app import main as main_mod
from app.models import HourlyMeter
from tests.green_button_util import BASE, CUSTOMER, RESIDENTIAL, RESIDENTIAL_METER, URL, \
    feed, read_fixture
from tests.meter_register_util import api, register
from tests.test_green_button_meter_register import _day

ROOT = pathlib.Path(__file__).resolve().parents[1]
POINT = BASE.split("://")[1] + "/RetailCustomer/9B6C7066/UsagePoint/"   # + usage point id
INDEX = "uq_hourly_meter_live_point_no_entity"
MIGRATION, PREVIOUS = "cc97d4bc7cfb", "22339abf9505"


@pytest.fixture
def env():
    yield from api()


def _check_runs_before_the_other_commit(monkeypatch, module):
    """`module.live_duplicate` misses the other request's row on its FIRST call only.
    Returns the calls, so a test can show the check it blinded actually ran."""
    real, calls = module.live_duplicate, []

    def check(*a, **k):
        calls.append(a)
        return None if len(calls) == 1 else real(*a, **k)
    monkeypatch.setattr(module, "live_duplicate", check)
    return calls


def _import_reads_the_register_before_the_other_commit(monkeypatch, point):
    real, calls = gbr.registered_rows, []

    def read(db, organisation_id):
        calls.append(1)
        rows = real(db, organisation_id)
        return [m for m in rows if m.metering_point != point] if len(calls) == 1 else rows
    monkeypatch.setattr(gbr, "registered_rows", read)
    return calls


def _live(env, point):
    """(id, entity) of every live registration of `point`, read with SQL."""
    with env["Session"]() as s:
        return [tuple(r) for r in s.execute(text(
            "SELECT id, entity_id FROM hourly_meters WHERE metering_point = :p AND "
            "withdrawn_at IS NULL ORDER BY id"), {"p": point})]


def _loads(env, point):
    with env["Session"]() as s:
        return s.execute(text("SELECT COUNT(*) FROM hourly_loads WHERE metering_point = :p"),
                         {"p": point}).scalar()


def _gb(env, raw, **params):
    return env["client"].post(URL, headers=env["hdr"],
                              params={"grid_region": "GB", **params},
                              files={"file": ("gb.xml", raw, "application/atom+xml")})


# --- the database itself ---------------------------------------------------------------------

def test_the_database_refuses_a_second_live_registration_with_no_entity(env):
    org = env["org_id"]
    with env["Session"]() as s:
        s.add(HourlyMeter(organisation_id=org, metering_point="P"))
        s.commit()
        s.add(HourlyMeter(organisation_id=org, metering_point="P"))
        with pytest.raises(IntegrityError, match=r"(?i)unique"):
            s.commit()
        s.rollback()
        # A withdrawn registration holds no key, and a point under an entity is another
        # meter: both stand beside the live no-entity one.
        s.add(HourlyMeter(organisation_id=org, metering_point="P", withdrawn_at="2027"))
        s.commit()
    with env["Session"]() as s:
        from app.models import ReportingEntity
        e = ReportingEntity(organisation_id=org, name="Site", accounting_category="subsidiary")
        s.add(e); s.commit()
        s.add(HourlyMeter(organisation_id=org, metering_point="P", entity_id=e.id))
        s.commit()
    assert len(_live(env, "P")) == 2        # the no-entity one, and the entity's


# --- POST /hourly/meters -----------------------------------------------------------------------

@pytest.mark.parametrize("with_entity", [False, True], ids=["no_entity", "entity"])
def test_a_registration_made_meanwhile_is_a_409_naming_it(env, monkeypatch, with_entity):
    params = {}
    if with_entity:
        from app.models import ReportingEntity
        with env["Session"]() as s:
            e = ReportingEntity(organisation_id=env["org_id"], name="Site",
                                accounting_category="subsidiary")
            s.add(e); s.commit()
            params["entity_id"] = e.id
    first = register(env, "M", **params)
    calls = _check_runs_before_the_other_commit(monkeypatch, reg)
    r = env["client"].post("/hourly/meters", headers=env["hdr"],
                           params={"metering_point": "M", **params})
    assert calls, "the check never ran: the race was not simulated"
    assert r.status_code == 409, r.text
    assert f"is already registered (id {first['id']}): another request registered it" \
        in r.json()["detail"]
    assert _live(env, "M") == [(first["id"], params.get("entity_id"))]


# --- POST /hourly/meters/{id}/correct ----------------------------------------------------------

def test_a_correction_onto_a_registration_made_meanwhile_is_a_409_naming_it(env, monkeypatch):
    x, y = register(env, "X"), register(env, "Y")
    calls = _check_runs_before_the_other_commit(monkeypatch, corrections)
    r = env["client"].post(f"/hourly/meters/{y['id']}/correct", headers=env["hdr"],
                           json={"metering_point": "X", "reason": "typo"})
    assert calls, "the check never ran: the race was not simulated"
    assert r.status_code == 409, r.text
    assert f"meter 'X' is already registered (id {x['id']})" in r.json()["detail"]
    assert _live(env, "X") == [(x["id"], None)] and _live(env, "Y") == [(y["id"], None)]
    h = env["client"].get(f"/hourly/meters/{y['id']}/history", headers=env["hdr"]).json()
    assert [rev["action"] for rev in h["revisions"]] == ["registered"]


# --- a Green Button import with register_meters=true -------------------------------------------

def test_an_import_reports_a_point_registered_meanwhile_and_keeps_everything_else(
        env, monkeypatch):
    """UPA is registered by another request after the import read the register and after
    the check in `add`; UPB is registered by nobody else. The database refuses the second
    UPA: the import still stores every load, registers UPB, and reports UPA as the other
    request registered it."""
    register(env, "HQ")
    other = register(env, POINT + "UPA")
    read = _import_reads_the_register_before_the_other_commit(monkeypatch, POINT + "UPA")
    calls = _check_runs_before_the_other_commit(monkeypatch, reg)
    r = _gb(env, feed(_day("UPA"), _day("UPB")), register_meters="true",
            active_from="2027-01-01")
    assert read and calls, "the race was not simulated"
    assert r.status_code == 200, r.text
    block = r.json()["meter_register"]
    points = {p["metering_point"][len(POINT):]: p for p in block["points"]}
    assert (points["UPA"]["register"], points["UPA"]["registered_by_this_import"]) == (
        "registered", False)
    assert points["UPA"]["registered_as"]["id"] == other["id"]
    assert f"already registered (id {other['id']}): another request registered it" in \
        points["UPA"]["registration_refused"]
    assert (points["UPB"]["register"], points["UPB"]["registered_by_this_import"]) == (
        "registered", True)
    assert block["registered_by_this_import"] == [POINT + "UPB"]
    assert block["register_created_by_this_import"] is False
    assert _live(env, POINT + "UPA") == [(other["id"], None)]
    assert len(_live(env, POINT + "UPB")) == 1
    assert (_loads(env, POINT + "UPA"), _loads(env, POINT + "UPB")) == (24, 24)


def test_an_import_whose_only_point_was_registered_meanwhile_did_not_create_the_register(
        env, monkeypatch):
    other = register(env, RESIDENTIAL_METER)
    _import_reads_the_register_before_the_other_commit(monkeypatch, RESIDENTIAL_METER)
    _check_runs_before_the_other_commit(monkeypatch, reg)
    r = _gb(env, read_fixture(RESIDENTIAL), register_meters="true")
    assert r.status_code == 200, r.text
    block = r.json()["meter_register"]
    assert block["registered_by_this_import"] == []
    assert (block["organisation_has_register"], block["register_created_by_this_import"]) \
        == (True, False)
    assert "created the organisation's meter register" not in (block["warning"] or "")
    assert _live(env, RESIDENTIAL_METER) == [(other["id"], None)]
    assert _loads(env, RESIDENTIAL_METER) == 4


def test_a_point_derived_with_surrounding_space_registered_meanwhile_is_reported(
        env, monkeypatch):
    """The customer href has a space after its scheme, so the point the import derives
    starts with one; the register stores every point stripped. Another request registered
    it after the import read the register and after the check in `add`."""
    spaced = CUSTOMER.replace("://", ":// ")
    stored = " " + POINT + "UPA"                  # the derived point, as the loads store it
    other = register(env, stored.strip())
    read = _import_reads_the_register_before_the_other_commit(monkeypatch, stored.strip())
    calls = _check_runs_before_the_other_commit(monkeypatch, reg)
    # A 500 is an answer under test here, so it is returned rather than re-raised.
    r = TestClient(main_mod.app, raise_server_exceptions=False).post(
        URL, headers=env["hdr"], params={"grid_region": "GB", "register_meters": "true"},
        files={"file": ("gb.xml", feed(_day("UPA"), customer=spaced),
                        "application/atom+xml")})
    assert read and calls, "the race was not simulated"
    assert r.status_code == 200, r.text
    (point,) = r.json()["meter_register"]["points"]
    assert point["metering_point"] == stored
    assert (point["register"], point["registered_by_this_import"]) == ("registered", False)
    assert f"already registered (id {other['id']}): another request registered it" in \
        point["registration_refused"]
    assert _live(env, stored.strip()) == [(other["id"], None)] and _live(env, stored) == []
    assert _loads(env, stored) == 24


def test_an_import_whose_point_met_a_registration_withdrawn_meanwhile_keeps_its_loads(
        env, monkeypatch):
    """The live-point index refused the import's registration, and the registration it
    met was withdrawn before the import read it back. There is none to name: the import
    stores its loads and reports the point as not registered, with the database's reason,
    never a 500 and never "already registered"."""
    other = register(env, POINT + "UPA")
    _import_reads_the_register_before_the_other_commit(monkeypatch, POINT + "UPA")
    real, calls = reg.live_duplicate, []

    def check(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            return None                    # the check in `add` ran before the other commit
        if len(calls) == 2:
            env["client"].post(f"/hourly/meters/{other['id']}/withdraw",
                               headers=env["hdr"], json={"reason": "registered in error"})
        return real(*a, **k)
    monkeypatch.setattr(reg, "live_duplicate", check)
    r = TestClient(main_mod.app, raise_server_exceptions=False).post(
        URL, headers=env["hdr"], params={"grid_region": "GB", "register_meters": "true"},
        files={"file": ("gb.xml", feed(_day("UPA")), "application/atom+xml")})
    assert len(calls) >= 2, "the race was not simulated"
    assert r.status_code == 200, r.text
    (point,) = r.json()["meter_register"]["points"]
    assert (point["register"], point["registered_by_this_import"]) == (
        "not_registered", False)
    assert "no longer live" in point["registration_refused"]
    assert "already registered" not in point["registration_refused"]
    assert _live(env, POINT + "UPA") == [] and _loads(env, POINT + "UPA") == 24


def _entity(client, hdr):
    made = client.post("/entities", headers=hdr,
                       params={"name": "Site", "accounting_category": "subsidiary"})
    assert made.status_code == 200, made.text
    return made.json()["id"]


def _entity_deleted_after_the_check(monkeypatch, engine):
    """Another connection deletes the entity, and commits, just after `add` found it."""
    from sqlalchemy.orm import sessionmaker
    real, fired = reg.valid_entity, []

    def check(db, organisation_id, entity_id):
        real(db, organisation_id, entity_id)
        if entity_id is not None and not fired:
            fired.append(entity_id)
            with sessionmaker(bind=engine)() as other:
                other.execute(text("DELETE FROM reporting_entities WHERE id = :i"),
                              {"i": entity_id})
                other.commit()
    monkeypatch.setattr(reg, "valid_entity", check)
    return fired


def test_an_entity_deleted_meanwhile_is_a_404_not_already_registered(tmp_path, monkeypatch):
    """The foreign key refused the row, not a live-point index: nothing is registered, so
    "already registered" was false. The answer is the one a request after the deletion
    gets."""
    try:
        _, hdr, engine = _app_engine_api(tmp_path)
        client = TestClient(main_mod.app, raise_server_exceptions=False)  # a 500 is an answer
        site = _entity(client, hdr)
        fired = _entity_deleted_after_the_check(monkeypatch, engine)
        r = client.post("/hourly/meters", headers=hdr,
                        params={"metering_point": "M", "entity_id": site})
        assert fired == [site], "the entity was not deleted inside the window"
        assert r.status_code == 404, r.text
        assert r.json()["detail"] == "entity not found for this organisation"
        with engine.connect() as c:
            assert c.execute(text("SELECT COUNT(*) FROM hourly_meters")).scalar() == 0
        again = client.post("/hourly/meters", headers=hdr,
                            params={"metering_point": "M", "entity_id": site})
        assert (again.status_code, again.json()["detail"]) == (r.status_code,
                                                               r.json()["detail"])
    finally:
        main_mod.app.dependency_overrides.clear()


def test_a_registration_made_and_withdrawn_meanwhile_is_not_called_registered(
        env, monkeypatch):
    """The live-point index refused the row, but the registration it collided with was
    withdrawn before the answer was written: there is no live registration to name, so
    "already registered" is false. The caller is told to repeat the registration, and
    repeating it registers the meter."""
    first = register(env, "M")
    real, calls = reg.live_duplicate, []

    def check(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            return None                    # the check ran before the other commit
        env["client"].post(f"/hourly/meters/{first['id']}/withdraw", headers=env["hdr"],
                           json={"reason": "registered in error"})
        return real(*a, **k)
    monkeypatch.setattr(reg, "live_duplicate", check)
    r = env["client"].post("/hourly/meters", headers=env["hdr"],
                           params={"metering_point": "M"})
    assert len(calls) == 2, "the race was not simulated"
    assert r.status_code == 409, r.text
    assert "is already registered" not in r.json()["detail"], r.text
    assert "no longer live" in r.json()["detail"], r.text
    monkeypatch.setattr(reg, "live_duplicate", real)
    assert register(env, "M")["id"] != first["id"]


# --- the savepoint, on the app's own SQLite engine ---------------------------------------------

def _app_engine_api(tmp_path):
    """The API on a SQLite FILE behind the engine the app builds (database._make_engine,
    the sqlite branch's arguments) and SessionLocal's settings: not the tests' StaticPool."""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app.database import Base, _make_engine
    engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    client = TestClient(main_mod.app)
    made = client.post("/organisations", params={"name": "File"}).json()
    return client, {"X-API-Key": made["api_key"]}, engine


def test_a_refused_import_registers_nothing_even_when_its_loads_were_already_stored(
        tmp_path, monkeypatch):
    """Re-importing a file whose hours are already stored writes no load, so the first
    write is a point's registration, under its savepoint. Under the sqlite3 module's
    default transaction control a SAVEPOINT that opens the transaction COMMITS when
    released: UPA's registration would survive the import's refusal at UPB."""
    try:
        client, hdr, engine = _app_engine_api(tmp_path)
        raw = feed(_day("UPA"), _day("UPB"))
        first = client.post(URL, headers=hdr, params={"grid_region": "GB"},
                            files={"file": ("gb.xml", raw, "application/atom+xml")})
        assert first.status_code == 200, first.text
        real_add = gbr.add

        def add(db, organisation_id, **kw):
            if kw["metering_point"] == POINT + "UPB":
                raise reg.RegisterRefused(400, "refused for the test")
            return real_add(db, organisation_id, **kw)
        monkeypatch.setattr(gbr, "add", add)
        again = client.post(URL, headers=hdr, params={"grid_region": "GB",
                                                      "register_meters": "true"},
                            files={"file": ("gb.xml", raw, "application/atom+xml")})
        assert again.status_code == 400 and "nothing imported or registered" in again.text
        with engine.connect() as c:
            assert c.execute(text("SELECT metering_point FROM hourly_meters")).all() == []
            assert c.execute(text("SELECT COUNT(*) FROM hourly_loads")).scalar() == 48
    finally:
        main_mod.app.dependency_overrides.clear()


def test_the_race_on_the_apps_own_engine_keeps_the_loads_and_one_registration(
        tmp_path, monkeypatch):
    try:
        client, hdr, engine = _app_engine_api(tmp_path)
        other = client.post("/hourly/meters", headers=hdr,
                            params={"metering_point": POINT + "UPA"}).json()
        _import_reads_the_register_before_the_other_commit(monkeypatch, POINT + "UPA")
        _check_runs_before_the_other_commit(monkeypatch, reg)
        r = client.post(URL, headers=hdr, params={"grid_region": "GB",
                                                  "register_meters": "true"},
                        files={"file": ("gb.xml", feed(_day("UPA"), _day("UPB")),
                                        "application/atom+xml")})
        assert r.status_code == 200, r.text
        with engine.connect() as c:
            live = c.execute(text("SELECT id, metering_point FROM hourly_meters WHERE "
                                  "withdrawn_at IS NULL ORDER BY id")).all()
            loads = c.execute(text("SELECT COUNT(*) FROM hourly_loads")).scalar()
        assert [tuple(x) for x in live][0] == (other["id"], POINT + "UPA")
        assert sorted(m for _, m in live) == [POINT + "UPA", POINT + "UPB"]
        assert loads == 48
    finally:
        main_mod.app.dependency_overrides.clear()


# --- the migration ------------------------------------------------------------------------------

def _alembic(db, *args):
    run = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": f"sqlite:///{db}"},
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return run.stderr


def _ddl(db, name):
    with sqlite3.connect(db) as c:
        row = c.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    return " ".join(row[0].split()) if row else None


def test_upgrade_head_builds_the_no_entity_index_with_its_where_clause(tmp_path):
    """`alembic check` does not compare a partial index's WHERE clause, so read it."""
    from sqlalchemy import create_engine
    from sqlalchemy.schema import CreateIndex
    db = tmp_path / "head.db"
    _alembic(db, "upgrade", "head")
    assert _ddl(db, INDEX) == (
        f"CREATE UNIQUE INDEX {INDEX} ON hourly_meters (organisation_id, metering_point) "
        f"WHERE entity_id IS NULL AND withdrawn_at IS NULL")
    model = next(i for i in HourlyMeter.__table__.indexes if i.name == INDEX)
    assert _ddl(db, INDEX) == " ".join(
        str(CreateIndex(model).compile(create_engine("sqlite://"))).split())


def test_the_migration_withdraws_later_duplicates_keeps_the_oldest_and_deletes_nothing(
        tmp_path):
    db = tmp_path / "dups.db"
    _alembic(db, "upgrade", PREVIOUS)
    seeded = [  # id, organisation, entity, point, withdrawn_at
        (1, 1, None, "P", None), (2, 1, None, "P", None), (3, 1, None, "P", "2026-01-01"),
        (4, 1, 1, "P", None), (5, 1, None, "Q", None), (6, 2, None, "P", None),
        (7, 1, None, "P", None)]
    with sqlite3.connect(db) as c:
        c.execute("PRAGMA foreign_keys=ON")
        c.executemany("INSERT INTO organisations (id, name) VALUES (?, ?)",
                      [(1, "A"), (2, "B")])
        c.execute("INSERT INTO reporting_entities (id, organisation_id, name, "
                  "accounting_category) VALUES (1, 1, 'Site', 'subsidiary')")
        c.executemany("INSERT INTO hourly_meters (id, organisation_id, entity_id, "
                      "metering_point, withdrawn_at, created_at) VALUES (?, ?, ?, ?, ?, "
                      "'2026-06-01')", seeded)
    log = _alembic(db, "upgrade", "head")
    assert "withdrew 2 live registration(s)" in log and "ids 2, 7" in log

    with sqlite3.connect(db) as c:
        rows = {r[0]: r[1:] for r in c.execute(
            "SELECT id, withdrawn_at, withdrawal_reason FROM hourly_meters")}
        revs = c.execute("SELECT hourly_meter_id, organisation_id, action, changes, reason, "
                         "actor, actor_user_id, at FROM hourly_meter_revisions "
                         "ORDER BY id").fetchall()
    assert sorted(rows) == [1, 2, 3, 4, 5, 6, 7]                     # nothing deleted
    assert [i for i, (at, _) in rows.items() if at is None] == [1, 4, 5, 6]
    assert rows[3] == ("2026-01-01", None)                           # untouched
    assert [r[0] for r in revs] == [2, 7]
    for meter_id, org, action, changes, why, actor, user, at in revs:
        assert (org, action, actor, user) == (1, "withdrawn", "engine", None)
        assert rows[meter_id] == (at, why)
        assert why.startswith(f"withdrawn by database migration {MIGRATION}, not by a "
                              f"person: a second live registration of metering point 'P'")
        assert "registration id 1, the oldest" in why
        assert json.loads(changes) == {"withdrawn_at": {"before": None, "after": at},
                                       "withdrawal_reason": {"before": None, "after": why}}
    assert _ddl(db, INDEX) is not None

    # The downgrade drops the index and un-withdraws nothing. Named, not "-1": a later
    # migration on top would make "-1" undo that one instead of this.
    _alembic(db, "downgrade", PREVIOUS)
    assert _ddl(db, INDEX) is None
    with sqlite3.connect(db) as c:
        assert [r[0] for r in c.execute(
            "SELECT id FROM hourly_meters WHERE withdrawn_at IS NULL ORDER BY id")] == \
            [1, 4, 5, 6]
        assert c.execute("SELECT COUNT(*) FROM hourly_meter_revisions").fetchone()[0] == 2
    _alembic(db, "upgrade", "head")
    assert _ddl(db, INDEX) is not None

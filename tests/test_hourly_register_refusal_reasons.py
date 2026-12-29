"""Refusals the database makes while a registration is in flight, named for what failed.

Reproduced on 9671389 through the API, the interleaving forced:
  * a Green Button point derived with surrounding space (an href with a space after the
    scheme) and registered meanwhile: the import asked who registered it under the
    unstripped name, found nobody, and answered 500 with every load rolled back;
  * an import whose point met a registration withdrawn before the answer was written:
    500, every load rolled back;
  * POST /hourly/meters for an entity deleted after the check: the database refused the
    row's foreign key, and the answer was 409 "already registered", with nothing
    registered at all;
  * POST /hourly/meters refused by the live-point index for a registration withdrawn
    meanwhile: 409 "already registered", naming a registration no longer live.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import app.services.hourly_meter_register as reg
from app import main as main_mod
from tests.green_button_util import CUSTOMER, URL, feed
from tests.meter_register_util import api, register
from tests.test_green_button_meter_register import _day
from tests.test_hourly_meter_register_race import (
    POINT, _app_engine_api, _check_runs_before_the_other_commit,
    _import_reads_the_register_before_the_other_commit, _live, _loads)


@pytest.fixture
def env():
    yield from api()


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


def test_an_entity_deleted_meanwhile_is_a_404_not_already_registered(
        tmp_path, postgres_engine, monkeypatch):
    """The foreign key refused the row, not a live-point index: nothing is registered, so
    "already registered" was false. The answer is the one a request after the deletion
    gets. On PostgreSQL, where a DELETE made by hand asks for no organisation's lock: the
    check holds one until the registration commits, which on SQLite stops every writer."""
    try:
        _, hdr, engine = _app_engine_api(tmp_path, postgres_engine)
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

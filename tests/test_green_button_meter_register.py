"""A Green Button import says where each point it stored stands in the meter register, and
can register them under the exact string it stored them as.

Reproduced on main (d0682bd) through the API: an organisation with meter HQ registered
imported a Green Button file. The response carried no word about the register; the
report for the day then read `meter_set: register_incomplete`, naming
'utility.example/DataCustodian/espi/1_1/resource/RetailCustomer/9B6C7066/UsagePoint/
5446AF3F', a string the user never typed and had to copy into POST /hourly/meters by
hand (one wrong character: a silent registered meter withholding every total).

Hand-worked figures: residual 0.5 kg/kWh every hour, no certificates. Meter B draws 10
kWh an hour, so a day of B is 24 x 10 x 0.5 = 120.0; the Green Button point draws 1000
Wh = 1 kWh an hour, so a day of it is 24 x 1 x 0.5 = 12.0.

Names that may not exist on main are read with .get(), so on main these tests FAIL.
"""
import logging

import pytest
from sqlalchemy import text

from app.models import HourlyGridIntensity, ReportingEntity
from tests.green_button_util import (
    BASE, RESIDENTIAL, RESIDENTIAL_METER, T0, URL, feed, hourly, read_fixture, reading,
    usage_point,
)
from tests.meter_register_util import D1, D2, api, csv_upload, register, report, rows_for
from tests.test_hourly_meter_register_api import _credential

POINT = BASE.split("://")[1] + "/RetailCustomer/9B6C7066/UsagePoint/"   # + usage point id
REGISTERED, NOT_REGISTERED, OTHER_DATES = (
    "registered", "not_registered", "registered_for_other_dates")
VERIFIED, INCOMPLETE = "verified_against_register", "register_incomplete"
DAY = 86400


@pytest.fixture
def env():
    yield from api()


def _import(env, raw, *, hdr=None, expect=200, **params):
    params.setdefault("grid_region", "GB")
    r = env["client"].post(URL, headers=hdr or env["hdr"], params=params,
                           files={"file": ("gb.xml", raw, "application/atom+xml")})
    assert r.status_code == expect, r.text
    return r.json()


def _day(up_id, wh=1000, start=T0, hours=24):
    return usage_point(up_id, [reading("01", hourly([wh] * hours, start=start))])


def _register_rows(env):
    """(organisation, metering point, entity, active_from, active_to), read with SQL."""
    with env["Session"]() as s:
        return [tuple(r) for r in s.execute(text(
            "SELECT organisation_id, metering_point, entity_id, active_from, active_to "
            "FROM hourly_meters ORDER BY id"))]


def _load_points(env):
    with env["Session"]() as s:
        return sorted({r[0] for r in s.execute(text(
            "SELECT DISTINCT metering_point FROM hourly_loads"))})


def _intensity(env, hours):
    with env["Session"]() as s:
        s.add_all(HourlyGridIntensity(grid_region="GB", hour_start=h, source="T",
                                      kg_co2e_per_kwh_average=0.4,
                                      kg_co2e_per_kwh_residual=0.5) for h in hours)
        s.commit()


def _block(body):
    return body.get("meter_register") or {}


def _standing(body):
    return {p["metering_point"]: p["register"] for p in _block(body).get("points", [])}


# --- standing, with and without a register -----------------------------------------------

def test_with_no_register_each_stored_point_reads_not_registered_and_nothing_warns(env):
    body = _import(env, read_fixture(RESIDENTIAL))
    reg = _block(body)
    assert (reg.get("organisation_has_register"), reg.get("registered_meters")) == (False, 0)
    assert reg["points"] == [{
        "metering_point": RESIDENTIAL_METER, "entity_id": None, "hours_stored": 4,
        "first_hour": "2027-01-01T00:00:00", "last_hour": "2027-01-01T03:00:00",
        "register": NOT_REGISTERED, "registered_by_this_import": False}]
    assert reg["warning"] is None and reg["registered_by_this_import"] == []
    assert "has no meter register" in reg["note"] and "not_verified" in reg["note"]
    assert _register_rows(env) == []


def test_with_a_register_an_unregistered_point_is_named_exactly_with_both_ways_to_register(env):
    register(env, "HQ")
    body = _import(env, read_fixture(RESIDENTIAL))
    reg = _block(body)
    assert reg.get("organisation_has_register") is True and reg["registered_meters"] == 1
    assert _standing(body) == {RESIDENTIAL_METER: NOT_REGISTERED}
    w = reg["warning"]
    assert f"'{RESIDENTIAL_METER}'" in w
    assert "register_meters=true" in w and "POST /hourly/meters?metering_point=" in w
    assert "register_incomplete" in w
    # Reported, not done: nothing was registered without being asked.
    assert [r[1] for r in _register_rows(env)] == ["HQ"]
    # The report agrees with what the import said.
    assert report(env, env["d1"])["hour_coverage"]["meter_set"] == INCOMPLETE


def test_standing_is_judged_against_the_hours_the_import_stored(env):
    """OK: registered, no dates. OLD: last active 2026-12-31. PART: active from
    2027-01-01, but stored 2026-12-31T23:00 and 2027-01-01T00:00. NEW: not registered.
    ENT: registered for an entity, which Green Button load never carries."""
    with env["Session"]() as s:
        e = ReportingEntity(organisation_id=env["org_id"], name="Site",
                            accounting_category="subsidiary")
        s.add(e); s.commit(); entity = e.id
    ids = {"OK": register(env, POINT + "OK")["id"],
           "OLD": register(env, POINT + "OLD", active_to="2026-12-31")["id"],
           "PART": register(env, POINT + "PART", active_from="2027-01-01")["id"]}
    register(env, POINT + "ENT", entity_id=entity)
    body = _import(env, feed(_day("OK", hours=2), _day("OLD", hours=2),
                             _day("PART", start=T0 - 3600, hours=2), _day("NEW", hours=2),
                             _day("ENT", hours=2)))
    points = {p["metering_point"][len(POINT):]: p for p in _block(body).get("points", [])}
    assert {k: p["register"] for k, p in points.items()} == {
        "OK": REGISTERED, "OLD": OTHER_DATES, "PART": OTHER_DATES,
        "NEW": NOT_REGISTERED, "ENT": NOT_REGISTERED}
    assert {k: p.get("hours_outside_active_dates") for k, p in points.items()} == {
        "OK": 0, "OLD": 2, "PART": 1, "NEW": None, "ENT": None}
    assert {k: p["registered_as"]["id"] for k, p in points.items()
            if "registered_as" in p} == ids
    w = _block(body)["warning"]
    for name in ("NEW", "ENT"):
        assert f"'{POINT}{name}'" in w
    assert f"'{POINT}OLD' (register id {ids['OLD']}, active from no recorded start to " \
           f"2026-12-31; 2 of 2 hours stored outside those dates)" in w
    assert "1 of 2 hours stored outside" in w and "/retire" in w
    assert f"'{POINT}OK'" not in w
    assert _block(body)["points_not_registered_for_every_hour_stored"] == 4


def test_each_point_registered_for_other_dates_is_given_the_remedy_for_its_hours(env):
    """On main every such point was told to correct its last active day with /retire,
    while the report for the day said /correct: for hours before a meter's first active
    day, retiring it moves the wrong end. Each point now names its own registration and
    the call for the side its hours fall on."""
    late = register(env, POINT + "LATE", active_from="2027-01-02")["id"]
    old = register(env, POINT + "OLD", active_to="2026-12-31")["id"]
    w = _block(_import(env, feed(_day("LATE"), _day("OLD"))))["warning"]
    early, after = w[w.index(f"'{POINT}LATE'"):w.index(f"'{POINT}OLD'")], \
        w[w.index(f"'{POINT}OLD'"):]
    assert f"correct its first active day (POST /hourly/meters/{late}/correct, " \
           f"active_from)" in early
    assert "/retire" not in early and "active_to" not in early
    assert f"move its last active day (POST /hourly/meters/{old}/retire)" in after
    assert f"clear it (POST /hourly/meters/{old}/correct, active_to: null)" in after
    assert "active_from)" not in after and "{id}" not in w


# --- register_meters=true ------------------------------------------------------------------

def test_register_meters_registers_exactly_the_points_stored_never_a_refused_source(env):
    """UPB's derived name already holds CSV hours, so its whole source is refused; UPA is
    stored. Only UPA is registered, as stored, with no entity."""
    csv_upload(env, rows_for(POINT + "UPB", D1[:2], 5))
    body = _import(env, feed(_day("UPA"), _day("UPB")), register_meters="true",
                   active_from="2027-01-01")
    assert [s["metering_point"] for s in body["refused_sources"]] == [POINT + "UPB"]
    assert body["metering_points"] == [POINT + "UPA"]
    reg = _block(body)
    assert reg.get("registered_by_this_import") == [POINT + "UPA"]
    assert _standing(body) == {POINT + "UPA": REGISTERED}
    assert reg["points"][0]["registered_by_this_import"] is True
    assert _register_rows(env) == [(env["org_id"], POINT + "UPA", None, "2027-01-01", None)]
    # With a start given, nothing warns about earlier periods.
    assert "no active_from" not in (reg["warning"] or "")


@pytest.mark.parametrize("raw", [
    feed(usage_point("UP1", [reading("02", hourly([300, 450]), flowDirection=19)])),
    feed(_day("UPB")),
], ids=["reverse_flow_only", "every_source_refused"])
def test_a_refused_file_registers_nothing(env, raw):
    csv_upload(env, rows_for(POINT + "UPB", D1[:2], 5))
    r = env["client"].post(URL, headers=env["hdr"],
                           params={"grid_region": "GB", "register_meters": "true"},
                           files={"file": ("gb.xml", raw, "application/atom+xml")})
    assert r.status_code == 422, r.text
    assert _register_rows(env) == []
    assert _load_points(env) == [POINT + "UPB"]


def test_an_already_registered_point_is_reported_never_a_409(env):
    mine = register(env, RESIDENTIAL_METER, label="Home", active_from="2026-06-01")
    for _ in range(2):
        body = _import(env, read_fixture(RESIDENTIAL), register_meters="true")
        reg = _block(body)
        assert reg.get("registered_by_this_import") == []
        [point] = reg["points"]
        assert (point["register"], point["registered_by_this_import"]) == (REGISTERED, False)
        assert point["registered_as"]["id"] == mine["id"]
        assert point["registered_as"]["label"] == "Home"
    assert _register_rows(env) == [
        (env["org_id"], RESIDENTIAL_METER, None, "2026-06-01", None)]


def test_a_409_from_the_register_is_reported_on_the_point_not_raised(env, monkeypatch):
    """A live row registered between the import's read of the register and its write
    (simulated by hiding the row from the reader), which the writer refuses as a
    duplicate: the import succeeds and says so per point."""
    import app.services.green_button_register as gbr
    register(env, "HQ")
    register(env, RESIDENTIAL_METER)
    real = gbr.registered_rows
    monkeypatch.setattr(gbr, "registered_rows", lambda db, org: [
        m for m in real(db, org) if m.metering_point != RESIDENTIAL_METER])
    body = _import(env, read_fixture(RESIDENTIAL), register_meters="true")
    [point] = _block(body)["points"]
    assert point["register"] == NOT_REGISTERED
    assert "is already registered" in point["registration_refused"]
    assert "registration refused" in _block(body)["warning"]
    assert len(_register_rows(env)) == 2


@pytest.mark.parametrize("bad", ["", "2027-1-1", "20270101", "2027-W01-1",
                                 "2027-01-01T00:00:00", "2027-02-30"])
def test_active_from_is_validated_as_the_register_validates_it(env, bad):
    r = env["client"].post(URL, headers=env["hdr"], params={
        "grid_region": "GB", "register_meters": "true", "active_from": bad},
        files={"file": ("gb.xml", read_fixture(RESIDENTIAL), "application/atom+xml")})
    assert r.status_code == 400, r.text
    assert "active_from must be a date written YYYY-MM-DD" in r.json()["detail"]
    assert _register_rows(env) == [] and _load_points(env) == []


def test_active_from_without_register_meters_is_refused(env):
    r = env["client"].post(URL, headers=env["hdr"], params={
        "grid_region": "GB", "active_from": "2027-01-01"},
        files={"file": ("gb.xml", read_fixture(RESIDENTIAL), "application/atom+xml")})
    assert r.status_code == 400 and "register_meters=true" in r.json()["detail"]
    assert _register_rows(env) == [] and _load_points(env) == []


def test_an_active_from_after_the_load_it_would_register_is_refused_whole(env):
    """The file stores 2027-01-01 hours; a meter active from the 2nd would be inactive for
    its own load. Nothing is stored and nothing registered."""
    r = env["client"].post(URL, headers=env["hdr"], params={
        "grid_region": "GB", "register_meters": "true", "active_from": "2027-01-02"},
        files={"file": ("gb.xml", read_fixture(RESIDENTIAL), "application/atom+xml")})
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail.startswith("nothing imported or registered: active_from 2027-01-02")
    assert f"'{RESIDENTIAL_METER}' from 2027-01-01" in detail
    assert _register_rows(env) == [] and _load_points(env) == []


# --- what the report then reads ------------------------------------------------------------

def _b_on_both_days_and_the_import_on_d2(env, **params):
    register(env, "B")
    csv_upload(env, rows_for("B", D1 + D2, 10))
    _intensity(env, D1 + D2)
    return _import(env, feed(_day("GB1", start=T0 + DAY)), register_meters="true",
                   **params)


def test_registered_with_no_start_the_point_withholds_an_earlier_period_and_says_so(env):
    body = _b_on_both_days_and_the_import_on_d2(env)
    w = _block(body).get("warning") or ""
    assert f"Registered by this import with no active_from: '{POINT}GB1' (first hour " \
           f"stored 2027-01-02T00:00:00)" in w
    assert "EVERY period before" in w and "withheld" in w

    d2 = report(env, env["d2"])
    assert d2["hour_coverage"]["meter_set"] == VERIFIED
    assert d2["emissions"]["hourly_market_based_kg_co2e"] == 132.0     # 120.0 + 12.0
    d1 = report(env, env["d1"])
    assert d1["hour_coverage"]["meter_set"] == VERIFIED
    assert d1["emissions"]["hourly_market_based_kg_co2e"] is None
    assert f"meter '{POINT}GB1'" in d1["emissions"]["coverage_reason"]


def test_registered_with_its_start_an_earlier_period_is_not_withheld(env):
    """The control: the same import with active_from 2027-01-02. D1 does not expect it."""
    body = _b_on_both_days_and_the_import_on_d2(env, active_from="2027-01-02")
    assert _standing(body) == {POINT + "GB1": REGISTERED}
    assert "no active_from" not in (_block(body).get("warning") or "")
    d1 = report(env, env["d1"])
    assert (d1["hour_coverage"]["meter_set"],
            d1["emissions"]["hourly_market_based_kg_co2e"]) == (VERIFIED, 120.0)
    d2 = report(env, env["d2"])
    assert (d2["hour_coverage"]["meter_set"],
            d2["emissions"]["hourly_market_based_kg_co2e"]) == (VERIFIED, 132.0)


def test_the_import_that_creates_the_register_says_what_that_changes(env):
    csv_upload(env, rows_for("B", D1, 10))
    body = _import(env, feed(_day("GB1")), register_meters="true", active_from="2027-01-01")
    reg = _block(body)
    assert (reg.get("organisation_has_register"),
            reg.get("register_created_by_this_import")) == (True, True)
    assert "This import created the organisation's meter register" in reg["warning"]
    # B has load and is not registered: the day's meter set is no longer verified.
    assert report(env, env["d1"])["hour_coverage"]["meter_set"] == INCOMPLETE


# --- tenancy and the write gate ------------------------------------------------------------

def test_another_organisations_register_is_never_read_or_written(env):
    other = {"X-API-Key": env["client"].post(
        "/organisations", params={"name": "Other"}).json()["api_key"]}
    theirs = register(env, RESIDENTIAL_METER, hdr=other)
    body = _import(env, read_fixture(RESIDENTIAL))
    assert _block(body).get("organisation_has_register") is False
    assert _standing(body) == {RESIDENTIAL_METER: NOT_REGISTERED}

    body = _import(env, read_fixture(RESIDENTIAL), register_meters="true")
    assert _block(body)["registered_by_this_import"] == [RESIDENTIAL_METER]
    rows = _register_rows(env)
    assert [(r[0] == env["org_id"], r[1]) for r in rows] == [
        (False, RESIDENTIAL_METER), (True, RESIDENTIAL_METER)]
    # Theirs is untouched, and their own import reads their own row.
    body = _import(env, read_fixture(RESIDENTIAL), hdr=other, register_meters="true")
    [point] = _block(body)["points"]
    assert (point["register"], point["registered_as"]["id"]) == (REGISTERED, theirs["id"])
    assert len(_register_rows(env)) == 2


def test_the_import_keeps_its_write_gate_and_logs_who_registered(env, caplog):
    """Switching the endpoint to current_principal changes no gate: a member's write token
    imports and registers; a read token and an auditor's are 403; no key is 401."""
    raw = read_fixture(RESIDENTIAL)
    for hdr in (_credential(env, "ro", scopes="read"),
                _credential(env, "aud", scopes="write", role="auditor")):
        _import(env, raw, hdr=hdr, expect=403, register_meters="true")
    assert env["client"].post(URL, params={"grid_region": "GB"}, files={
        "file": ("gb.xml", raw, "application/atom+xml")}).status_code == 401
    assert _register_rows(env) == [] and _load_points(env) == []

    with caplog.at_level(logging.INFO, logger="app.hourly_meters"):
        _import(env, raw, hdr=_credential(env, "mem", scopes="write", role="member"),
                register_meters="true")
    logged = [(r.fields.get("actor"), r.fields.get("via")) for r in caplog.records
              if r.name == "app.hourly_meters" and r.message == "hourly meter registered"]
    assert logged == [("user:mem@acme.test", "green_button_import")]
    assert [r[1] for r in _register_rows(env)] == [RESIDENTIAL_METER]


# --- with the register's history and withdrawal (hourly_meter_corrections) -----------------

def _history(env, meter_id):
    r = env["client"].get(f"/hourly/meters/{meter_id}/history", headers=env["hdr"])
    assert r.status_code == 200, r.text
    return r.json()


def test_a_meter_registered_by_an_import_has_a_complete_history_naming_who_and_how(env):
    """One `registered` revision, with the actor AND the user id, and a reason that says a
    Green Button import registered it. POST /hourly/meters writes exactly one too."""
    member = _credential(env, "mem", scopes="write", role="member")
    body = _import(env, read_fixture(RESIDENTIAL), hdr=member, register_meters="true",
                   active_from="2027-01-01")
    [point] = _block(body).get("points", [{}])
    h = _history(env, point["registered_as"]["id"])
    assert (h["history_complete"], h["history_incomplete_reason"]) == (True, None)
    [rev] = h["revisions"]
    with env["Session"]() as s:
        uid = s.execute(text("SELECT id FROM users WHERE email = 'mem@acme.test'")).scalar()
    assert (rev["action"], rev["actor"], rev["actor_user_id"]) == (
        "registered", "user:mem@acme.test", uid)
    assert rev["reason"].startswith("registered by a Green Button import")
    assert "file 'gb.xml'" in rev["reason"]
    assert rev["changes"] == {
        "metering_point": {"before": None, "after": RESIDENTIAL_METER},
        "active_from": {"before": None, "after": "2027-01-01"}}

    by_hand = register(env, "HQ")
    [rev] = _history(env, by_hand["id"])["revisions"]
    assert (rev["action"], rev["actor"], rev["reason"]) == ("registered", "org_key", None)


def test_a_withdrawn_meter_is_absent_and_its_point_is_registered_again_as_a_new_meter(env):
    hq = register(env, "HQ")
    old = register(env, RESIDENTIAL_METER)
    r = env["client"].post(f"/hourly/meters/{old['id']}/withdraw", headers=env["hdr"],
                           json={"reason": "registered against the wrong site"})
    assert r.status_code == 200, r.text

    body = _import(env, read_fixture(RESIDENTIAL))
    reg = _block(body)
    assert _standing(body) == {RESIDENTIAL_METER: NOT_REGISTERED}
    assert "registered_as" not in reg["points"][0] and reg["registered_meters"] == 1
    assert f"'{RESIDENTIAL_METER}'" in reg["warning"]
    assert report(env, env["d1"])["hour_coverage"]["meter_set"] == INCOMPLETE

    body = _import(env, read_fixture(RESIDENTIAL), register_meters="true")
    [point] = _block(body)["points"]
    assert (point["register"], point["registered_by_this_import"]) == (REGISTERED, True)
    new = point["registered_as"]["id"]
    assert new not in (hq["id"], old["id"])
    with env["Session"]() as s:
        rows = [tuple(r) for r in s.execute(text(
            "SELECT id, metering_point, withdrawn_at IS NOT NULL FROM hourly_meters "
            "ORDER BY id"))]
    assert rows == [(hq["id"], "HQ", 0), (old["id"], RESIDENTIAL_METER, 1),
                    (new, RESIDENTIAL_METER, 0)]
    assert _history(env, new)["history_complete"] is True
    assert report(env, env["d1"])["hour_coverage"]["meter_set"] == VERIFIED

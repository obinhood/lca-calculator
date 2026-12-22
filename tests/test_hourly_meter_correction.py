"""Correcting and withdrawing a meter registration, and the history of every change.

The register decides whether an hourly total is published, but on main a registration
could not be corrected. Reproduced on main through the API: load stored under point "7",
the meter registered as "007". The register matches exactly, so "007" is silent in every
period and withholds every total, and "7" is flagged as not registered. There was no
correction endpoint (POST /hourly/meters/{id}/correct is 404 on main), re-registering "7"
left "007" silent, and the only way to publish was a false retirement date. Nothing
recorded who registered a meter or what a field held before it changed.

Hand-worked figures: residual 0.5 kg/kWh every hour, no certificates, so a full day at
100 kWh an hour is 24 x 100 x 0.5 = 1200.0.
"""
import importlib.util
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app import main as main_mod
from app.models import ApiToken, HourlyGridIntensity, ReportingEntity, User
from tests.meter_register_util import (
    D1, D2, api, csv_upload, register, report, retire, rows_for,
)

FULL = 1200.0
URL = "/hourly/meters"
VERIFIED, INCOMPLETE = "verified_against_register", "register_incomplete"


@pytest.fixture
def env():
    yield from api()


def _intensity(env, hours):
    with env["Session"]() as s:
        s.add_all(HourlyGridIntensity(grid_region="GB", hour_start=h, source="T",
                                      kg_co2e_per_kwh_average=0.4,
                                      kg_co2e_per_kwh_residual=0.5) for h in hours)
        s.commit()


def _load(env, *points, days=(D1, D2)):
    csv_upload(env, [r for p in points for d in days for r in rows_for(p, d, 100)])
    _intensity(env, [h for d in days for h in d])


def correct(env, meter_id, body, *, hdr=None, expect=200, params=None):
    r = env["client"].post(f"{URL}/{meter_id}/correct", headers=hdr or env["hdr"],
                           json=body, params=params)
    assert r.status_code == expect, r.text
    return r.json()


def withdraw(env, meter_id, reason="registered in error", *, hdr=None, expect=200):
    r = env["client"].post(f"{URL}/{meter_id}/withdraw", headers=hdr or env["hdr"],
                           json=None if reason is None else {"reason": reason})
    assert r.status_code == expect, r.text
    return r.json()


def history(env, meter_id, *, hdr=None, expect=200):
    r = env["client"].get(f"{URL}/{meter_id}/history", headers=hdr or env["hdr"])
    assert r.status_code == expect, r.text
    return r.json()


def total(env, period):
    return report(env, env[period])["emissions"]["hourly_market_based_kg_co2e"]


def _snapshot(env):
    """Every stored registration and revision, read with SQL."""
    with env["Session"]() as s:
        return ([tuple(r) for r in s.execute(text("SELECT * FROM hourly_meters ORDER BY id"))],
                [tuple(r) for r in s.execute(text(
                    "SELECT * FROM hourly_meter_revisions ORDER BY id"))])


def _credential(env, secret, *, scopes, role=None):
    with env["Session"]() as s:
        uid = None
        if role is not None:
            u = User(organisation_id=env["org_id"], email=f"{secret}@acme.test",
                     role=role, status="active")
            s.add(u); s.commit(); uid = u.id
        s.add(ApiToken(organisation_id=env["org_id"], user_id=uid, label=secret,
                       token_hash=main_mod._hash_key(secret), scopes=scopes,
                       expires_at=(datetime.now(timezone.utc)
                                   + timedelta(days=30)).isoformat()))
        s.commit()
    return {"X-API-Key": secret}, uid


def _entity(env, organisation_id):
    with env["Session"]() as s:
        e = ReportingEntity(organisation_id=organisation_id, name="Site",
                            accounting_category="subsidiary")
        s.add(e); s.commit()
        return e.id


def _without_request_id(body):
    return {k: v for k, v in body.items() if k != "request_id"} | (
        {"error": {k: v for k, v in body["error"].items() if k != "request_id"}}
        if isinstance(body.get("error"), dict) else {})


# --- the defect, and the remedies -------------------------------------------------------

def test_a_mistyped_point_withholds_the_total_and_correcting_it_publishes(env):
    _load(env, "7", days=(D2,))
    typo = register(env, "007")
    body = report(env, env["d2"])
    reg = body["hour_coverage"]["meter_register"]
    assert body["emissions"]["hourly_market_based_kg_co2e"] is None
    assert reg["status"] == INCOMPLETE
    assert [m["id"] for m in reg["expected_without_load_data"]] == [typo["id"]]
    assert "/hourly/meters/{id}/correct" in body["emissions"]["coverage_reason"]

    fixed = correct(env, typo["id"], {"metering_point": "7", "reason": "typo: load says 7"})
    assert fixed["changes"] == {"metering_point": {"before": "007", "after": "7"}}
    assert (fixed["id"], fixed["metering_point"]) == (typo["id"], "7")
    body = report(env, env["d2"])
    assert body["emissions"]["hourly_market_based_kg_co2e"] == FULL
    assert body["emissions"]["coverage_reason"] is None
    assert body["hour_coverage"]["meter_register"]["status"] == VERIFIED


def test_un_retiring_makes_a_later_period_expect_the_meter_again(env):
    _load(env, "A")
    register(env, "A")
    b = register(env, "B")
    retired = retire(env, b["id"], "2027-01-01")
    assert total(env, "d2") == FULL

    back = correct(env, b["id"], {"active_to": None, "reason": "retired the wrong meter"})
    assert (back["active_to"], back["retired_at"]) == (None, None)
    assert back["changes"] == {
        "active_to": {"before": "2027-01-01", "after": None},
        "retired_at": {"before": retired["retired_at"], "after": None}}
    d2 = report(env, env["d2"])
    assert d2["emissions"]["hourly_market_based_kg_co2e"] is None
    assert [(m["metering_point"], m["hours_present"]) for m in
            d2["hour_coverage"]["meters"]] == [("B", 0), ("A", 24)]


def test_correcting_active_from_moves_which_periods_expect_the_meter(env):
    _load(env, "A")
    register(env, "A")
    b = register(env, "B", active_from="2027-01-01")
    assert total(env, "d1") is None and total(env, "d2") is None

    correct(env, b["id"], {"active_from": "2027-01-03", "reason": "commissioned on the 3rd"})
    assert total(env, "d1") == FULL and total(env, "d2") == FULL
    correct(env, b["id"], {"active_from": "2027-01-02", "reason": "on the 2nd after all"})
    assert total(env, "d1") == FULL and total(env, "d2") is None


def test_withdrawing_removes_the_meter_from_every_period_and_frees_its_point(env):
    _load(env, "A")
    csv_upload(env, rows_for("C", D2, 0))
    register(env, "A")
    b = register(env, "B")
    c = register(env, "C", active_to="2026-12-31")
    assert total(env, "d1") is None and total(env, "d2") is None
    reg = report(env, env["d2"])["hour_coverage"]["meter_register"]
    assert [f["register"] for f in reg["with_load_not_in_register"]] == [
        "registered_for_other_dates"]

    gone = withdraw(env, b["id"], "not our meter: the neighbour's")
    assert (gone["withdrawn_at"], gone["withdrawal_reason"]) == (
        gone["changes"]["withdrawn_at"]["after"], "not our meter: the neighbour's")
    withdraw(env, c["id"], "duplicate of A under another spelling")
    assert total(env, "d1") == FULL
    d2 = report(env, env["d2"])["hour_coverage"]
    assert d2["meter_register"]["registered_meters"] == 1
    # C's load is judged as if C had never been registered, not as other dates.
    assert [(m["metering_point"], m["register"]) for m in d2["meters"]] == [
        ("A", "expected"), ("C", "not_registered")]

    listed = {m["id"]: m for m in env["client"].get(URL, headers=env["hdr"]).json()["items"]}
    assert listed[b["id"]]["withdrawal_reason"] == "not our meter: the neighbour's"
    assert listed[b["id"]]["withdrawn_at"] is not None and len(listed) == 3
    again = register(env, "B")
    assert again["id"] != b["id"]
    assert total(env, "d1") is None
    # With an entity the database's own unique index decides, and a withdrawn row
    # holds no key there either.
    ent = _entity(env, env["org_id"])
    first = register(env, "E", entity_id=ent)
    register(env, "E", entity_id=ent, expect=409)
    withdraw(env, first["id"])
    assert register(env, "E", entity_id=ent)["entity_id"] == ent
    with env["Session"]() as s:
        assert s.execute(text("SELECT COUNT(*) FROM hourly_meters")).scalar() == 6


def test_with_every_meter_withdrawn_there_is_no_register(env):
    _load(env, "A", days=(D2,))
    b = register(env, "B")
    withdraw(env, b["id"])
    reg = report(env, env["d2"])["hour_coverage"]["meter_register"]
    assert (reg["status"], reg["registered_meters"]) == ("not_verified", 0)
    assert reg["register_last_changed_at"] is not None


# --- refusals ---------------------------------------------------------------------------

@pytest.mark.parametrize("body, params, status, needle", [
    (None, None, 400, "reason is required"),
    ({"label": "x"}, None, 400, "reason is required"),
    ({"reason": "   ", "label": "x"}, None, 400, "reason is required"),
    ({"reason": "r"}, None, 400, "nothing would change"),
    ({"reason": "r", "metering_point": " A "}, None, 400, "nothing would change"),
    ({"reason": "r", "active_from": "2027-01-10"}, None, 400, "nothing would change"),
    ({"reason": "r", "active_to": "2027-01-09"}, None, 400, "active_to is before active_from"),
    ({"reason": "r", "active_from": "2027-02-01", "active_to": "2027-01-31"}, None, 400,
     "active_to is before active_from"),
    ({"reason": "r", "active_from": "20270101"}, None, 400, "YYYY-MM-DD"),
    ({"reason": "r", "metering_point": None}, None, 400, "cannot be cleared"),
    ({"reason": "r", "metering_point": "   "}, None, 400, "metering_point is required"),
    ({"reason": "r", "metering_point": "x" * 1025}, None, 400, "at most 1024"),
    ({"reason": "r", "label": "y" * 201}, None, 400, "at most 200"),
    ({"reason": "r", "metering_point": "B"}, None, 409, "already registered (id {n})"),
    ({"reason": "r", "entity_id": "{theirs}"}, None, 404, "entity not found"),
    ({"reason": "r", "entity_id": "5"}, None, 422, "entity_id"),
    ({"reason": "r", "colour": "red"}, None, 422, "colour"),
    ({"reason": "r"}, {"metering_point": "Z"}, 400, "in the JSON body"),
    ({"metering_point": "Z"}, {"reason": "r"}, 400, "moved to the request body"),
])
def test_a_refused_correction_changes_nothing(env, body, params, status, needle):
    m = register(env, "A", active_from="2027-01-10")
    n = register(env, "B")
    theirs = _entity(env, env["client"].post("/organisations",
                                             params={"name": "Other"}).json()["id"])
    if body and body.get("entity_id") == "{theirs}":
        body = {**body, "entity_id": theirs}
    before = _snapshot(env)
    got = correct(env, m["id"], body, params=params, expect=status)
    assert needle.format(n=n["id"]) in str(got), got
    assert _snapshot(env) == before


def test_a_withdrawn_meter_refuses_everything_and_changes_nothing(env):
    w = register(env, "W")
    withdraw(env, w["id"])
    before = _snapshot(env)
    for got in (correct(env, w["id"], {"reason": "r", "label": "x"}, expect=409),
                withdraw(env, w["id"], expect=409),
                retire(env, w["id"], "2027-01-01", expect=409)):
        assert "was withdrawn on" in got["detail"] and "final" in got["detail"]
    assert _snapshot(env) == before
    x = register(env, "X")
    before = _snapshot(env)
    for bad in (None, "  "):
        assert "reason is required" in withdraw(env, x["id"], bad, expect=400)["detail"]
    assert _snapshot(env) == before


def test_another_organisations_meter_is_404_and_its_register_is_untouched(env):
    other = {"X-API-Key": env["client"].post(
        "/organisations", params={"name": "Other"}).json()["api_key"]}
    theirs = register(env, "007", hdr=other)
    mine = register(env, "007")
    missing = max(theirs["id"], mine["id"]) + 100
    before = _snapshot(env)
    for call in (lambda i: correct(env, i, {"reason": "r", "metering_point": "7"},
                                   expect=404),
                 lambda i: withdraw(env, i, expect=404),
                 lambda i: history(env, i, expect=404)):
        a, b = call(theirs["id"]), call(missing)
        assert _without_request_id(a) == _without_request_id(b)
    assert _snapshot(env) == before
    assert [i["id"] for i in env["client"].get(URL, headers=other).json()["items"]] == [
        theirs["id"]]
    assert history(env, theirs["id"], hdr=other)["revision_count"] == 1


# --- absent, null, value ----------------------------------------------------------------

def test_absent_null_and_a_value_are_three_different_requests(env):
    ent = _entity(env, env["org_id"])
    m = register(env, "A", entity_id=ent, label="Site", active_from="2027-01-01")
    retire(env, m["id"], "2027-01-31")

    got = correct(env, m["id"], {"reason": "renamed", "label": "Depot"})
    assert set(got["changes"]) == {"label"}
    assert (got["entity_id"], got["active_from"], got["active_to"]) == (
        ent, "2027-01-01", "2027-01-31")
    got = correct(env, m["id"], {"reason": "not that entity's", "entity_id": None})
    assert set(got["changes"]) == {"entity_id"}
    assert (got["entity_id"], got["label"]) == (None, "Depot")
    got = correct(env, m["id"], {"reason": "never retired", "active_to": None})
    assert set(got["changes"]) == {"active_to", "retired_at"}
    assert (got["active_to"], got["retired_at"], got["active_from"]) == (
        None, None, "2027-01-01")
    got = correct(env, m["id"], {"reason": "no start known", "active_from": None,
                                 "label": None})
    assert got["changes"] == {"active_from": {"before": "2027-01-01", "after": None},
                              "label": {"before": "Depot", "after": None}}
    got = correct(env, m["id"], {"reason": "retired after all", "active_to": "2027-02-28"})
    assert got["changes"]["retired_at"]["before"] is None
    assert got["retired_at"] == got["changes"]["retired_at"]["after"] is not None


# --- the history ------------------------------------------------------------------------

def test_the_history_records_who_changed_what_before_and_after(env):
    member, member_id = _credential(env, "mem", scopes="write", role="member")
    reader, _ = _credential(env, "ro", scopes="read")
    auditor, _ = _credential(env, "aud", scopes="write", role="auditor")
    m = register(env, "007", hdr=member, active_from="2027-01-01")
    for hdr in (reader, auditor):
        correct(env, m["id"], {"reason": "r", "label": "x"}, hdr=hdr, expect=403)
        withdraw(env, m["id"], hdr=hdr, expect=403)
    retired = retire(env, m["id"], "2027-01-31")
    fixed = correct(env, m["id"], {"metering_point": "7", "reason": "typo"}, hdr=member)
    gone = withdraw(env, m["id"], "registered twice", hdr=member)

    h = history(env, m["id"], hdr=reader)
    assert (h["history_complete"], h["history_incomplete_reason"]) == (True, None)
    revs = h["revisions"]
    assert [r["action"] for r in revs] == ["registered", "retired", "corrected", "withdrawn"]
    assert [r["actor"] for r in revs] == [
        "user:mem@acme.test", "org_key", "user:mem@acme.test", "user:mem@acme.test"]
    assert [r["actor_user_id"] for r in revs] == [member_id, None, member_id, member_id]
    assert [r["reason"] for r in revs] == [None, None, "typo", "registered twice"]
    assert revs[0]["changes"] == {"metering_point": {"before": None, "after": "007"},
                                  "active_from": {"before": None, "after": "2027-01-01"}}
    assert revs[1]["changes"] == {
        "active_to": {"before": None, "after": "2027-01-31"},
        "retired_at": {"before": None, "after": retired["retired_at"]}}
    assert revs[2]["changes"] == fixed["changes"] == {
        "metering_point": {"before": "007", "after": "7"}}
    assert revs[3]["changes"] == gone["changes"]
    assert [r["id"] for r in revs[1:]] == [retired["revision_id"], fixed["revision_id"],
                                           gone["revision_id"]]
    assert [r["at"] for r in revs] == sorted(r["at"] for r in revs)
    assert h["meter"]["withdrawn_at"] == revs[3]["at"]


def test_the_report_says_it_reads_the_register_as_it_stands_now(env):
    _load(env, "A", days=(D2,))
    reg = report(env, env["d2"])["hour_coverage"]["meter_register"]
    assert (reg["register_read_as"], reg["register_last_changed_at"]) == (
        "as_it_stands_now", None)
    m = register(env, "A")
    first = history(env, m["id"])["revisions"][0]["at"]
    assert report(env, env["d2"])["hour_coverage"]["meter_register"][
        "register_last_changed_at"] == first
    fixed = correct(env, m["id"], {"label": "Depot", "reason": "named"})
    reg = report(env, env["d2"])["hour_coverage"]["meter_register"]
    assert reg["register_last_changed_at"] == history(env, m["id"])["revisions"][-1]["at"]
    assert fixed["revision_id"] == history(env, m["id"])["revisions"][-1]["id"]
    assert "past periods included" in reg["register_read_note"]
    assert "GET /hourly/meters/{id}/history" in reg["register_read_note"]


def test_revisions_are_a_classified_exported_tenant_table(env):
    from app.database import Base
    from app.services import lifecycle as L
    assert "hourly_meter_revisions" in L.TENANT_DIRECT
    assert "hourly_meter_revisions" in L.EXPORT_TABLES
    L.assert_tables_classified(Base.metadata)
    mine = register(env, "A")
    register(env, "Z", hdr={"X-API-Key": env["client"].post(
        "/organisations", params={"name": "Other"}).json()["api_key"]})
    body = env["client"].get("/organisations/export", headers=env["hdr"]).json()
    assert [(r["hourly_meter_id"], r["action"]) for r in
            body["data"]["hourly_meter_revisions"]] == [(mine["id"], "registered")]


# --- a meter registered before the history existed: the real migration ---------------------

def _migration(revision):
    path = next(pathlib.Path("migrations/versions").glob(f"{revision}_*.py"))
    spec = importlib.util.spec_from_file_location(f"m{revision}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_meter_registered_before_the_history_says_its_history_is_incomplete():
    """The register as b1e796ceaf56 built it, one meter registered and retired under it,
    then the real upgrade(): nothing is back-filled, the history says it is incomplete,
    the index the migration builds is the model's, and the downgrade puts the constraint
    back after deleting what it cannot represent."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from sqlalchemy.schema import CreateIndex

    from app.database import Base
    from app.models import HourlyMeter

    old, new = _migration("b1e796ceaf56"), _migration("22339abf9505")
    assert new.down_revision == "b1e796ceaf56"
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[
        t for n, t in Base.metadata.tables.items()
        if n not in ("hourly_meters", "hourly_meter_revisions")])

    def migrate(step):
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                step()

    def ddl(name):
        with engine.connect() as conn:
            return conn.execute(text("SELECT sql FROM sqlite_master WHERE name = :n"),
                                {"n": name}).scalar()

    migrate(old.upgrade)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app)
        made = c.post("/organisations", params={"name": "Legacy"}).json()
        hdr = {"X-API-Key": made["api_key"]}
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO hourly_meters (organisation_id, metering_point, created_at, "
                "active_to, retired_at) VALUES (:o, '007', '2026-12-10T09:00:00+00:00', "
                "'2027-06-30', '2026-12-11T09:00:00+00:00')"), {"o": made["id"]})
        migrate(new.upgrade)
        model_index = next(i for i in HourlyMeter.__table__.indexes
                           if i.name == "uq_hourly_meter_live_point")
        assert " ".join(ddl("uq_hourly_meter_live_point").split()) == " ".join(
            str(CreateIndex(model_index).compile(engine)).split())
        assert "WHERE withdrawn_at IS NULL" in ddl("uq_hourly_meter_live_point")

        [legacy] = c.get(URL, headers=hdr).json()["items"]
        h = c.get(f"{URL}/{legacy['id']}/history", headers=hdr).json()
        assert (h["history_complete"], h["revisions"]) == (False, [])
        why = h["history_incomplete_reason"]
        assert why.startswith("Incomplete: this meter was registered (created_at "
                              "2026-12-10T09:00:00+00:00) before the register kept")
        assert "Who registered it" in why and "none is inferred" in why
        # With no revision at all, the register still says when it last changed: the
        # retirement stamped on the row, never "never".
        from app.services.hourly_meter_register import last_changed_at
        with Session() as s:
            assert last_changed_at(s, made["id"]) == "2026-12-11T09:00:00+00:00"

        fixed = c.post(f"{URL}/{legacy['id']}/correct", headers=hdr,
                       json={"metering_point": "7", "reason": "typo"})
        assert fixed.status_code == 200, fixed.text
        h = c.get(f"{URL}/{legacy['id']}/history", headers=hdr).json()
        assert h["history_complete"] is False
        assert [r["action"] for r in h["revisions"]] == ["corrected"]
        assert f"the first revision below ({h['revisions'][0]['at']})" in \
            h["history_incomplete_reason"]

        # The migrated index is partial: a withdrawn registration holds no key, with an
        # entity, where the database itself decides.
        with Session() as s:
            e = ReportingEntity(organisation_id=made["id"], name="Site",
                                accounting_category="subsidiary")
            s.add(e); s.commit()
            ent = e.id
        first = c.post(URL, headers=hdr, params={"metering_point": "E", "entity_id": ent})
        c.post(f"{URL}/{first.json()['id']}/withdraw", headers=hdr, json={"reason": "r"})
        again = c.post(URL, headers=hdr, params={"metering_point": "E", "entity_id": ent})
        assert again.status_code == 200, again.text

        migrate(new.downgrade)
        with engine.connect() as conn:
            left = [tuple(r) for r in conn.execute(text(
                "SELECT id, metering_point FROM hourly_meters ORDER BY id"))]
        assert left == [(legacy["id"], "7"), (again.json()["id"], "E")]
        assert ddl("hourly_meter_revisions") is None
        assert "CONSTRAINT uq_hourly_meter_point UNIQUE" in ddl("hourly_meters")
    finally:
        main_mod.app.dependency_overrides.clear()

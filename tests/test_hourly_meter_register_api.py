"""The meter register's endpoints: who may write, what a stranger sees, what is refused,
and that the table is classified and exported like every other tenant table."""
import re
from datetime import datetime, timedelta, timezone

import pytest

from sqlalchemy import text

from app import main as main_mod
from app.database import Base
from app.models import ApiToken, ReportingEntity, User
from app.services import lifecycle as L
from tests.meter_register_util import api, register, retire

URL = "/hourly/meters"


@pytest.fixture
def env():
    yield from api()


def _credential(env, secret, *, scopes, role=None):
    """A token for a user of `role` (or no user), stored directly."""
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
    return {"X-API-Key": secret}


def _other_tenant(env):
    return {"X-API-Key": env["client"].post(
        "/organisations", params={"name": "Other"}).json()["api_key"]}


def _stored(env):
    """Read with SQL, not the model, so this file collects on a tree without it."""
    with env["Session"]() as s:
        return [tuple(r) for r in s.execute(text(
            "SELECT organisation_id, metering_point, active_to FROM hourly_meters "
            "ORDER BY id"))]


def _without_request_id(body):
    return {k: v for k, v in body.items() if k != "request_id"} | (
        {"error": {k: v for k, v in body["error"].items() if k != "request_id"}}
        if isinstance(body.get("error"), dict) else {})


# --- authorisation ---------------------------------------------------------------------------

def test_the_register_takes_the_same_gate_as_the_other_hourly_writes(env):
    """A member's write token may register and retire, as it may upload load. A read
    token and an auditor's token (whatever its scope) are 403; no key is 401."""
    member = _credential(env, "mem", scopes="write", role="member")
    m = register(env, "A", hdr=member)
    assert retire(env, m["id"], "2027-01-31", hdr=member)["active_to"] == "2027-01-31"
    for hdr in (_credential(env, "ro", scopes="read"),
                _credential(env, "aud", scopes="write", role="auditor")):
        register(env, "B", hdr=hdr, expect=403)
        retire(env, m["id"], "2027-02-28", hdr=hdr, expect=403)
        lst = env["client"].get(URL, headers=hdr)
        assert lst.status_code == 200 and [i["id"] for i in lst.json()["items"]] == [m["id"]]
    assert env["client"].post(URL, params={"metering_point": "C"}).status_code == 401
    assert _stored(env) == [(env["org_id"], "A", "2027-01-31")]


def test_another_tenants_meter_is_the_same_404_as_none(env):
    """Retiring another organisation's meter and retiring an id that does not exist give
    the same status and the same body, and the meter is untouched."""
    theirs = register(env, "A", hdr=_other_tenant(env))
    mine = register(env, "A")
    missing = max(theirs["id"], mine["id"]) + 100
    a = env["client"].post(f"{URL}/{theirs['id']}/retire", headers=env["hdr"],
                           params={"active_to": "2027-01-01"})
    b = env["client"].post(f"{URL}/{missing}/retire", headers=env["hdr"],
                           params={"active_to": "2027-01-01"})
    assert a.status_code == b.status_code == 404
    assert _without_request_id(a.json()) == _without_request_id(b.json())
    assert [t for t in _stored(env) if t[2] is not None] == []
    # Neither tenant lists the other's meter.
    items = env["client"].get(URL, headers=env["hdr"]).json()["items"]
    assert [i["id"] for i in items] == [mine["id"]]


def _entity(env, organisation_id):
    with env["Session"]() as s:
        e = ReportingEntity(organisation_id=organisation_id, name="Site",
                            accounting_category="subsidiary")
        s.add(e); s.commit()
        return e.id


def test_another_tenants_entity_is_the_same_404_as_none(env):
    other = env["client"].post("/organisations", params={"name": "Other"}).json()["id"]
    theirs = _entity(env, other)
    a = register(env, "A", entity_id=theirs, expect=404)
    b = register(env, "A", entity_id=theirs + 100, expect=404)
    assert _without_request_id(a) == _without_request_id(b)
    assert _stored(env) == []
    # The positive control: the tenant's own entity is accepted, as a distinct meter.
    mine = _entity(env, env["org_id"])
    assert register(env, "A", entity_id=mine)["entity_id"] == mine
    assert register(env, "A")["entity_id"] is None


# --- validation at the boundary --------------------------------------------------------------

@pytest.mark.parametrize("params, needle", [
    ({}, "metering_point is required"),
    ({"metering_point": "   "}, "metering_point is required"),
    ({"metering_point": "A\x07"}, "no control characters"),
    ({"metering_point": "x" * 1025}, "at most 1024"),
    ({"metering_point": "A", "active_from": "2027-1-1"}, "YYYY-MM-DD"),
    ({"metering_point": "A", "active_from": "20270101"}, "YYYY-MM-DD"),
    ({"metering_point": "A", "active_from": "2027-W01-1"}, "YYYY-MM-DD"),
    ({"metering_point": "A", "active_from": "2027-01-01T00:00:00"}, "YYYY-MM-DD"),
    ({"metering_point": "A", "active_to": "2027-02-30"}, "YYYY-MM-DD"),
    ({"metering_point": "A", "active_from": "2027-02-01", "active_to": "2027-01-31"},
     "active_to is before active_from"),
])
def test_bad_registrations_are_refused_and_store_nothing(env, params, needle):
    r = env["client"].post(URL, headers=env["hdr"], params=params)
    assert r.status_code == 400, r.text
    assert needle in r.json()["detail"]
    assert _stored(env) == []


def test_a_label_is_body_only_and_bounded(env):
    r = env["client"].post(URL, headers=env["hdr"],
                           params={"metering_point": "A", "label": "Smith residence"})
    assert r.status_code == 400 and "label" in r.text
    r = env["client"].post(URL, headers=env["hdr"], params={"metering_point": "A"},
                           json={"label": "x", "colour": "red"})
    assert r.status_code == 422
    register(env, "A", label="y" * 201, expect=400)
    assert _stored(env) == []
    assert register(env, "A", label="  Warehouse 3  ")["label"] == "Warehouse 3"


def test_a_meter_is_registered_once_as_stored_on_its_load(env):
    """Stripped as the CSV upload strips the cell, so " A " is A, and a second A is 409
    even with no entity (where the database's unique key cannot see NULLs as equal)."""
    first = register(env, " A ")
    assert first["metering_point"] == "A"
    dup = register(env, "A", expect=409)
    assert f"already registered (id {first['id']})" in dup["detail"]
    assert register(env, "007")["metering_point"] == "007"
    assert len(_stored(env)) == 2


def test_retire_validates_its_day(env):
    m = register(env, "A", active_from="2027-01-10")
    for bad, needle in (("", "YYYY-MM-DD"), ("2027-01-09", "before the meter's "
                                                           "active_from 2027-01-10"),
                        ("next week", "YYYY-MM-DD")):
        r = retire(env, m["id"], bad, expect=400)
        assert needle in r["detail"], bad
    r = env["client"].post(f"{URL}/{m['id']}/retire", headers=env["hdr"])
    assert r.status_code == 400 and "active_to is required" in r.json()["detail"]
    assert _stored(env) == [(env["org_id"], "A", None)]
    assert retire(env, m["id"], "2027-01-10")["active_to"] == "2027-01-10"


# --- lifecycle and export --------------------------------------------------------------------

def test_the_register_is_a_classified_exported_tenant_table(env):
    assert "hourly_meters" in L.TENANT_DIRECT and "hourly_meters" in L.EXPORT_TABLES
    L.assert_tables_classified(Base.metadata)
    mine = register(env, "A", label="Warehouse")
    register(env, "Z", hdr=_other_tenant(env))
    body = env["client"].get("/organisations/export", headers=env["hdr"]).json()
    assert [(r["id"], r["metering_point"], r["label"]) for r in
            body["data"]["hourly_meters"]] == [(mine["id"], "A", "Warehouse")]
    assert body["counts"]["hourly_meters"] == 1


def test_the_catalogue_and_guidance_do_not_call_an_unverified_total_complete():
    """Every consumer that describes the hourly total says which meters it checks."""
    from pathlib import Path

    from app.reports.framework_guidance import FRAMEWORKS
    points = " ".join(FRAMEWORKS["ghg_protocol_scope2"]["key_points"])
    assert "meter register" in points and "not_verified" in points
    ts = Path(__file__).resolve().parents[1] / "frontend" / "src" / "frameworks.ts"
    note = next(line for line in ts.read_text().splitlines()
                if "The period's emissions total is withheld" in line)
    assert "meter register" in note and "not_verified" in note


def test_the_refusal_of_a_change_without_a_reason_claims_only_what_is_kept(env):
    """A registration and a retirement take no reason (README; the retire tests pin it), so
    the refusal's "every change to it is kept with who made it and why" was untrue of
    them. It now claims only what is kept: each correction and withdrawal, with its why."""
    m = register(env, "A")
    retire(env, m["id"], "2027-01-31")
    c = env["client"]
    ok = c.post(f"{URL}/{m['id']}/correct", headers=env["hdr"],
                json={"label": "Plant room", "reason": "named the meter"})
    assert ok.status_code == 200, ok.text
    kept = c.get(f"{URL}/{m['id']}/history", headers=env["hdr"]).json()["revisions"]
    assert {r["action"]: r["reason"] for r in kept} == {
        "registered": None, "retired": None, "corrected": "named the meter"}
    assert all(r["actor"] for r in kept)
    for change, body in (("correct", {"label": "Boiler"}), ("withdraw", {})):
        r = c.post(f"{URL}/{m['id']}/{change}", headers=env["hdr"], json=body)
        assert r.status_code == 400, r.text
        claim = next(s for s in r.json()["detail"].split(". ") if "who made it and why" in s)
        # Nothing kept without a why (a registration, a retirement) is said to have one.
        assert not any(w in claim for w in ("every change", "registration", "retire"))
        assert "correction" in claim and "withdrawal" in claim


def test_the_history_endpoint_promises_a_why_only_for_the_changes_that_carry_one(env):
    """GET /hourly/meters/{id}/history described every revision, registered and retired
    included, as coming "with who made it, when, why". A registration through the API and
    a retirement take no reason (README), and the history the endpoint serves shows them
    with none. Its description now promises a why only for a correction and a
    withdrawal, the two changes that require one."""
    m = register(env, "A")
    retire(env, m["id"], "2027-01-31")
    c = env["client"]
    for change, body in (("correct", {"label": "Plant room", "reason": "named the meter"}),
                         ("withdraw", {"reason": "registered twice"})):
        r = c.post(f"{URL}/{m['id']}/{change}", headers=env["hdr"], json=body)
        assert r.status_code == 200, r.text
    kept = c.get(f"{URL}/{m['id']}/history", headers=env["hdr"]).json()["revisions"]
    assert {r["action"]: r["reason"] is None for r in kept} == {
        "registered": True, "retired": True, "corrected": False, "withdrawn": False}
    doc = c.get("/openapi.json").json()["paths"][f"{URL}/{{meter_id}}/history"]["get"]
    sentences = re.split(r"(?<=[.;])\s+", " ".join(doc["description"].split()))
    promised = [s for s in sentences if "why" in s]
    assert promised, doc["description"]
    for claim in promised:
        # Nothing served without a why (a registration, a retirement) is said to have one.
        assert not any(w in claim for w in (
            "registered", "retired", "registration", "retirement", "each", "every")), claim
        assert "correction" in claim and "withdrawal" in claim, claim

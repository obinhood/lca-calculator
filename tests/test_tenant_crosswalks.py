"""A tenant's own chart of accounts mapped to UNSPSC, and the isolation around it.

Before this, concordances were platform reference data with no tenant column. A preparer
whose ledger codes (GL 6100 "Office supplies") had to reach UNSPSC could not declare that
first hop, so a chain starting at CHART_OF_ACCOUNTS was unresolved and its line carried
unquantified crosswalk error. These tests pin the new object and every rule around it:
own table answers its owner only, shadows the platform entirely, is attributed and
add-only, refuses a bad batch whole, and goes with the tenant on deletion and export.

Written to FAIL on a tree without the feature, not to error: new response keys are read
with `.get()`, and nothing outside the app's existing modules is imported at the top.
"""
import json
import os
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import ApiToken, EmissionFactor, EmissionLineItem, Organisation, User
from tests.test_crosswalk_propagation import _activity, _spend_factor

H = "X-API-Key"
COA, UNSPSC = "CHART_OF_ACCOUNTS", "UNSPSC"
PREPARER = "preparer@a.test"


class Env:
    pass


def _token(db, org, secret, scopes, user=None):
    db.add(ApiToken(organisation_id=org.id, user_id=user.id if user else None,
                    label=secret, token_hash=main_mod._hash_key(secret), scopes=scopes,
                    expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat()))
    db.commit()
    return {H: secret}


def _person(db, org, email, role, secret, scopes):
    u = User(organisation_id=org.id, email=email, role=role, status="active")
    db.add(u); db.commit(); db.refresh(u)
    return u, _token(db, org, secret, scopes, u)


@pytest.fixture
def env(monkeypatch):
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
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")
    e = Env()
    e.Session, e.db = Session, Session()
    # A server error must come back as a 500 the test can assert on, not a raise.
    e.c = TestClient(main_mod.app, raise_server_exceptions=False)
    for name, key in (("A", "key-a"), ("B", "key-b")):
        o = Organisation(name=name, api_key_hash=main_mod._hash_key(key))
        e.db.add(o); e.db.commit(); e.db.refresh(o)
        setattr(e, name.lower(), o)
    e.hdr_a, e.hdr_b, e.admin = {H: "key-a"}, {H: "key-b"}, {"X-Admin-Key": "test-admin"}
    e.user, e.preparer = _person(e.db, e.a, PREPARER, "member", "prep", "write")
    _, e.auditor = _person(e.db, e.a, "auditor@firm.test", "auditor", "aud", "read")
    e.reader = _token(e.db, e.a, "ro", "read")
    for code, v in (("U1", 1.0), ("U2", 9.0), ("U3", 30.0), ("P1", 2.0), ("base", 2.0)):
        _spend_factor(e.db, code, v)
    yield e
    e.db.close()
    main_mod.app.dependency_overrides.clear()


# --- helpers (called in test bodies, so a missing feature FAILS rather than errors) ---------

NARRATIVE = ("source", "licence", "url")      # in the JSON body; the URL refuses them


def _register(e, hdr, version="fy27", expect=200, **fields):
    """Register a version: the codes in the query, the narrative in the JSON body."""
    body = {"source": "our general ledger",
            **{k: v for k, v in fields.items() if k in NARRATIVE}}
    params = {"from_scheme": COA, "to_scheme": UNSPSC, "table_version": version,
              **{k: v for k, v in fields.items() if k not in NARRATIVE}}
    r = e.c.post("/crosswalks/own", headers=hdr, params=params, json=body)
    assert r.status_code == expect, r.text
    return r.json()


def _add(e, hdr, xw_id, rows, expect=200):
    r = e.c.post(f"/crosswalks/own/{xw_id}/mappings", headers=hdr, json=rows)
    assert r.status_code == expect, r.text
    return r.json()


def _own_table(e, hdr=None, rows=((("6100", "U1"), ("6100", "U2")))):
    xw = _register(e, hdr or e.preparer)
    _add(e, hdr or e.preparer, xw.get("id"), [{"from_code": f, "to_code": t} for f, t in rows])
    return xw.get("id")


def _platform(e, version="p1", frm=COA, rows=(("6100", "P1"), ("6200", "P1"))):
    r = e.c.post("/crosswalks", headers=e.admin, params={
        "from_scheme": frm, "to_scheme": UNSPSC, "source": "operator", "table_version": version})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    r = e.c.post(f"/crosswalks/{pid}/mappings", headers=e.admin,
                 json=[{"from_code": f, "to_code": t} for f, t in rows])
    assert r.status_code == 200, r.text
    return pid


def _resolve(e, hdr, code="6100", version=None):
    params = {"from_scheme": COA, "from_code": code, "to_scheme": UNSPSC}
    if version:
        params["table_version"] = version
    r = e.c.get("/crosswalks/resolve", headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _hop(version=None, code="6100"):
    h = {"from_scheme": COA, "from_code": code, "to_scheme": UNSPSC}
    return [{**h, "table_version": version}] if version else [h]


def _line(e, run_id):
    s = e.Session()
    li = s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id).first()
    s.close()
    return li


def _run_line(e, org, hdr, chain):
    """One spend line declaring `chain`, calculated: (run id, line id, frozen details)."""
    f = e.db.query(EmissionFactor).filter(EmissionFactor.subcategory == "base").first()
    _activity(e.db, org, f, chain=chain)
    run_id = e.c.post("/calculate/run", headers=hdr).json()["run"]["id"]
    li = _line(e, run_id)
    return run_id, li.id, li.details


# --- registration, mapping, resolution ---------------------------------------------------

def test_a_tenant_registers_its_chart_of_accounts_and_its_lookups_resolve_through_it(env):
    xw = _register(env, env.preparer)
    assert xw.get("registered") is True and xw.get("owner") == "organisation"
    assert xw.get("actor") == f"user:{PREPARER}" and xw.get("actor_user_id") == env.user.id
    out = _add(env, env.preparer, xw["id"],
               [{"from_code": "6100", "to_code": "U1"}, {"from_code": "6100", "to_code": "U2"}])
    assert out.get("added") == 2 and out.get("already_present") == []

    r = _resolve(env, env.hdr_a)
    assert r["resolved"] is True and r["candidates"] == ["U1", "U2"]
    assert (r.get("table_owner"), r.get("table_id"), r.get("table_version")) == \
        ("organisation", xw["id"], "fy27")
    assert r["sigma"] > 0          # measured from the candidates' own factors

    listed = env.c.get("/crosswalks/own", headers=env.hdr_a).json()
    assert [t["id"] for t in listed.get("items", [])] == [xw["id"]]
    assert _register(env, env.preparer).get("idempotent") is True


@pytest.mark.parametrize("frm,to", [("CPA", "CPC"), ("UNSPSC", "NAICS"), ("ISIC", COA),
                                    (COA, COA), (COA, "MADE_UP")])
def test_a_tenant_registers_only_from_its_chart_of_accounts(env, frm, to):
    r = env.c.post("/crosswalks/own", headers=env.hdr_a, params={
        "from_scheme": frm, "to_scheme": to, "table_version": "1"}, json={"source": "x"})
    assert r.status_code == 400, r.text
    assert env.c.get("/crosswalks/own", headers=env.hdr_a).json().get("items") == []


def test_another_tenant_gets_404_on_every_endpoint_and_sees_nothing(env):
    xw = _own_table(env)
    pid = _platform(env)
    unknown = 99999
    for target in (xw, pid, unknown):         # B's view: A's table, a platform one, none
        r = env.c.post(f"/crosswalks/own/{target}/mappings", headers=env.hdr_b,
                       json=[{"from_code": "6100", "to_code": "U3"}])
        assert r.status_code == 404, (target, r.text)
        g = env.c.get(f"/crosswalks/own/{target}", headers=env.hdr_b)
        assert g.status_code == 404, (target, g.text)
    # One answer for all three, so the 404 discloses nothing about A's table.
    assert len({env.c.get(f"/crosswalks/own/{t}", headers=env.hdr_b).json()["detail"]
                for t in (xw, pid, unknown)}) == 1
    # Even a malformed body: the 404 comes before validation.
    assert env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.hdr_b,
                      json=[{"nope": 1}]).status_code == 404
    assert env.c.get("/crosswalks/own", headers=env.hdr_b).json().get("items") == []
    assert env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["total_matched"] == 2


def test_resolution_never_reaches_another_organisations_table(env):
    _own_table(env)                                  # A: fy27, 6100 -> U1/U2
    for version in (None, "fy27"):
        r = _resolve(env, env.hdr_b, version=version)
        assert r["resolved"] is False and r.get("table_owner") is None, (version, r)
    pid = _platform(env)
    for version, owner in ((None, "platform"), ("fy27", None), ("p1", "platform")):
        r = _resolve(env, env.hdr_b, version=version)
        assert r.get("table_owner") == owner, (version, r)
        assert r.get("table_id") in (pid, None) and r["candidates"] in (["P1"], [])
    # The frozen line of B's declared chain: platform, never A's.
    _, _, details = _run_line(env, env.b, env.hdr_b, _hop())
    hop = json.loads(details)["crosswalk"]["hops"][0]
    assert (hop.get("table_owner"), hop.get("table_id")) == ("platform", pid)


def test_a_caller_passing_no_organisation_gets_platform_tables_only(env):
    from app.services.crosswalk import resolve
    _own_table(env)
    r = resolve(env.db, from_scheme=COA, from_code="6100", to_scheme=UNSPSC)
    assert r["resolved"] is False and r.get("table_owner") is None
    pid = _platform(env)
    r = resolve(env.db, from_scheme=COA, from_code="6100", to_scheme=UNSPSC)
    assert r.get("table_owner") == "platform" and r.get("table_id") == pid


def test_the_organisations_own_table_shadows_the_platform_entirely(env):
    _platform(env)                                   # p1: 6100 -> P1, 6200 -> P1
    xw = _own_table(env)                             # fy27: 6100 -> U1, U2
    r = _resolve(env, env.hdr_a)
    assert r.get("table_owner") == "organisation" and r["candidates"] == ["U1", "U2"]
    # A version it does not have is unresolved, never answered by the platform table.
    pinned = _resolve(env, env.hdr_a, version="p1")
    assert pinned["resolved"] is False and pinned["candidates"] == []
    assert pinned.get("table_owner") == "organisation" and pinned.get("table_id") is None
    assert "never substituted" in pinned["reason"]
    # A code missing from its own table is unresolved too, though the platform has it.
    miss = _resolve(env, env.hdr_a, code="6200")
    assert miss["resolved"] is False and miss.get("table_id") == xw
    _, _, details = _run_line(env, env.a, env.hdr_a, _hop("p1"))
    frozen = json.loads(details)["crosswalk"]
    assert frozen["unresolved_hops"] == [f"{COA}->{UNSPSC}"]
    assert frozen["hops"][0].get("table_owner") == "organisation"
    assert "never substituted" in (frozen["hops"][0].get("unresolved_reason") or "")


def test_an_organisation_without_its_own_table_falls_back_to_the_platform(env):
    pid = _platform(env)
    _own_table(env)                                  # A's table must not affect B
    for version in (None, "p1"):
        r = _resolve(env, env.hdr_b, version=version)
        assert r["resolved"] is True and r["candidates"] == ["P1"]
        assert (r.get("table_owner"), r.get("table_id")) == ("platform", pid)


# --- the write gate and the batch ---------------------------------------------------------

def test_a_read_only_credential_or_an_auditor_cannot_write(env):
    xw = _own_table(env)
    for hdr in (env.reader, env.auditor):
        assert env.c.post("/crosswalks/own", headers=hdr, params={
            "from_scheme": COA, "to_scheme": UNSPSC, "table_version": "zz"},
            json={"source": "x"}).status_code == 403
        assert env.c.post(f"/crosswalks/own/{xw}/mappings", headers=hdr,
                          json=[{"from_code": "6100", "to_code": "U3"}]).status_code == 403
        assert env.c.get(f"/crosswalks/own/{xw}", headers=hdr).status_code == 200
    assert env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["total_matched"] == 2


def test_a_malformed_batch_is_refused_whole_and_adds_nothing(env):
    xw = _register(env, env.hdr_a)["id"]
    good = {"from_code": "6100", "to_code": "U1"}
    rows = [good, {"from_code": "6100"}, {"from_code": " ", "to_code": "U2"}, "6100,U2",
            {"from_code": "6" * 65, "to_code": "U2"}, {**good, "partial": "yes"},
            {**good, "partal": True}, {"from_code": 6100, "to_code": "U2"}]
    r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.hdr_a, json=rows)
    assert r.status_code == 400, r.text
    bad = (r.json()["error"].get("context") or {}).get("bad_rows") or []
    assert [b["index"] for b in bad] == [1, 2, 3, 4, 5, 6, 7]
    assert env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["total_matched"] == 0
    for body in ({"from_code": "6100", "to_code": "U1"}, [], [good] * 5001):
        r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.hdr_a, json=body)
        assert r.status_code == 400, r.text
    assert env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["total_matched"] == 0


def test_a_row_already_present_is_reported_never_a_500(env):
    xw = _own_table(env)                             # 6100 -> U1, U2
    out = _add(env, env.hdr_a, xw, [
        {"from_code": "6100", "to_code": "u1", "note": "a different note"},
        {"from_code": "6100", "to_code": "U3"}, {"from_code": "6100", "to_code": "U3"}])
    assert out.get("added") == 1
    assert out.get("already_present") == [{"from_code": "6100", "to_code": "U1"}]
    assert out.get("repeated_in_batch") == [{"from_code": "6100", "to_code": "U3"}]
    stored = env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["mappings"]
    assert [(m["to_code"], m["note"]) for m in stored] == [("U1", None), ("U2", None),
                                                           ("U3", None)]


def test_the_platform_row_endpoint_gets_the_same_batch_rules(env):
    pid = _platform(env)                             # 6100 -> P1, 6200 -> P1
    r = env.c.post(f"/crosswalks/{pid}/mappings", headers=env.admin,
                   json=[{"from_code": "6100", "to_code": "P1"}])
    assert r.status_code == 200, r.text              # was a 500 on uq_crosswalk_mapping
    assert r.json().get("already_present") == [{"from_code": "6100", "to_code": "P1"}]
    r = env.c.post(f"/crosswalks/{pid}/mappings", headers=env.admin,
                   json=[{"from_code": "6300", "to_code": "P1"}, {"from_code": "6400"}])
    assert r.status_code == 400, r.text              # was a silent skip of the bad row
    assert _resolve(env, env.hdr_b, code="6300")["resolved"] is False
    # The operator cannot write into a tenant's own table, nor be made idempotent by it.
    xw = _own_table(env, rows=(("6100", "U1"),))
    assert env.c.post(f"/crosswalks/{xw}/mappings", headers=env.admin,
                      json=[{"from_code": "6100", "to_code": "U3"}]).status_code == 404
    again = env.c.post("/crosswalks", headers=env.admin, params={
        "from_scheme": COA, "to_scheme": UNSPSC, "source": "operator",
        "table_version": "fy27"}).json()
    assert again["registered"] is True and again["id"] != xw


def test_each_row_records_who_added_it_and_when(env):
    xw = _own_table(env, hdr=env.preparer, rows=(("6100", "U1"),))
    _add(env, env.hdr_a, xw, [{"from_code": "6100", "to_code": "U2"}])
    body = env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()
    rows = body["mappings"]
    assert [(m.get("actor"), m.get("actor_user_id")) for m in rows] == [
        (f"user:{PREPARER}", env.user.id), ("org_key", None)]
    assert all(m.get("created_at") for m in rows)
    assert body["crosswalk"].get("actor") == f"user:{PREPARER}"
    assert not any(r.methods & {"PUT", "PATCH", "DELETE"} for r in main_mod.app.routes
                   if getattr(r, "path", "").startswith("/crosswalks"))


# --- the frozen line ----------------------------------------------------------------------

def test_a_frozen_line_records_the_owner_and_does_not_move_when_the_table_grows(env):
    xw = _own_table(env)                             # 6100 -> U1 (1.0), U2 (9.0)
    run_id, line_id, before = _run_line(env, env.a, env.hdr_a, _hop())
    hop = json.loads(before)["crosswalk"]["hops"][0]
    assert (hop.get("table_owner"), hop.get("table_id"), hop.get("table_version")) == \
        ("organisation", xw, "fy27")
    assert hop["cardinality"] == 2 and json.loads(before)["crosswalk"]["quantifiable"]
    params = {"iterations": 2000, "include_crosswalk": True}
    band = env.c.get(f"/runs/{run_id}/uncertainty", headers=env.hdr_a, params=params).json()

    _add(env, env.hdr_a, xw, [{"from_code": "6100", "to_code": "U3"}])    # 30.0: wider
    s = env.Session()
    assert s.get(EmissionLineItem, line_id).details == before
    s.close()
    again = env.c.get(f"/runs/{run_id}/uncertainty", headers=env.hdr_a, params=params).json()
    assert again["interval"] == band["interval"]
    # The table did change: the next run sees three candidates.
    later = env.c.post("/calculate/run", headers=env.hdr_a).json()["run"]["id"]
    assert json.loads(_line(env, later).details)["crosswalk"]["hops"][0]["cardinality"] == 3


# --- deletion and export ------------------------------------------------------------------

def _crosswalk_rows(e):
    from sqlalchemy import text
    s = e.Session()
    tables = s.execute(text("SELECT id, organisation_id FROM crosswalks")).all()
    rows = s.execute(text("SELECT crosswalk_id FROM crosswalk_mappings")).all()
    s.close()
    return {t.id: t.organisation_id for t in tables}, sorted(r[0] for r in rows)


def test_tenant_deletion_removes_its_own_tables_and_leaves_the_rest(env):
    pid = _platform(env)
    mine = _own_table(env)
    theirs = _own_table(env, hdr=env.hdr_b)
    r = env.c.request("DELETE", "/organisations/self", headers=env.hdr_a,
                      params={"confirm_org_name": "A", "confirm_irreversible": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verified_no_orphans"] is True
    assert body["rows_deleted"].get("crosswalks") == 1
    assert body["rows_deleted"].get("crosswalk_mappings") == 2
    # The inventory taken before the deletion lists the own table it then deletes, as
    # it lists that table's rows. It listed only the rows.
    assert body["rows_before"].get("crosswalk_mappings") == 2
    assert body["rows_before"].get("crosswalks") == 1, body["rows_before"]
    tables, rows = _crosswalk_rows(env)
    assert mine not in tables and tables == {pid: None, theirs: env.b.id}
    assert rows == sorted([pid, pid, theirs, theirs])


def test_tenant_export_includes_its_own_tables_and_nothing_else(env):
    _platform(env)
    mine = _own_table(env, hdr=env.preparer)
    _own_table(env, hdr=env.hdr_b)
    body = env.c.get("/organisations/export", headers=env.hdr_a).json()
    own = body["data"].get("own_crosswalks") or []
    assert [t["id"] for t in own] == [mine] and own[0]["actor"] == f"user:{PREPARER}"
    rows = body["data"].get("crosswalk_mappings") or []
    assert sorted((m["crosswalk_id"], m["to_code"]) for m in rows) == [(mine, "U1"),
                                                                      (mine, "U2")]
    assert "own_crosswalks" in body["excluded"].get("crosswalks", "")


# --- the schema ---------------------------------------------------------------------------

def test_the_partial_unique_indexes_carry_their_where_clauses(tmp_path):
    """`alembic check` does not compare a partial index's WHERE clause, so a migration
    that built either index without it would pass the check while letting a second
    platform row share a version, or a tenant share one with another tenant."""
    db = tmp_path / "m.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db}",
           "PYTHONPATH": str(pathlib.Path.cwd())}
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                          env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    eng = create_engine(f"sqlite:///{db}")
    with eng.connect() as conn:
        from sqlalchemy import text
        sql = dict(conn.execute(text(
            "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'crosswalks'")).all())
    eng.dispose()
    norm = {k: " ".join((v or "").split()) for k, v in sql.items()}
    assert norm.get("uq_crosswalk_platform_version", "").endswith(
        "(from_scheme, to_scheme, table_version) WHERE organisation_id IS NULL")
    assert norm.get("uq_crosswalk_org_version", "").endswith(
        "(organisation_id, from_scheme, to_scheme, table_version) "
        "WHERE organisation_id IS NOT NULL")
    assert "UNIQUE" in norm.get("uq_crosswalk_platform_version", "")
    assert "UNIQUE" in norm.get("uq_crosswalk_org_version", "")
    assert "ck_crosswalk_tenant_from_coa" in norm.get("crosswalks", "")
    assert "uq_crosswalk_scheme_version" not in norm.get("crosswalks", "")

"""The tenant export, and the tenant's kill switch, each had a credential path around them.

1. THE EXPORT WAS A SIDE DOOR AROUND THE ADMIN-ONLY LISTS. `GET /users`, `/tokens`,
   `/pact/clients` and `/pact/outbox` refuse a principal that may not administer. On
   43ef39b `GET /organisations/export` was gated only on `current_org`, so the read token
   on an `auditor` user got every user's email and role, every partner grant, and the
   whole outbox: exactly what those routes refused it. The fix withholds the tables named
   in `lifecycle.ADMIN_ONLY_TABLES`, the same table-keyed definition the list routes now
   read, and names each one under `excluded`.

2. NOT EVERY CREDENTIAL DIED WITH `POST /organisations/revoke_key`. On 43ef39b the org key
   and every API token were refused, but the assuror's engagement token still read the
   engagement and its lineage, a PACT partner could still mint bearer tokens at
   `/auth/token`, and a live bearer still read `/3/footprints` and posted `/3/events`.
   Every one now reads the flag through `models.organisation_accepts_credentials`.

   The reverse is pinned too. Revocation is a suspension read when a credential is used,
   which is how `_resolve_principal` already treated API tokens: an operator who clears the
   flag brings back every credential that is otherwise valid, all alike. The tenant cannot
   clear it itself.

Every refusal here has a positive control beside it, because a gate that refused everyone
would pass every refusal.
"""
import ast
import base64
import io
import json
import pathlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import (ApiToken, EmissionFactor, Organisation, PactClient,
                        PactDeliveryAttempt, PactOutboundEvent, ProductFootprint, User)
from app.services import lifecycle as L

H = "X-API-Key"
A = "X-Assurance-Token"
GENERIC_401 = "valid X-API-Key (owner) or X-Assurance-Token required"
OUTBOX_ERROR = "partner endpoint refused the event (403)"


def _iso(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


class Env:
    """One tenant with a credential of every kind it can issue, and a second tenant."""


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    db = Session()
    db.add(EmissionFactor(source="DEFRA_DEMO", version="2024.1", geography="GB",
                          year=2024, category="electricity", subcategory="", unit="kWh",
                          gwp_set="AR6", value=0.17, kg_co2=0.168337, kg_ch4=0.00001,
                          kg_n2o=0.000005, ch4_origin="fossil",
                          method_type="average_data", lca_boundary="generation"))
    db.commit()

    e = Env()
    e.c, e.db = TestClient(main_mod.app), db
    e.org = _org(db, "Acme", "orgkey")
    e.other = _org(db, "Other", "otherkey")
    e.owner = {H: "orgkey"}
    e.admin = {H: _person(db, e.org, "admin@acme.test", "admin", "adm", "admin")}
    # An admin by ROLE holding a write token: not `may_administer`, so refused /users.
    e.admin_write = {H: _person(db, e.org, "ops@acme.test", "admin", "admw", "write")}
    e.member = {H: _person(db, e.org, "member@acme.test", "member", "mem", "write")}
    e.auditor = {H: _person(db, e.org, "auditor@firm.test", "auditor", "aud", "read")}
    e.reader = {H: _token(db, e.org, "ro", "read")}        # a firm, not a seat

    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           "2025-01-15,electricity,,HQ,1000,kWh,GB\n")
    e.c.post("/activities/upload_csv", headers=e.owner,
             files={"file": ("a.csv", io.BytesIO(csv.encode()), "text/csv")})
    run = e.c.post("/calculate/run", headers=e.owner).json()["run"]["id"]
    e.eng = e.c.post("/assurance/engagements", headers=e.owner,
                     params={"run_id": run, "standard": "ISSA_5000",
                             "level": "reasonable"}).json()["id"]
    e.assuror = {A: e.c.post(f"/assurance/engagements/{e.eng}/grant_access",
                             headers=e.owner).json()["assurance_token"]}

    pc = e.c.post("/pact/clients", headers=e.owner,
                  json={"partner_name": "BuyerCo"}).json()
    e.client_id = pc["client_id"]
    e.basic = {"Authorization": "Basic " + base64.b64encode(
        f"{pc['client_id']}:{pc['client_secret']}".encode()).decode()}
    e.pf_id = str(uuid.uuid4())
    db.add(ProductFootprint(organisation_id=e.org.id, direction="published",
                            pf_id=e.pf_id, spec_version="3.0.0",
                            document=json.dumps({"id": e.pf_id, "specVersion": "3.0.0"})))
    # An outbox row and one attempt. The export reads the tables, not the worker.
    client_pk = db.query(PactClient).filter(PactClient.client_id == e.client_id).one().id
    ev = PactOutboundEvent(organisation_id=e.org.id, pact_client_id=client_pk,
                           event_id=str(uuid.uuid4()), event_type="x", payload="{}",
                           status="failed", last_error=OUTBOX_ERROR,
                           created_at="2026-01-01T00:00:00Z")
    db.add(ev); db.commit(); db.refresh(ev)
    db.add(PactDeliveryAttempt(outbound_event_id=ev.id, attempt_no=1,
                               attempted_at="2026-01-01T00:00:00Z", stage="event",
                               outcome="permanent", status_code=403, detail="refused"))
    db.commit()
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _org(db, name, key):
    o = Organisation(name=name, api_key_hash=main_mod._hash_key(key))
    db.add(o); db.commit(); db.refresh(o)
    return o


def _token(db, org, secret, scopes, user_id=None):
    db.add(ApiToken(organisation_id=org.id, user_id=user_id, label=secret,
                    token_hash=main_mod._hash_key(secret), scopes=scopes,
                    expires_at=_iso(30)))
    db.commit()
    return secret


def _person(db, org, email, role, secret, scopes):
    u = User(organisation_id=org.id, email=email, role=role, status="active")
    db.add(u); db.commit(); db.refresh(u)
    return _token(db, org, secret, scopes, user_id=u.id)


def _export(e, hdr):
    r = e.c.get("/organisations/export", headers=hdr)
    assert r.status_code == 200, r.text
    return r


# --- 1. the export --------------------------------------------------------------------------

# The tables the export carried to a non-administrator on 43ef39b, each with a value from
# the fixture that must not appear anywhere in a partial export.
_WITHHELD_ON_MAIN = ("users", "pact_clients", "pact_outbound_events",
                     "pact_delivery_attempts")


@pytest.mark.parametrize("who", ["auditor", "reader", "member", "admin_write"])
def test_the_export_does_not_hand_a_non_administrator_the_access_control_state(env, who):
    """Reproduced on 43ef39b: 200, carrying all three users' emails and roles, the partner
    grant with its `client_id`, and the outbox row with its delivery error. Each of these
    principals is refused `GET /users`, `/pact/clients` and `/pact/outbox`."""
    hdr = getattr(env, who)
    for path in ("/users", "/tokens", "/pact/clients", "/pact/outbox"):
        assert env.c.get(path, headers=hdr).status_code == 403, path

    r = _export(env, hdr)
    for needle in ("admin@acme.test", "member@acme.test", "auditor@firm.test",
                   env.client_id, "BuyerCo", OUTBOX_ERROR):
        assert needle not in r.text, f"{who}'s export carried {needle!r}"
    body = r.json()
    for table in _WITHHELD_ON_MAIN:
        assert table not in body["data"], table
        assert table not in body["counts"], table
        # Stated, not left for the reader to notice.
        assert "withheld" in body["excluded"][table], table
    assert any("PARTIAL" in n for n in body["notes"])
    # Withholding is all it does: the inventory still comes.
    assert body["data"]["activities"] and body["data"]["calculation_runs"]


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_an_administrators_export_is_unchanged(env, who):
    """The positive control. `users` in the export is a deliberate GDPR Art. 15/20
    decision, and the owner's and an admin's export must still carry all of it."""
    body = _export(env, getattr(env, who)).json()
    assert set(body["data"]) == set(L.EXPORT_TABLES) | {"own_emission_factors",
                                                         "own_crosswalks"}
    assert body["excluded"] == L.EXPORT_EXCLUDED
    assert not any("PARTIAL" in n for n in body["notes"])
    assert {u["email"] for u in body["data"]["users"]} == {
        "admin@acme.test", "ops@acme.test", "member@acme.test", "auditor@firm.test"}
    assert [p["client_id"] for p in body["data"]["pact_clients"]] == [env.client_id]
    assert [o["last_error"] for o in body["data"]["pact_outbound_events"]] == [OUTBOX_ERROR]
    assert len(body["data"]["pact_delivery_attempts"]) == 1
    assert body["counts"]["users"] == 4


def test_the_owner_and_an_admin_get_the_same_export(env):
    """Both administer, so neither is handed a narrower export than the other."""
    a, b = _export(env, env.owner).json(), _export(env, env.admin).json()
    a.pop("exported_at"); b.pop("exported_at")
    assert a == b


def _list_routes():
    return [r for r in main_mod.app.routes
            if isinstance(r, APIRoute) and "GET" in r.methods
            and (r.summary or "").startswith("List the calling organisation's ")]


def test_the_export_withholds_exactly_what_the_list_routes_refuse(env):
    """Measured, not named: ask every list route whether an auditor's read token is
    refused, and require the export to agree table by table. On 43ef39b `/users` and
    `/pact/clients` answered 403 while the export carried both tables."""
    body = _export(env, env.auditor).json()
    routes = _list_routes()
    assert len(routes) >= 20, "the list routes were not found; this test checks nothing"
    refused = set()
    for route in routes:
        table = route.summary.rsplit(" ", 1)[-1]
        status = env.c.get(route.path, headers=env.auditor).status_code
        assert status in (200, 403), (route.path, status)
        if status == 403:
            refused.add(table)
        if table not in L.EXPORT_TABLES:
            continue
        if status == 403:
            assert table not in body["data"], f"{route.path} refuses it; the export gave it"
        else:
            assert table in body["data"], f"{route.path} serves it; the export withheld it"
    assert refused == {"users", "api_tokens", "pact_clients"}, refused


def test_every_admin_only_table_is_a_real_tenant_table():
    """A misspelt key would withhold nothing and gate nothing, silently."""
    tenant = set(L.TENANT_DIRECT) | set(L.TENANT_VIA)
    unknown = set(L.ADMIN_ONLY_TABLES) - tenant
    assert not unknown, unknown
    for table, reason in L.ADMIN_ONLY_TABLES.items():
        assert "withheld" in reason, table


# --- 2. the kill switch ---------------------------------------------------------------------

def _revoke(e):
    r = e.c.post("/organisations/revoke_key", params={"confirm_org_name": "Acme"},
                 headers=e.owner)
    assert r.status_code == 200, r.text


def _reads_engagement(e, hdr, eng=None):
    eng = e.eng if eng is None else eng
    return (e.c.get(f"/assurance/engagements/{eng}", headers=hdr).status_code,
            e.c.get(f"/assurance/engagements/{eng}/lineage", headers=hdr).status_code)


def _mint_bearer(e):
    return e.c.post("/auth/token", headers=e.basic,
                    data={"grant_type": "client_credentials"})


def _bearer(e):
    r = _mint_bearer(e)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _published_event():
    return json.dumps({"type": "org.wbcsd.pact.ProductFootprint.PublishedEvent.3",
                       "specversion": "1.0", "id": str(uuid.uuid4()),
                       "source": "//buyer.example/3/events",
                       "time": "2026-01-01T00:00:00Z",
                       "data": {"pfIds": [str(uuid.uuid4())]}})


def _pact_reads(e, bearer):
    """Status of each /3 route for one bearer: list, get-by-id, events."""
    return (e.c.get("/3/footprints", headers=bearer).status_code,
            e.c.get(f"/3/footprints/{e.pf_id}", headers=bearer).status_code,
            e.c.post("/3/events", content=_published_event(),
                     headers={**bearer,
                              "content-type": "application/cloudevents+json"}).status_code)


def _every_credential(e, bearer):
    """One status per credential type the tenant issues."""
    return {
        "org key": e.c.get("/activities", headers=e.owner).status_code,
        "admin token": e.c.get("/activities", headers=e.admin).status_code,
        "auditor token": e.c.get("/activities", headers=e.auditor).status_code,
        "assuror token": _reads_engagement(e, e.assuror),
        "PACT client": _mint_bearer(e).status_code,
        "PACT bearer": _pact_reads(e, bearer),
    }


_ALIVE = {"org key": 200, "admin token": 200, "auditor token": 200,
          "assuror token": (200, 200), "PACT client": 200, "PACT bearer": (200, 200, 200)}
_DEAD = {"org key": 401, "admin token": 401, "auditor token": 401,
         "assuror token": (401, 401), "PACT client": 401, "PACT bearer": (401, 401, 401)}


def test_the_assuror_token_dies_with_the_kill_switch(env):
    """Reproduced on 43ef39b: after revoke_key the org key was 401 on `/activities`, and
    the assuror token was 200 on the engagement and 200 on the lineage."""
    assert _reads_engagement(env, env.assuror) == (200, 200)
    _revoke(env)
    assert env.c.get("/activities", headers=env.owner).status_code == 401
    assert _reads_engagement(env, env.assuror) == (401, 401), \
        "the assuror's token outlived the tenant's kill switch"


def test_a_partner_cannot_mint_a_bearer_after_the_kill_switch(env):
    """Reproduced on 43ef39b: `/auth/token` kept issuing fresh bearer tokens."""
    assert _mint_bearer(env).status_code == 200
    _revoke(env)
    r = _mint_bearer(env)
    assert r.status_code == 401, \
        f"a partner minted a bearer after revocation ({r.status_code})"
    assert "access_token" not in r.text
    # Refused the same way as a wrong secret: the reason is not the partner's business.
    assert r.json()["error"] == "invalid_client"


def test_a_live_bearer_dies_with_the_kill_switch(env):
    """Reproduced on 43ef39b: a bearer minted before revoke_key kept reading every
    published footprint and kept posting events."""
    bearer = _bearer(env)
    assert _pact_reads(env, bearer) == (200, 200, 200)
    _revoke(env)
    assert _pact_reads(env, bearer) == (401, 401, 401), \
        "a PACT bearer outlived the tenant's kill switch"
    body = env.c.get("/3/footprints", headers=bearer).json()
    assert body["code"] == "AccessDenied"
    assert env.pf_id not in json.dumps(body)


def test_revoking_the_organisation_key_stops_every_credential_it_issued(env):
    bearer = _bearer(env)
    assert _every_credential(env, bearer) == _ALIVE
    _revoke(env)
    assert _every_credential(env, bearer) == _DEAD


def test_a_dead_assuror_token_is_not_an_existence_oracle(env):
    """Refused on a real engagement, it must answer exactly as it does on an unknown id,
    or the holder of a dead token learns which ids are real."""
    _revoke(env)
    for suffix in ("", "/lineage"):
        real = env.c.get(f"/assurance/engagements/{env.eng}{suffix}", headers=env.assuror)
        unknown = env.c.get(f"/assurance/engagements/999999{suffix}", headers=env.assuror)
        assert (real.status_code, real.json().get("detail")) == \
            (unknown.status_code, unknown.json().get("detail")) == (401, GENERIC_401), \
            f"{suffix}: {real.text[:160]} vs {unknown.text[:160]}"


def test_the_tenant_cannot_undo_its_own_kill_switch(env):
    """`rotate_key` needs a live admin credential, and none resolves while revoked. This
    pins the documented semantics: restoring is an operator action."""
    _revoke(env)
    for hdr in (env.owner, env.admin):
        assert env.c.post("/organisations/rotate_key", headers=hdr).status_code == 401


def test_restoring_the_organisation_brings_every_credential_back_alike(env):
    """THE REVERSE. A suspension, read when each credential is used: an operator who
    clears the flag gets back every credential that is otherwise valid, as API tokens
    already came back. Then a rotation replaces the org key and nothing else."""
    bearer = _bearer(env)
    _revoke(env)
    assert _every_credential(env, bearer) == _DEAD

    org = env.db.get(Organisation, env.org.id)
    env.db.refresh(org)
    org.api_key_revoked = False                       # the operator's restore
    env.db.commit()
    assert _every_credential(env, bearer) == _ALIVE

    r = env.c.post("/organisations/rotate_key", headers=env.owner)
    assert r.status_code == 200, r.text
    old_owner = dict(env.owner)
    env.owner = {H: r.json()["api_key"]}
    assert env.c.get("/activities", headers=old_owner).status_code == 401
    assert _every_credential(env, bearer) == _ALIVE


def test_another_tenants_kill_switch_does_not_reach_this_one(env):
    """The flag is read on the organisation that issued each credential, not any other."""
    bearer = _bearer(env)
    r = env.c.post("/organisations/revoke_key", params={"confirm_org_name": "Other"},
                   headers={H: "otherkey"})
    assert r.status_code == 200, r.text
    assert env.c.get("/activities", headers={H: "otherkey"}).status_code == 401
    assert _every_credential(env, bearer) == _ALIVE


def test_the_kill_switch_is_read_through_one_predicate():
    """A shared rule with one reader and N partial copies is how this defect happened:
    `_resolve_principal` read `api_key_revoked` and the other three credential paths did
    not. Every READ of the flag in `app/` must be inside
    `models.organisation_accepts_credentials`. Writes (revoke, rotate) are fine."""
    root = pathlib.Path(main_mod.__file__).resolve().parent
    readers = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        parent = {child: node for node in ast.walk(tree)
                  for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "api_key_revoked" \
                    and isinstance(node.ctx, ast.Load):
                fn = parent.get(node)
                while fn is not None and not isinstance(
                        fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn = parent.get(fn)
                readers.append((path.relative_to(root).as_posix(),
                                fn.name if fn else "<module>", node.lineno))
    assert readers, "found no read of the flag at all; this test would check nothing"
    assert {(p, name) for p, name, _ln in readers} == \
        {("models.py", "organisation_accepts_credentials")}, readers

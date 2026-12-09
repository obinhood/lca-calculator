"""The assuror's engagement token can be revoked without minting another.

Reproduced on b502686: the assurance routes were create, findings, resolve, conclude,
grant_access, the engagement and its lineage, the evidence pack and the list. None ended
a token. A granted token read (200, 200); POST and DELETE on `.../revoke_access`,
`.../revoke` and `.../access` all answered 404 and the token still read; the only way to
end it was `grant_access` again, which returned a NEW token that read (200, 200) until
its own expiry, 180 days later. Short of that, a leaked token lived until its expiry, up
to 60 days past conclusion (#126).

Pinned below, section by section: (1) revocation ends the token at once and destroys the
credential; (2) the gate is `grant_access`'s and a foreign engagement answers as a missing
one; (3) nothing live is a 200 that cannot be read as "a token was live"; (4) revoked is
its own state on every surface; (5) a re-grant issues a new token; (6) the revocation
names its principal and time; (7) the response carries no token material. Every refusal
has a positive control beside it. Time is the stopped clock of test_assuror_token_expiry.
"""
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import ApiToken, AssuranceEngagement, EmissionFactor, Organisation, User
from app.services import assurance as assurance_mod
from app.services import calc

H = "X-API-Key"
A = "X-Assurance-Token"
GENERIC_401 = "valid X-API-Key (owner) or X-Assurance-Token required"
T0 = datetime(2027, 1, 4, 9, 0, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)
RESPONSE_KEYS = {"engagement_id", "ended_a_live_token", "assuror_access", "note"}


def _iso(dt):
    return dt.isoformat()


def _org(db, name, key):
    o = Organisation(name=name, api_key_hash=main_mod._hash_key(key))
    db.add(o); db.commit(); db.refresh(o)
    return o


def _token(db, org, secret, scopes, user_id=None):
    db.add(ApiToken(organisation_id=org.id, user_id=user_id, label=secret,
                    token_hash=main_mod._hash_key(secret), scopes=scopes,
                    expires_at=_iso(datetime.now(timezone.utc) + 30 * DAY)))
    db.commit()
    return secret


def _person(db, org, email, role, secret, scopes):
    u = User(organisation_id=org.id, email=email, role=role, status="active")
    db.add(u); db.commit(); db.refresh(u)
    return _token(db, org, secret, scopes, user_id=u.id), u.id


def _filed_engagement(c, hdr):
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           "2025-01-15,electricity,,HQ,1000,kWh,GB\n")
    c.post("/activities/upload_csv", headers=hdr,
           files={"file": ("a.csv", io.BytesIO(csv.encode()), "text/csv")})
    run = c.post("/calculate/run", headers=hdr).json()["run"]["id"]
    eng = c.post("/assurance/engagements", headers=hdr,
                 params={"run_id": run, "standard": "ISSA_5000",
                         "level": "reasonable"}).json()["id"]
    return run, eng


@pytest.fixture
def env(monkeypatch):
    """Two tenants, a person in every role, a filed engagement each, a stopped clock."""
    clock = SimpleNamespace(now=T0)
    monkeypatch.setattr(calc, "utcnow", lambda: clock.now, raising=False)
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
    e = SimpleNamespace(clock=clock, c=TestClient(main_mod.app), db=db, Session=Session)
    e.org = _org(db, "Acme", "orgkey")
    e.owner = {H: "orgkey"}
    secret, e.admin_id = _person(db, e.org, "admin@acme.test", "admin", "adm", "admin")
    e.admin = {H: secret}
    e.ops = {H: _person(db, e.org, "ops@acme.test", "admin", "ops", "admin")[0]}
    e.member = {H: _person(db, e.org, "member@acme.test", "member", "mem", "write")[0]}
    e.auditor = {H: _person(db, e.org, "auditor@firm.test", "auditor", "aud", "read")[0]}
    e.reader = {H: _token(db, e.org, "ro", "read")}
    e.run, e.eng = _filed_engagement(e.c, e.owner)
    _org(db, "Other", "otherkey"); e.other_owner = {H: "otherkey"}
    _, e.other_eng = _filed_engagement(e.c, e.other_owner)
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _grant(e, hdr=None, eng=None):
    eng = e.eng if eng is None else eng
    return e.c.post(f"/assurance/engagements/{eng}/grant_access",
                    headers=e.owner if hdr is None else hdr)


def _assuror(e, hdr=None, eng=None):
    r = _grant(e, hdr, eng)
    assert r.status_code == 200, r.text
    return {A: r.json()["assurance_token"]}


def _revoke(e, hdr=None, eng=None):
    eng = e.eng if eng is None else eng
    return e.c.post(f"/assurance/engagements/{eng}/revoke_access",
                    headers=e.owner if hdr is None else hdr)


def _revoked(e, hdr=None):
    r = _revoke(e, hdr)
    assert r.status_code == 200, r.text
    assert r.json()["ended_a_live_token"] is True, r.text
    return r.json()


def _reads(e, hdr, eng=None):
    eng = e.eng if eng is None else eng
    return (e.c.get(f"/assurance/engagements/{eng}", headers=hdr).status_code,
            e.c.get(f"/assurance/engagements/{eng}/lineage", headers=hdr).status_code)


def _access(e):
    """The engagement view's `assuror_access` block."""
    r = e.c.get(f"/assurance/engagements/{e.eng}", headers=e.owner)
    assert r.status_code == 200, r.text
    return r.json()["engagement"]["assuror_access"]


def _listed(e):
    r = e.c.get("/assurance/engagements", headers=e.owner)
    assert r.status_code == 200, r.text
    return next(i for i in r.json()["items"] if i["id"] == e.eng)


def _row(e, eng=None):
    e.db.expire_all()                   # read what the app committed, not a cached copy
    return e.db.get(AssuranceEngagement, e.eng if eng is None else eng)


def _conclude(e):
    r = e.c.post(f"/assurance/engagements/{e.eng}/conclude", headers=e.owner,
                 params={"opinion": "qualified"})
    assert r.status_code == 200, r.text


# --- 1. revocation ends the token at once --------------------------------------------------

def test_revoking_ends_the_token_at_once(env):
    """Reproduced on b502686: no route did this; the token read (200, 200) throughout."""
    tok = _assuror(env)
    assert _reads(env, tok) == (200, 200)             # positive control: it was live
    _revoked(env)
    assert _reads(env, tok) == (401, 401), "a revoked token still reads"
    # Not by expiry: the clock has not moved and the grant's own expiry is months away.
    assert env.clock.now == T0 and _row(env).access_token_expires_at == _iso(T0 + 180 * DAY)


def test_a_revoked_token_is_refused_exactly_as_an_unknown_id_is(env):
    """A revoked token must not tell its holder which engagement ids are real."""
    tok = _assuror(env)
    _revoked(env)
    for suffix in ("", "/lineage"):
        real = env.c.get(f"/assurance/engagements/{env.eng}{suffix}", headers=tok)
        unknown = env.c.get(f"/assurance/engagements/999999{suffix}", headers=tok)
        assert (real.status_code, real.json().get("detail")) == \
            (unknown.status_code, unknown.json().get("detail")) == (401, GENERIC_401), \
            f"{suffix}: {real.text[:160]} vs {unknown.text[:160]}"


def test_revoking_destroys_the_credential_rather_than_flagging_it(env):
    """The hash is cleared: no reader that matches the hash can admit the token again,
    whatever it forgets to check."""
    _assuror(env)
    assert _row(env).access_token_hash is not None
    _revoked(env)
    assert _row(env).access_token_hash is None


def test_a_revocation_record_alone_refuses_the_token(env):
    """The second guard: the reader admits only a token `assuror_access` calls live, and
    a recorded revocation is never live, even beside a hash (a row restored, or written
    by hand). Planted, because the app itself always clears the hash."""
    tok = _assuror(env)
    row = _row(env)
    row.access_revoked_at = _iso(T0)
    env.db.commit()
    assert _row(env).access_token_hash is not None
    assert _reads(env, tok) == (401, 401), "a recorded revocation did not refuse the token"


def test_revoking_leaves_every_other_credential_alone(env):
    """The owner, the tenant's own read token and another tenant's assuror still read."""
    other = _assuror(env, env.other_owner, env.other_eng)
    _assuror(env)
    _revoked(env)
    assert _reads(env, env.owner) == (200, 200)
    assert _reads(env, env.auditor) == (200, 200)
    assert _reads(env, other, env.other_eng) == (200, 200)


# --- 2. authorisation ----------------------------------------------------------------------

@pytest.mark.parametrize("who,status", [("member", 403), ("auditor", 403), ("reader", 403),
                                        ("assuror", 401)])
def test_a_credential_below_tenant_admin_cannot_revoke(env, who, status):
    """The gate `grant_access` takes: a member's write token and both read tokens are
    refused (403); the assuror's own token is no tenant credential at all (401). In every
    case the assuror keeps reading and nothing is recorded."""
    tok = _assuror(env)
    r = _revoke(env, tok if who == "assuror" else getattr(env, who))
    assert r.status_code == status, f"{who} revoked the assuror: {r.text[:200]}"
    assert _reads(env, tok) == (200, 200), f"a refused {who} call still cut the assuror off"
    assert _row(env).access_revoked_at is None


def test_another_tenants_engagement_answers_exactly_as_a_nonexistent_one(env):
    """Identical 404s, so a tenant admin cannot learn which engagement ids exist, and
    the other tenant's assuror is untouched."""
    theirs = _assuror(env, env.other_owner, env.other_eng)
    foreign = _revoke(env, env.owner, env.other_eng)
    missing = _revoke(env, env.owner, 999999)
    assert foreign.status_code == missing.status_code == 404, (foreign.text, missing.text)
    assert foreign.json() == missing.json()
    assert _reads(env, theirs, env.other_eng) == (200, 200)
    assert _row(env, env.other_eng).access_revoked_at is None


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_an_owner_or_admin_may_revoke(env, who):
    """The positive control for the gate."""
    tok = _assuror(env)
    r = _revoke(env, getattr(env, who))
    assert r.status_code == 200, r.text
    assert r.json()["ended_a_live_token"] is True
    assert _reads(env, tok) == (401, 401)


# --- 3. nothing live: a 200 that says so -------------------------------------------------

def _assert_no_op(r, access_before):
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == RESPONSE_KEYS, body
    assert body["ended_a_live_token"] is False, body
    assert body["assuror_access"] == access_before, body
    assert "nothing was changed" in body["note"]


def test_revoking_twice_keeps_the_first_revocation(env):
    """A second call, by another admin and later, is a no-op: it must not overwrite who
    revoked the token and when, nor say that it ended one."""
    _assuror(env)
    first = _revoked(env, env.admin)
    env.clock.now = T0 + 3 * DAY
    _assert_no_op(_revoke(env, env.ops), first["assuror_access"])
    assert _access(env) == first["assuror_access"]
    assert (first["assuror_access"]["revoked_by"], first["assuror_access"]["revoked_at"]) \
        == ("user:admin@acme.test", _iso(T0))


def test_revoking_when_nothing_was_ever_granted_records_nothing(env):
    _assert_no_op(_revoke(env), None)
    assert _access(env) is None                     # still "never granted", not revoked
    assert _row(env).access_revoked_at is None


@pytest.mark.parametrize("how", ["stored expiry", "assembly period"])
def test_revoking_an_expired_token_leaves_it_expired(env, how):
    """Not relabelled revoked: the clock ended it, and the record keeps saying so."""
    _assuror(env)
    if how == "stored expiry":
        env.clock.now = T0 + 180 * DAY
    else:
        env.clock.now = C = T0 + 10 * DAY
        _conclude(env)
        env.clock.now = C + 60 * DAY
    before = _access(env)
    assert before["status"] == "expired" and before["expired"] is True
    _assert_no_op(_revoke(env), before)
    assert _access(env) == before
    assert _row(env).access_revoked_at is None


def test_of_two_concurrent_revokes_only_the_first_records_itself(env, monkeypatch):
    """The write is conditional on no revocation being recorded. Here a second admin's
    revoke commits between this call reading the token as live and writing: this call
    must report that it ended nothing, and leave the other's record as it is."""
    _assuror(env)
    real, raced = assurance_mod.assuror_access, []

    def racing(eng):
        seen = real(eng)
        if not raced:                    # this call has just read "live"; the other commits
            raced.append(eng.id)
            s = env.Session()
            s.query(AssuranceEngagement).filter(AssuranceEngagement.id == eng.id).update(
                {"access_token_hash": None, "access_revoked_at": _iso(T0 - SECOND),
                 "access_revoked_actor": "user:ops@acme.test"})
            s.commit(); s.close()
        return seen

    monkeypatch.setattr(assurance_mod, "assuror_access", racing)
    r = _revoke(env, env.admin)
    assert raced == [env.eng] and r.status_code == 200, r.text
    assert r.json()["ended_a_live_token"] is False, r.text
    monkeypatch.setattr(assurance_mod, "assuror_access", real)
    assert (_access(env)["revoked_by"], _access(env)["revoked_at"]) == \
        ("user:ops@acme.test", _iso(T0 - SECOND))


# --- 4. revoked is its own state, wherever the state is shown ------------------------------

def test_the_engagement_view_shows_revoked_never_live_expired_or_never_granted(env):
    assert _access(env) is None                                       # never granted
    _assuror(env)
    live = _access(env)
    assert live["status"] == "live" and live["expired"] is False      # positive control
    _revoked(env, env.admin)
    assert _access(env) == {"status": "revoked", "granted_at": _iso(T0),
                            "granted_by": "org_key", "granted_by_unknown_reason": None,
                            "revoked_at": _iso(T0), "revoked_by": "user:admin@acme.test"}
    # Long after the grant's own expiry it is still revoked, not expired.
    env.clock.now = T0 + 400 * DAY
    assert _access(env)["status"] == "revoked"
    assert "expired" not in _access(env)


def test_the_engagement_list_shows_the_same_state_as_the_view(env):
    """The list served the grant's columns alone, so a revoked token — like one expired
    by conclusion — kept the future `access_token_expires_at` its grant carried and read
    as live. It now carries the view's block beside them."""
    assert _listed(env)["assuror_access"] is None
    _assuror(env)
    assert _listed(env)["assuror_access"] == _access(env)
    assert _listed(env)["assuror_access"]["status"] == "live"
    _revoked(env)
    item = _listed(env)
    assert item["assuror_access"] == _access(env)
    assert item["assuror_access"]["status"] == "revoked"
    assert item["access_revoked_at"] == _iso(T0)
    assert "access_token_hash" not in item


def test_an_expired_token_is_listed_as_expired(env):
    """The same block for the other dead state: concluded, past the assembly period."""
    _assuror(env)
    env.clock.now = C = T0 + 10 * DAY
    _conclude(env)
    env.clock.now = C + 60 * DAY
    item = _listed(env)
    assert item["assuror_access"]["status"] == "expired"
    assert item["access_token_expires_at"] == _iso(T0 + 180 * DAY)   # the raw column


def test_the_export_carries_the_revocation_and_never_the_hash(env):
    tok = _assuror(env)
    _revoked(env, env.admin)
    r = env.c.get("/organisations/export", headers=env.owner)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json()["data"]["assurance_engagements"] if x["id"] == env.eng)
    assert (row["access_revoked_at"], row["access_revoked_actor"],
            row["access_revoked_actor_user_id"]) == (_iso(T0), "user:admin@acme.test",
                                                     env.admin_id)
    assert "access_token_hash" not in row
    assert tok[A] not in r.text


def test_the_evidence_pack_neither_shows_access_nor_moves_on_revocation(env):
    """The pack is evidence about the run; who may read it is not. It carries no access
    state to mislabel, and revoking does not move either of its stamps."""
    _assuror(env)

    def pack():
        r = env.c.get("/assurance/evidence_pack", headers=env.owner,
                      params={"run_id": env.run, "uncertainty_iterations": 1000})
        assert r.status_code == 200, r.text
        return r

    before = pack()
    _revoked(env)
    after = pack()
    for word in ("assuror_access", "access_token", "access_granted", "access_revoked",
                 "Assurance-Token"):
        assert word not in after.text, word
    for stamp in ("content_hash", "current_state_hash"):
        assert after.json()["pack"][stamp] == before.json()["pack"][stamp], stamp


# --- 5. re-grant after revoke --------------------------------------------------------------

def test_a_grant_after_a_revocation_issues_a_new_token(env):
    old = _assuror(env)
    _revoked(env)
    env.clock.now = T1 = T0 + 5 * DAY
    new = _assuror(env)
    assert new != old
    assert _reads(env, new) == (200, 200)
    assert _reads(env, old) == (401, 401)
    assert _access(env) == {"status": "live", "granted_at": _iso(T1),
                            "granted_by": "org_key", "granted_by_unknown_reason": None,
                            "expires_at": _iso(T1 + 180 * DAY),
                            "effective_expires_at": _iso(T1 + 180 * DAY), "expired": False}
    row = _row(env)
    assert (row.access_revoked_at, row.access_revoked_actor,
            row.access_revoked_actor_user_id) == (None, None, None)
    # ...and the new token can itself be revoked.
    _revoked(env)
    assert _reads(env, new) == (401, 401)


def test_a_refused_grant_leaves_the_revocation_in_place(env):
    """After the assembly period a grant is refused (409, #126) and changes nothing:
    the revocation stays recorded rather than being cleared by a grant that failed."""
    _assuror(env)
    env.clock.now = C = T0 + 10 * DAY
    _conclude(env)
    _revoked(env)
    before = _access(env)
    env.clock.now = C + 60 * DAY
    r = _grant(env)
    assert r.status_code == 409, r.text
    assert _access(env) == before
    assert _row(env).access_token_hash is None


# --- 6. who revoked it, and when -----------------------------------------------------------

@pytest.mark.parametrize("who", ["admin", "owner"])
def test_the_revocation_names_its_principal_and_the_time(env, who):
    """A named admin by email and id; the org key, which names no person, as itself."""
    _assuror(env)
    env.clock.now = T1 = T0 + 2 * DAY
    body = _revoked(env, getattr(env, who))
    actor, uid = (("user:admin@acme.test", env.admin_id) if who == "admin"
                  else ("org_key", None))
    assert (body["assuror_access"]["revoked_by"], body["assuror_access"]["revoked_at"]) \
        == (actor, _iso(T1))
    row = _row(env)
    assert (row.access_revoked_actor, row.access_revoked_actor_user_id,
            row.access_revoked_at) == (actor, uid, _iso(T1))


# --- 7. no token material ------------------------------------------------------------------

def test_the_revoke_response_carries_no_token_material(env):
    """`revoke_access` is a tenant-admin route that must never emit or re-issue a
    credential: its whole body is the state, with no token and no hash."""
    tok = _assuror(env)
    stored = _row(env).access_token_hash
    r = _revoke(env)
    assert r.status_code == 200, r.text
    assert set(r.json()) == RESPONSE_KEYS
    assert set(r.json()["assuror_access"]) == {"status", "granted_at", "granted_by",
                                               "granted_by_unknown_reason", "revoked_at",
                                               "revoked_by"}
    for secret in (tok[A], stored, "assurance_token"):
        assert secret not in r.text
    assert _reads(env, tok) == (401, 401)


def test_a_member_cannot_reissue_after_a_revocation(env):
    """The credential-emitter rule after a revocation: the only route that issues a token
    is still `grant_access`, and a member's write token is still refused it."""
    _assuror(env)
    _revoked(env)
    r = _grant(env, env.member)
    assert r.status_code == 403, r.text
    assert "assurance_token" not in r.text
    assert _access(env)["status"] == "revoked"

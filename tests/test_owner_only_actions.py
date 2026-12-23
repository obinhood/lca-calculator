"""Only the tenant's OWNER may delete it, take or kill its key, or make, change, lock out
or act as an owner.

`models.User` reserves deleting the tenant to an owner, and `DELETE /organisations/self`
said so in its own docstring, while its gate, `require_tenant_admin`, admitted an
admin-role credential too. Reproduced on main through the API alone: an admin's token
deleted the tenant (200, `verified_no_orphans` true), and the org key answered 401
afterwards. Gating the delete alone would not have been enough. The same admin could
create an owner (`POST /users`, role owner), mint that owner a token (`POST /tokens`),
suspend the real owner (the last-owner guard counted the puppet), and rotate the org
key, which hands over the tenant's root credential. Each of those answered 200 on main.

WHO IS THE OWNER. A user whose role is `owner`, holding an admin-scope token, and the
organisation key: the tenant's root credential, which creates the first owner and which
the engagement reader has always called "X-API-Key (owner)". A token with NO user is not
an owner, whatever its scope. It still administers the tenant (`may_administer`), so an
integration that manages members keeps working, but every action here refuses it.

The people and their tokens are seeded as rows, so that no fixture depends on the gate
under test; every action is then taken through the API. How a real tenant bootstraps
its first owner through the API is pinned on its own. Every refusal is checked against
the database, not the response, and has a positive control beside it on the same check,
so a check that could never see the action happen cannot pass.
"""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app.models import ApiToken, Organisation, User

H = "X-API-Key"


class Env:
    pass


def _mint(e, hdr, label, **params):
    """POST /tokens as a client sends it: the label in the body, codes in the query."""
    return e.c.post("/tokens", headers=hdr, params=params, json={"label": label})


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
    e = Env()
    e.c, e.db = TestClient(main_mod.app), Session()
    org = Organisation(name="Acme", api_key_hash=main_mod._hash_key("orgkey"))
    e.db.add(org); e.db.commit(); e.db.refresh(org)
    e.org_id = org.id
    e.hdr = {"org_key": {H: "orgkey"}}
    e.user_ids, e.token_ids = {}, {}
    for name, role in (("owner", "owner"), ("owner2", "owner"), ("admin", "admin"),
                       ("member", "member")):
        u = User(organisation_id=org.id, email=f"{name}@acme.test", role=role,
                 status="active")
        e.db.add(u); e.db.commit(); e.db.refresh(u)
        e.user_ids[name] = u.id
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    for who, holder, scopes in (("owner", "owner", "admin"), ("owner2", "owner2", "admin"),
                                ("admin", "admin", "admin"), ("member", "member", "write"),
                                ("owner_write", "owner", "write"),
                                ("admin_write", "admin", "write"),
                                ("userless_admin", None, "admin"),
                                ("userless_write", None, "write")):
        t = ApiToken(organisation_id=org.id, user_id=e.user_ids.get(holder), label=who,
                     token_hash=main_mod._hash_key(f"secret-{who}"), scopes=scopes,
                     expires_at=expires)
        e.db.add(t); e.db.commit(); e.db.refresh(t)
        e.hdr[who] = {H: f"secret-{who}"}
        e.token_ids[who] = t.id
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.clear()
        e.db.close()


def _db(e):
    e.db.expire_all()
    return e.db


def _status(e, who):
    return _db(e).get(User, e.user_ids[who]).status


def _tokens_held_by(e, who):
    return _db(e).query(ApiToken).filter(ApiToken.user_id == e.user_ids[who]).count()


def _set_status(e, hdr, who, status):
    return e.c.post(f"/users/{e.user_ids[who]}/status", headers=hdr,
                    params={"status": status})


def _reinstate_owner2(e, hdr):
    assert _set_status(e, e.hdr["org_key"], "owner2", "suspended").status_code == 200
    return _set_status(e, hdr, "owner2", "active")


# (what the caller tries, whether it happened) — "happened" is read from the database or
# from the org key's own answer, never from the response being judged.
OWNER_ONLY = {
    "delete the tenant": (
        lambda e, h: e.c.delete("/organisations/self", headers=h, params={
            "confirm_org_name": "Acme", "confirm_irreversible": "true"}),
        lambda e: _db(e).get(Organisation, e.org_id) is None),
    "rotate the org key": (
        lambda e, h: e.c.post("/organisations/rotate_key", headers=h),
        lambda e: e.c.get("/me", headers=e.hdr["org_key"]).status_code == 401),
    "revoke the org key": (
        lambda e, h: e.c.post("/organisations/revoke_key", headers=h,
                              params={"confirm_org_name": "Acme"}),
        lambda e: _db(e).get(Organisation, e.org_id).api_key_revoked is True),
    "create an owner": (
        lambda e, h: e.c.post("/users", headers=h,
                              json={"email": "puppet@acme.test", "role": "owner"}),
        lambda e: _db(e).query(User).filter(User.email == "puppet@acme.test").count() == 1),
    "suspend an owner": (
        lambda e, h: _set_status(e, h, "owner2", "suspended"),
        lambda e: _status(e, "owner2") == "suspended"),
    "reinstate an owner": (
        _reinstate_owner2,
        lambda e: _status(e, "owner2") == "active"),
    "issue a token to an owner": (
        lambda e, h: _mint(e, h, "p", scopes="admin", user_id=e.user_ids["owner2"]),
        lambda e: _tokens_held_by(e, "owner2") == 2),
    "revoke an owner's token": (
        lambda e, h: e.c.post(f"/tokens/{e.token_ids['owner2']}/revoke", headers=h),
        lambda e: _db(e).get(ApiToken, e.token_ids["owner2"]).revoked_at is not None),
}

# Tenant administration that is NOT about an owner: an admin and a user-less admin-scope
# token keep every one of these, so no existing integration loses a capability.
ADMINISTRATION = {
    "create a member": (
        lambda e, h: e.c.post("/users", headers=h,
                              json={"email": "joiner@acme.test", "role": "member"}),
        lambda e: _db(e).query(User).filter(User.email == "joiner@acme.test").count() == 1),
    "create an admin": (
        lambda e, h: e.c.post("/users", headers=h,
                              json={"email": "deputy@acme.test", "role": "admin"}),
        lambda e: _db(e).query(User).filter(User.email == "deputy@acme.test").count() == 1),
    "suspend a member": (
        lambda e, h: _set_status(e, h, "member", "suspended"),
        lambda e: _status(e, "member") == "suspended"),
    "issue a token to a member": (
        lambda e, h: _mint(e, h, "m", scopes="write", user_id=e.user_ids["member"]),
        lambda e: _tokens_held_by(e, "member") == 2),
    "issue a user-less admin token": (
        lambda e, h: _mint(e, h, "ci", scopes="admin"),
        lambda e: _db(e).query(ApiToken).filter(ApiToken.user_id.is_(None),
                                                ApiToken.label == "ci").count() == 1),
    "revoke a member's token": (
        lambda e, h: e.c.post(f"/tokens/{e.token_ids['member']}/revoke", headers=h),
        lambda e: _db(e).get(ApiToken, e.token_ids["member"]).revoked_at is not None),
}


@pytest.mark.parametrize("action", list(OWNER_ONLY))
@pytest.mark.parametrize("who", ["admin", "userless_admin"])
def test_an_administrator_who_is_not_the_owner_is_refused(env, who, action):
    """Each answered 200 on main. The tenant, its key and its owner must be untouched."""
    do, happened = OWNER_ONLY[action]
    r = do(env, env.hdr[who])
    assert r.status_code == 403, f"{who} may {action}: {r.status_code} {r.text[:200]}"
    assert "owner" in r.json()["detail"]
    assert not happened(env), f"{who} was refused but the action happened: {action}"
    assert _db(env).get(Organisation, env.org_id) is not None
    assert env.c.get("/me", headers=env.hdr["owner"]).status_code == 200
    assert env.c.get("/me", headers=env.hdr["org_key"]).status_code == 200


@pytest.mark.parametrize("action", list(OWNER_ONLY))
@pytest.mark.parametrize("who", ["owner", "org_key"])
def test_the_owner_and_the_organisation_key_may(env, who, action):
    """The positive control, on the same check: a gate refusing everyone, or a check that
    cannot see the action happen, would pass the refusals above."""
    do, happened = OWNER_ONLY[action]
    r = do(env, env.hdr[who])
    assert r.status_code == 200, f"{who} may not {action}: {r.status_code} {r.text[:200]}"
    assert happened(env), f"200 but nothing happened: {action}"


@pytest.mark.parametrize("action", list(OWNER_ONLY))
@pytest.mark.parametrize("who", ["member", "owner_write", "admin_write", "userless_write"])
def test_a_credential_that_may_not_administer_is_refused_as_before(env, who, action):
    """A member's write token, and an owner's, an admin's or a user-less token with only
    write scope: the owner gate needs the admin scope as well as the role, as the admin
    gate always did."""
    do, happened = OWNER_ONLY[action]
    r = do(env, env.hdr[who])
    assert r.status_code == 403, f"{who} may {action}: {r.status_code} {r.text[:200]}"
    assert not happened(env)


@pytest.mark.parametrize("action", list(ADMINISTRATION))
@pytest.mark.parametrize("who", ["admin", "userless_admin"])
def test_an_administrator_still_manages_everyone_but_the_owner(env, who, action):
    do, happened = ADMINISTRATION[action]
    r = do(env, env.hdr[who])
    assert r.status_code == 200, f"{who} may not {action}: {r.status_code} {r.text[:200]}"
    assert happened(env)


def test_a_tenant_bootstraps_its_first_owner_with_the_organisation_key(env):
    """How every tenant starts, through the API: the organisation key creates the first
    owner and mints the owner's token, and that token then acts as the owner. If the
    organisation key were not an owner, no tenant could ever get one."""
    org_key = env.hdr["org_key"]
    r = env.c.post("/users", headers=org_key, json={"email": "founder@acme.test",
                                                    "role": "owner"})
    assert r.status_code == 200, r.text
    t = _mint(env, org_key, "founder", scopes="admin", user_id=r.json()["id"])
    assert t.status_code == 200, t.text
    me = env.c.get("/me", headers={H: t.json()["api_key"]}).json()
    assert me["user"]["role"] == "owner"
    assert me.get("may_act_as_owner") is True
    assert env.c.get("/me", headers=org_key).json().get("may_act_as_owner") is True


def test_a_token_with_no_user_administers_but_is_never_the_owner(env):
    """The decision this change makes explicit. `Principal.may_administer` consults a role
    only when the credential has a user, so a user-less admin-scope token (a CI job, a
    consultancy) administers the tenant. It has no role to be an owner by, so it may not
    delete the tenant, take its key, or make itself an owner."""
    hdr = env.hdr["userless_admin"]
    me = env.c.get("/me", headers=hdr).json()
    assert me["user"] is None and me["may_administer"] is True
    assert me.get("may_act_as_owner") is False
    assert env.c.get("/users", headers=hdr).status_code == 200
    assert env.c.post("/users", headers=hdr, json={"email": "p@acme.test",
                                                   "role": "owner"}).status_code == 403
    assert env.c.post("/organisations/rotate_key", headers=hdr).status_code == 403
    assert env.c.get("/me", headers=env.hdr["org_key"]).status_code == 200


@pytest.mark.parametrize("who", ["owner", "org_key", "admin", "userless_admin", "member",
                                 "owner_write", "admin_write", "userless_write"])
def test_me_says_whether_a_credential_may_act_as_the_owner(env, who):
    """GET /me promises it cannot disagree with what the next request may do, so it says
    whether the owner gate admits this credential. Probed against the real gate with a
    delete whose confirmation is wrong: the owner gets past the gate to the 400, everyone
    else stops at the 403, and nothing is deleted either way."""
    me = env.c.get("/me", headers=env.hdr[who])
    assert me.status_code == 200, me.text
    probe = env.c.delete("/organisations/self", headers=env.hdr[who], params={
        "confirm_org_name": "not Acme", "confirm_irreversible": "true"})
    assert probe.status_code in (400, 403), probe.text
    assert me.json().get("may_act_as_owner") is (probe.status_code == 400), (who, probe.text)
    assert _db(env).get(Organisation, env.org_id) is not None


# Whether a refusal tells the credential it may (still) manage users and tokens.
_PROMISES_MANAGEMENT = re.compile(r"\bmay (still )?manage\b")


@pytest.mark.parametrize("action", list(OWNER_ONLY))
@pytest.mark.parametrize("who", ["admin", "userless_admin", "member", "owner_write",
                                 "admin_write", "userless_write"])
def test_a_refusal_never_promises_what_the_next_request_refuses(env, who, action):
    """The owner's refusal told EVERY credential it refused that "an admin, or a token with
    no user, may manage every other user and token". A user-less write token, or an
    admin's write token, read that and had its next POST /users refused. A refusal may say
    the credential can still manage users and tokens only when it can, and the API is
    asked rather than the wording: the same credential then tries to add a member. The
    two administrators must be told, so a refusal that never says it cannot pass."""
    r = OWNER_ONLY[action][0](env, env.hdr[who])
    assert r.status_code == 403, f"{who} may {action}: {r.status_code} {r.text[:200]}"
    promised = bool(_PROMISES_MANAGEMENT.search(r.json()["detail"]))
    joiner = env.c.post("/users", headers=env.hdr[who],
                        json={"email": "joiner@acme.test", "role": "member"})
    assert joiner.status_code in (200, 403), joiner.text
    may_manage = joiner.status_code == 200
    assert env.c.get("/me", headers=env.hdr[who]).json()["may_administer"] is may_manage
    assert promised is may_manage, (f"{who} refused '{action}' was told it may manage "
                                    f"users: {promised}; it may: {may_manage}. "
                                    f"{r.json()['detail']}")


# The three tenant-wide owner-only routes, and the stem of the verb each refusal must use.
_TENANT_WIDE = {"delete the tenant": "delet", "rotate the org key": "rotat",
                "revoke the org key": "revok"}


@pytest.mark.parametrize("who", ["admin", "userless_admin", "member", "userless_write"])
def test_each_tenant_wide_refusal_names_its_own_action(env, who):
    """The three shared one refusal, which named all three: a rotation was refused for
    "deleting the organisation, or rotating or revoking its key". Each names its own
    action now, and no other."""
    for action, stem in _TENANT_WIDE.items():
        r = OWNER_ONLY[action][0](env, env.hdr[who])
        assert r.status_code == 403, f"{who} may {action}: {r.status_code} {r.text[:200]}"
        detail = r.json()["detail"].lower()
        assert stem in detail, (action, detail)
        named = [s for s in _TENANT_WIDE.values() if s in detail]
        assert named == [stem], f"refusing '{action}' names {named}: {detail}"


def _suspend_owner2(e):
    assert _set_status(e, e.hdr["org_key"], "owner2", "suspended").status_code == 200


def _revoke_owner2s_token(e):
    r = e.c.post(f"/tokens/{e.token_ids['owner2']}/revoke", headers=e.hdr["org_key"])
    assert r.status_code == 200 and r.json()["already_revoked"] is False, r.text


def _take_an_email(e):
    r = e.c.post("/users", headers=e.hdr["org_key"],
                 json={"email": "taken@acme.test", "role": "member"})
    assert r.status_code == 200, r.text


# A state of an owner that the OWNER is told about, how to put the tenant in it, the act
# that meets it, and the owner's own answer to that act: a 409, or the idempotent 200.
OWNER_STATE = {
    "suspending the last active owner": (
        _suspend_owner2,
        lambda e, h: _set_status(e, h, "owner", "suspended"),
        409),
    "issuing a token to a suspended owner": (
        _suspend_owner2,
        lambda e, h: _mint(e, h, "p", scopes="admin", user_id=e.user_ids["owner2"]),
        409),
    "revoking an owner's token that is already revoked": (
        _revoke_owner2s_token,
        lambda e, h: e.c.post(f"/tokens/{e.token_ids['owner2']}/revoke", headers=h),
        200),
    "creating an owner with an email already taken": (
        _take_an_email,
        lambda e, h: e.c.post("/users", headers=h,
                              json={"email": "taken@acme.test", "role": "owner"}),
        409),
}


@pytest.mark.parametrize("state", list(OWNER_STATE))
@pytest.mark.parametrize("who", ["admin", "userless_admin"])
def test_a_non_owner_is_refused_before_it_learns_an_owners_state(env, who, state):
    """Authority before state. The owner meets each state with an answer of its own: "this
    is the last active owner — promote another owner first" (an act an admin may not do),
    a suspended owner, "already_revoked", an email in use. A credential that may not act
    on an owner gets the SAME 403 whether the state holds or not, so the refusal tells it
    nothing about the owner. Reordering any of those checks above the owner's left this
    file green."""
    put_in_state, act, owners_answer = OWNER_STATE[state]
    before = act(env, env.hdr[who])
    assert before.status_code == 403, f"{who}: {before.status_code} {before.text[:200]}"
    put_in_state(env)
    owner = act(env, env.hdr["owner"])
    assert owner.status_code == owners_answer, f"the state is not real: {owner.text[:200]}"
    after = act(env, env.hdr[who])
    assert (after.status_code, after.json()) == (before.status_code, before.json()), (
        f"{who} learned that {state}: {after.status_code} {after.text[:200]}")


@pytest.mark.parametrize("who", ["admin", "userless_admin", "member"])
def test_a_tenant_wide_refusal_comes_before_the_request_is_validated(env, who):
    """The tenant-wide owner gate is a dependency, not a check in the handler, so it
    answers before the route reads its own parameters: sent without its confirmation,
    the owner's request is a 422, and anyone else's the same 403 as with it."""
    for action, call in (
            ("delete the tenant", lambda h: env.c.delete("/organisations/self", headers=h)),
            ("revoke the org key",
             lambda h: env.c.post("/organisations/revoke_key", headers=h))):
        assert call(env.hdr["owner"]).status_code == 422
        bare = call(env.hdr[who])
        confirmed = OWNER_ONLY[action][0](env, env.hdr[who])
        assert bare.status_code == 403, f"{who} {action}: {bare.status_code} {bare.text[:200]}"
        assert bare.json()["detail"] == confirmed.json()["detail"]

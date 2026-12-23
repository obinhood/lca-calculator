"""GET /me: the principal behind a credential, and what it may do.

Before it, a client could learn whether its credential may write only by WRITING and
reading the refusal: the crosswalk page sent `POST /crosswalks/own` with no parameters on
every visit to decide whether to show its write controls. That logged a refused write per
page view and failed open: had the POST ever succeeded, it would have registered a table.
A read answers the question, built only from the `Principal` the gates themselves read, so
it cannot disagree with what the next request is allowed to do. The last test pins exactly
that, against the real write and admin gates.

Written to FAIL on a tree without the endpoint by assertion, not error: the status is
asserted first and every key is read with `.get()`.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import ApiToken, Organisation, User

H = "X-API-Key"


class Env:
    pass


def _token(e, org, secret, scopes, user=None, revoked=False):
    tok = ApiToken(organisation_id=org.id, user_id=user.id if user else None, label=secret,
                   token_hash=main_mod._hash_key(secret), scopes=scopes,
                   expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
                   revoked_at=(datetime.now(timezone.utc).isoformat() if revoked else None))
    e.db.add(tok); e.db.commit(); e.db.refresh(tok)
    e.token_ids[secret] = tok.id
    return {H: secret}


def _user(e, org, email, role):
    u = User(organisation_id=org.id, email=email, role=role, status="active")
    e.db.add(u); e.db.commit(); e.db.refresh(u)
    return u


@pytest.fixture
def env():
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
    e = Env()
    e.db, e.token_ids = Session(), {}
    e.c = TestClient(main_mod.app, raise_server_exceptions=False)
    for name, key in (("Org A", "key-a"), ("Org B", "key-b")):
        o = Organisation(name=name, api_key_hash=main_mod._hash_key(key))
        e.db.add(o); e.db.commit(); e.db.refresh(o)
        setattr(e, "a" if name == "Org A" else "b", o)
    e.org_key, e.other_org_key = {H: "key-a"}, {H: "key-b"}
    e.member = _user(e, e.a, "member@a.test", "member")
    e.auditor = _user(e, e.a, "auditor@a.test", "auditor")
    e.owner = _user(e, e.a, "owner@a.test", "owner")
    e.read = _token(e, e.a, "read-tok", "read")
    e.member_write = _token(e, e.a, "member-write", "write", e.member)
    e.member_admin = _token(e, e.a, "member-admin", "admin", e.member)
    e.auditor_read = _token(e, e.a, "auditor-read", "read", e.auditor)
    # POST /tokens refuses this, but a member's write token whose user is LATER made an
    # auditor is exactly this row: the role, not the scope, must decide.
    e.auditor_write = _token(e, e.a, "auditor-write", "write", e.auditor)
    e.owner_admin = _token(e, e.a, "owner-admin", "admin", e.owner)
    e.revoked = _token(e, e.a, "revoked-tok", "write", e.member, revoked=True)
    yield e
    e.db.close()
    main_mod.app.dependency_overrides.clear()


def _me(e, hdr, expect=200):
    r = e.c.get("/me", headers=hdr)
    assert r.status_code == expect, (r.status_code, r.text)
    return r.json()


def test_the_organisation_key_is_the_tenant_acting_with_full_scope(env):
    me = _me(env, env.org_key)
    assert me.get("organisation") == {"id": env.a.id, "name": "Org A"}
    assert me.get("credential") == {"kind": "org_key", "token_id": None}
    assert me.get("user") is None
    assert me.get("scopes") == "admin"
    assert me.get("may_write") is True
    assert me.get("may_administer") is True
    assert me.get("actor") == "org_key"


def test_a_read_scoped_token_may_not_write_and_may_still_ask(env):
    me = _me(env, env.read)
    assert me.get("credential") == {"kind": "token", "token_id": env.token_ids["read-tok"]}
    assert me.get("user") is None
    assert me.get("scopes") == "read"
    assert me.get("may_write") is False
    assert me.get("may_administer") is False
    assert me.get("actor") == f"token:{env.token_ids['read-tok']}"


def test_a_members_write_token_may_write_and_names_the_member(env):
    me = _me(env, env.member_write)
    assert me.get("user") == {"id": env.member.id, "email": "member@a.test", "role": "member"}
    assert me.get("scopes") == "write"
    assert me.get("may_write") is True
    assert me.get("may_administer") is False
    assert me.get("actor") == "user:member@a.test"


def test_an_auditor_never_writes_whatever_the_token_scope(env):
    for hdr, scopes in ((env.auditor_read, "read"), (env.auditor_write, "write")):
        me = _me(env, hdr)
        assert (me.get("user") or {}).get("role") == "auditor"
        assert me.get("scopes") == scopes
        assert me.get("may_write") is False, f"an auditor's {scopes} token may write"
        assert me.get("may_administer") is False


def test_an_admin_scope_needs_an_owner_or_admin_role_to_administer(env):
    member = _me(env, env.member_admin)
    assert member.get("scopes") == "admin"
    assert member.get("may_write") is True
    assert member.get("may_administer") is False, "a member's admin-scope token administers"
    owner = _me(env, env.owner_admin)
    assert (owner.get("user") or {}).get("role") == "owner"
    assert owner.get("may_administer") is True


def test_a_revoked_token_and_a_missing_key_are_401(env):
    _me(env, env.revoked, expect=401)
    _me(env, {}, expect=401)
    _me(env, {H: "not-a-key"}, expect=401)


def test_another_tenants_key_sees_only_its_own_organisation(env):
    me = _me(env, env.other_org_key)
    assert me.get("organisation") == {"id": env.b.id, "name": "Org B"}
    assert "Org A" not in str(me)


def test_no_secret_is_returned(env):
    for hdr in (env.org_key, env.member_write, env.owner_admin):
        r = env.c.get("/me", headers=hdr)
        assert r.status_code == 200
        assert hdr[H] not in r.text
        assert "hash" not in r.text and "api_key" not in r.text


def test_what_me_says_is_what_the_gates_do(env):
    """`may_write` and `may_administer` agree with the real gates for every credential.

    The write probe is the request this endpoint replaces: a writable credential reaches
    the handler, which refuses the empty from_scheme (400) before storing anything; a
    read-only one is refused by the write gate (403). The probe sends an empty JSON body,
    which the handler requires, so it reaches the scheme check. GET /tokens is
    admin-gated."""
    creds = (env.org_key, env.read, env.member_write, env.member_admin, env.auditor_read,
             env.auditor_write, env.owner_admin, env.other_org_key)
    for hdr in creds:
        me = _me(env, hdr)
        wrote = env.c.post("/crosswalks/own", headers=hdr, json={}).status_code
        assert wrote in (400, 403), (hdr, wrote)
        assert me.get("may_write") is (wrote == 400), (hdr, me, wrote)
        listed = env.c.get("/tokens", headers=hdr).status_code
        assert listed in (200, 403), (hdr, listed)
        assert me.get("may_administer") is (listed == 200), (hdr, me, listed)

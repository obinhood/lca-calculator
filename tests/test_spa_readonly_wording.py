"""What the SPA SAYS a credential can do must be what GET /me says it can do.

Settings described every credential as the most powerful one. It told any credential
that was not known to be read-only that it "grants full access to your organisation's
data", though a member's write token cannot list users, tokens or PACT partners. With no
answer from /me at all (before it answers, when it fails, and on every keystroke in the
base-URL field) a read-only token was told the same, beside a hard-coded 'Connected', and
Get started said "your API key is active".

A sentence has no write gate behind it to catch a wrong claim, so these pins hold each
one to the branch of /me's answer it belongs to, and one test asks the real API that the
credentials each branch describes can and cannot do what it says.
"""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from tests.spa_source_util import definition, flat, source


def _joined(text: str) -> str:
    """Flattened, with string concatenations ("a " + "b") joined back into one string."""
    return re.sub(r"\"\s*\+\s*\"", "", flat(text))


# --- Settings: what this credential is --------------------------------------------------

def _powers():
    d = _joined(definition(source("components/SettingsPage.tsx"), "credentialPowers"))
    m = re.search(r"a === null \? (\".*?\") : a\.mayAdminister \? (\".*?\") : "
                  r"a\.mayWrite \? (\".*?\") : (\".*?\");", d)
    assert m, d
    return m.groups()


def test_settings_says_nothing_about_capability_without_an_answer_from_me():
    unknown, *_ = _powers()
    for claim in ("full access", "can ", "read", "change", "administer", "inventory"):
        assert claim not in unknown, (claim, unknown)


def test_settings_words_each_credential_by_what_me_says_it_may_do():
    _, admin, write, read = _powers()
    assert "full access to your organisation's data, users, tokens and keys" in admin
    assert "read and change your organisation's inventory data and reports" in write
    assert "but not manage users, tokens, keys or partners" in write
    assert "full access" not in write
    assert "read your organisation's inventory and every report, but not change them" in read
    page = source("components/SettingsPage.tsx")
    assert "grants full access" not in page
    assert "{credentialPowers(access)}" in flat(page)
    api = flat(source("api.ts"))
    # Access carries what Settings needs to say this, straight from /me.
    assert "mayWrite: me.may_write, mayAdminister: me.may_administer," in api, api


def test_settings_says_connected_only_once_me_has_answered():
    page = flat(source("components/SettingsPage.tsx"))
    assert page.count("Connected") == 1
    assert "{access ? <span className=\"badge ok\">Connected</span> : meError ?" in page, page
    assert "Could not confirm this credential with the server: {meError}" in page
    kind = flat(definition(source("components/SettingsPage.tsx"), "credentialKind"))
    for field in ("a.kind", "a.tokenId", "a.actor", "a.role", "a.scopes"):
        assert field in kind, (field, kind)
    assert "{access && ( <tr> <td><b>Credential</b></td> <td>{credentialKind(access)}</td>" in page


def test_home_says_the_credential_is_active_only_once_me_has_answered():
    home = _joined(source("components/Home.tsx"))
    assert "your API key is active" not in home
    assert re.search(r"\{ done: access !== null, title: \"Create your workspace\", body: access \? "
                     r"\"Your organisation is set up and this credential is active.\" : meError \? ",
                     home), home


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)

    def override():
        s = session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    yield TestClient(main_mod.app, raise_server_exceptions=False)
    main_mod.app.dependency_overrides.clear()


def test_each_branch_describes_credentials_that_do_what_it_says(client):
    """Which credentials get which sentence, and that the sentence is true of them."""
    key = client.post("/organisations", params={"name": "Words"}).json()["api_key"]
    org = {"X-API-Key": key}

    def token(scopes, role=None):
        uid = None
        if role:
            u = client.post("/users", json={"email": f"{role}-{scopes}@w.test", "role": role},
                            headers=org)
            assert u.status_code == 200, u.text
            uid = u.json()["id"]
        params = {"label": f"{role}-{scopes}", "scopes": scopes}
        if uid:
            params["user_id"] = uid
        t = client.post("/tokens", params=params, headers=org)
        assert t.status_code == 200, t.text
        return {"X-API-Key": t.json()["api_key"]}

    def me(h):
        r = client.get("/me", headers=h)
        assert r.status_code == 200, r.text
        return r.json()["may_write"], r.json()["may_administer"]

    member_write, auditor = token("write", "member"), token("read", "auditor")
    # "full access to ... users, tokens and keys": the org key may administer, and does.
    assert me(org) == (True, True)
    assert client.get("/users", headers=org).status_code == 200
    # "read and change ... but not manage users, tokens, keys or partners".
    assert me(member_write) == (True, False)
    for path in ("/users", "/tokens", "/pact/clients"):
        assert client.get(path, headers=member_write).status_code == 403, path
    assert client.post("/organisations/rotate_key", headers=member_write).status_code == 403
    # "can read ... but not change them".
    assert me(auditor) == (False, False)
    assert client.get("/runs", headers=auditor).status_code == 200
    refused = client.post("/organisations/profile", params={"employees": 5}, headers=auditor)
    assert refused.status_code == 403, refused.text

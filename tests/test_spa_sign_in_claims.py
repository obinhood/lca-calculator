"""What the sign-in screen says, and what it does while it checks.

1. Its left column said of the key: "Revocable. Rotate or revoke it from Settings at any
   time." Settings has no rotate or revoke control (nothing in the SPA calls the API's),
   and since #163 rotating and revoking the organisation key belong to the OWNER alone,
   not to whoever signs in. The sentence now says who may do what, that it is done
   through the API, and that this app has no control for it; the API is asked here
   whether it agrees, credential by credential.
2. The base URL under Advanced stayed editable while a key was being checked, or a
   workspace created. Reproduced: edited during the check, the URL reverted when the
   check answered (the key was admitted with the URL of the render that started it);
   edited during a create, the new key was admitted with a URL where it does not work.
   The field is now disabled while either is out.
"""
import pathlib
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import ApiToken, Organisation, User
from tests.spa_source_util import flat, joined, source

SRC = pathlib.Path(__file__).resolve().parent.parent / "frontend" / "src"
SAID = ("<li><b>Revocable, through the API.</b> Your organisation's owner can rotate or "
        "revoke the organisation key, and an administrator can revoke a token (an owner's "
        "token, only an owner). This app has no control for either.</li>")


def test_the_sign_in_screen_says_who_may_revoke_and_that_it_is_not_here():
    sign_in = joined(source("components/SignIn.tsx"))
    assert SAID in sign_in, sign_in[sign_in.find("auth-points"):][:600]
    for rel in SRC.rglob("*.ts*"):
        text = rel.read_text()
        assert "from Settings at any time" not in text, rel
        # "This app has no control for either": nothing in it asks the API to.
        assert not re.search(r"rotate_key|revoke_key|/revoke\b", text), rel
    # Its comments said rotating needed "a live admin credential"; it needs the owner.
    for rel in ("components/SignIn.tsx", "api.ts"):
        assert "admin credential" not in (SRC / rel).read_text(), rel


def test_the_base_url_cannot_change_while_a_key_is_checked_or_a_workspace_created():
    sign_in = flat(source("components/SignIn.tsx"))
    assert ("<input value={settings.baseUrl} disabled={busy} onChange={(e) => "
            "onChange({ ...settings, baseUrl: e.target.value })} />") in sign_in
    assert sign_in.count("baseUrl: e.target.value") == 1
    # busy covers the whole of each: set before the request, cleared after the answer
    # was acted on (for sign-in, after the key was admitted).
    for handler, request, after in (("signIn", "await api.verifyKey(", "admit(k);"),
                                    ("create", "await api.register(", "setIssued(")):
        body = sign_in[sign_in.index(f"const {handler} = async () => {{"):]
        body = body[:body.index("};") + 2]
        assert -1 < body.find("setBusy(true);") < body.find(request) < body.find(after) \
            < body.rfind("setBusy(false);"), (handler, body)


# --- the API agrees with the sentence ----------------------------------------------------

H = "X-API-Key"


@pytest.fixture
def env():
    """One organisation: its key, two owners, an admin, a member, a user-less admin-scope
    token, each user with a token. Seeded as rows, so no fixture depends on a gate."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)

    def override():
        s = session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    db = session()
    org = Organisation(name="Acme", api_key_hash=main_mod._hash_key("orgkey"))
    db.add(org); db.commit(); db.refresh(org)
    hdr, tokens = {"org_key": {H: "orgkey"}}, {}
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    for who, role, scopes in (("owner", "owner", "admin"), ("owner2", "owner", "admin"),
                              ("admin", "admin", "admin"), ("member", "member", "write"),
                              ("userless", None, "admin")):
        user_id = None
        if role:
            u = User(organisation_id=org.id, email=f"{who}@acme.test", role=role,
                     status="active")
            db.add(u); db.commit(); db.refresh(u)
            user_id = u.id
        t = ApiToken(organisation_id=org.id, user_id=user_id, label=who, scopes=scopes,
                     token_hash=main_mod._hash_key(f"secret-{who}"), expires_at=expires)
        db.add(t); db.commit(); db.refresh(t)
        hdr[who], tokens[who] = {H: f"secret-{who}"}, t.id
    try:
        yield TestClient(main_mod.app), hdr, tokens
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def test_an_administrator_revokes_a_token_and_an_owners_only_an_owner(env):
    c, hdr, tokens = env
    revoke = lambda token, who: c.post(f"/tokens/{tokens[token]}/revoke", headers=hdr[who])
    assert revoke("member", "admin").status_code == 200
    assert c.get("/runs", headers=hdr["member"]).status_code == 401      # it took
    assert revoke("owner2", "admin").status_code == 403
    assert c.get("/runs", headers=hdr["owner2"]).status_code == 200      # it did not
    assert revoke("owner2", "owner").status_code == 200
    assert c.get("/runs", headers=hdr["owner2"]).status_code == 401


def test_only_the_owner_rotates_or_revokes_the_organisation_key(env):
    c, hdr, _ = env
    for who in ("admin", "member", "userless"):
        assert c.post("/organisations/rotate_key", headers=hdr[who]).status_code == 403, who
        assert c.post("/organisations/revoke_key", params={"confirm_org_name": "Acme"},
                      headers=hdr[who]).status_code == 403, who
    assert c.get("/runs", headers=hdr["org_key"]).status_code == 200     # still the key
    # The owner rotates it (the old key stops), and so does the organisation key itself.
    rotated = c.post("/organisations/rotate_key", headers=hdr["owner"])
    assert rotated.status_code == 200
    assert c.get("/runs", headers=hdr["org_key"]).status_code == 401
    new_key = {H: rotated.json()["api_key"]}
    assert c.post("/organisations/rotate_key", headers=new_key).status_code == 200
    # And the owner revokes it: every credential of the organisation stops.
    assert c.post("/organisations/revoke_key", params={"confirm_org_name": "Acme"},
                  headers=hdr["owner"]).status_code == 200
    for who in ("owner", "admin"):
        assert c.get("/runs", headers=hdr[who]).status_code == 401, who

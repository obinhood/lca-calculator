"""How the SPA treats a credential that stops working.

A 401 was interpreted by whichever page happened to catch it, and applied to whatever
session was live when it ARRIVED, not the one it was sent for.

* A 401 said "the workspace no longer exists, create a new one" whatever the server said:
  a revoked, expired or suspended token was sent to make an empty tenant, cut off from
  its real inventory, while every response carried the true reason. Signing in again
  with the same key then said the key "was not recognised".
* Only some pages signed out on a 401. Reads and three writes left the user signed in on
  a session the server had ended, so the review queue, the summary and Settings went on
  as if nothing had happened.
* A late 401 for a credential the user had already left (a slow upload, say) signed out
  the new one and erased its key, which is shown only once.

The fix is one 401 handler in api.ts, registered by App, which acts only for the
credential the request was SENT with and shows the server's own reason. These pins read
the sources (the backend job has no node), and one test asks the real API what it says
for an unknown key.
"""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from tests.spa_source_util import SRC, balanced, calls, definition, flat, source

COMPONENTS = sorted(p.relative_to(SRC).as_posix() for p in (SRC / "components").glob("*.tsx"))


# --- one place handles a 401 ------------------------------------------------------------

def test_every_failed_request_goes_through_the_401_handler():
    api = source("api.ts")
    failed = flat(definition(api, "failed"))
    # A 401 for a request that carried a key, unless its caller judges the key itself.
    assert re.search(r"if \(e\.status === 401 && s\.apiKey && !ownAuth\) sessionGone\?\.\(e, s\);",
                     failed), failed
    # Both ways a response can fail, the JSON requests and the binary export, throw
    # through it: an export answered 401 is a dead session too.
    assert flat(definition(api, "request")).count("throw failed(s, new ApiError(") == 1
    start = api.index("exportReport:")
    export = flat(balanced(api, api.index("{", api.index("=>", start))))
    assert "throw failed(s, new ApiError(" in export, export
    # ...and no other code path makes an ApiError from a response without it.
    assert len(re.findall(r"new ApiError\(", api)) == 2
    # Every fetch the SPA makes is one of those two, and no page fetches by itself.
    assert len(re.findall(r"\bfetch\(", api)) == 2
    assert [rel for rel in COMPONENTS + ["App.tsx"] if re.search(r"\bfetch\(", source(rel))] == []


def test_no_page_handles_a_401_itself():
    """A per-page 401 branch is how the wording and the sign-out drifted apart: six of
    them carried one fixed sentence, and the pages without one never signed out at all."""
    offenders = {}
    for rel in COMPONENTS + ["App.tsx"]:
        if rel == "components/SignIn.tsx":
            continue      # judges a key BEFORE admitting it; see the test below
        text = source(rel)
        hits = re.findall(r"status === 401|isSessionGone|SESSION_GONE|onAuthError|isAuthError",
                          text)
        if hits:
            offenders[rel] = sorted(set(hits))
    assert offenders == {}


def test_app_registers_the_handler_and_it_signs_out_with_the_servers_reason():
    app = source("App.tsx")
    effects = [e for e in calls(app, "useEffect") if "onSessionGone(" in e]
    assert len(effects) == 1, effects
    handler = flat(effects[0])
    # The server's own reason, in the notice: 'this API token was revoked', '... expired
    # at ... — request a new one', 'the user this token belongs to is suspended'.
    assert "signOut(signedOutNotice(e.message));" in handler, handler
    assert "return () => onSessionGone(null);" in handler


def test_a_401_for_a_credential_already_left_does_not_sign_out_the_live_one():
    app = source("App.tsx")
    handlers = [e for e in calls(app, "useEffect") if "onSessionGone(" in e]
    assert len(handlers) == 1, "App registers no 401 handler"
    handler = flat(handlers[0])
    assert "if (credKey(sentWith) !== credKey(liveCred.current)) return;" in handler, handler
    # Signing out clears the LIVE key. Built from a render's copy of the settings, a late
    # caller would write that render's server and an empty key over the live session.
    sign_out = flat(definition(app, "signOut"))
    assert "adopt({ ...liveCred.current, apiKey: \"\" });" in sign_out, sign_out
    assert "...settings" not in sign_out
    # The ref moves in the same call as the state, so an answer landing before the next
    # render already counts as "previous".
    adopt = flat(definition(app, "adopt"))
    assert re.search(r"liveCred\.current = s; saveSettings\(s\); setSettings\(s\);", adopt), adopt


def test_signin_judges_a_key_itself_and_shows_the_servers_reason():
    api = source("api.ts")
    assert re.search(r"verifyKey: \(s: Settings\) => request\(s, \"GET\", \"/runs\", "
                     r"\{ params: \{ limit: 1 \}, ownAuth: true \}\)", flat(api))
    sign_in = flat(source("components/SignIn.tsx"))
    # 'Not recognised, create a new workspace' only for the server's unknown-key answer;
    # any other 401 is shown as the server worded it, with the remedy that fits it.
    assert ("e?.status === 401 ? (e.message === KEY_NOT_ACCEPTED ? NOT_RECOGNISED : "
            "`That key cannot sign in: ${e.message}.") in sign_in, sign_in
    assert "isAuthError(e) ? \"That key was not recognised" not in sign_in


def _notice_branches():
    notice = flat(definition(source("components/SignIn.tsx"), "signedOutNotice"))
    m = re.search(r"reason === KEY_NOT_ACCEPTED \? (.*?) : (`You were signed out.*)", notice)
    assert m, notice
    return m.group(1), m.group(2)


def test_the_signed_out_notice_never_says_the_workspace_is_gone():
    unknown, other = _notice_branches()
    # The unknown-key answer is the same for a rotated, a revoked and an unknown key, so
    # it is worded as the key being refused, with both ways forward.
    for words in ("no longer accepts this key", "rotated or revoked",
                  "database may have been reset", "Sign in with another key",
                  "create a new workspace"):
        assert words in unknown, (words, unknown)
    # Any other 401 is a credential the workspace's own administrator can replace.
    assert "${reason}" in other and "administrator for a new credential" in other, other
    assert "workspace" not in other, other
    every = " ".join(source(rel) for rel in COMPONENTS + ["App.tsx", "api.ts"])
    assert "no longer exists" not in every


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


def test_the_unknown_key_wording_matches_what_the_api_answers(client):
    """The SPA singles out one 401 detail. If the API ever words it differently, every
    unknown key would get the 'ask your administrator' notice, so ask the real API."""
    m = re.search(r'export const KEY_NOT_ACCEPTED = "([^"]+)";', source("api.ts"))
    assert m, "api.ts names no unknown-key detail"
    org = client.post("/organisations", params={"name": "Spa"})
    assert org.status_code == 200, org.text
    key = org.json()["api_key"]
    unknown = client.get("/me", headers={"X-API-Key": "not-a-key"})
    assert (unknown.status_code, unknown.json().get("detail")) == (401, m.group(1))
    # A rotated key gets the same answer, which is why the notice says "rotated".
    rotated = client.post("/organisations/rotate_key", headers={"X-API-Key": key})
    assert rotated.status_code == 200, rotated.text
    old = client.get("/me", headers={"X-API-Key": key})
    assert (old.status_code, old.json().get("detail")) == (401, m.group(1))
    # A revoked TOKEN is told apart, so it is shown as the server words it.
    new_key = rotated.json()["api_key"]
    tok = client.post("/tokens", params={"label": "t", "scopes": "read"},
                      headers={"X-API-Key": new_key})
    assert tok.status_code == 200, tok.text
    client.post(f"/tokens/{tok.json()['id']}/revoke", headers={"X-API-Key": new_key})
    dead = client.get("/me", headers={"X-API-Key": tok.json()["api_key"]})
    assert dead.status_code == 401
    assert dead.json().get("detail") != m.group(1)

"""How the SPA treats a credential that stops working, and answers that arrive late.

Four defects shared one shape: a request's answer was applied to whatever session was
live when it ARRIVED, not the one it was sent for, and a 401 was interpreted by whichever
page happened to catch it.

* A 401 said "the workspace no longer exists, create a new one" whatever the server said:
  a revoked, expired or suspended token was sent to make an empty tenant, cut off from
  its real inventory, while every response carried the true reason. Signing in again
  with the same key then said the key "was not recognised".
* Only some pages signed out on a 401. Reads and three writes left the user signed in on
  a session the server had ended, so the review queue, the summary and Settings went on
  as if nothing had happened.
* A write started under one credential set the NEXT credential's run, checklist and page
  when it answered after a sign-out and sign-in, and a late 401 for the old credential
  signed out the new one and erased its key, which is shown only once.
* An answer for a superseded run, refetch or search replaced the current one's, so
  Footprint showed run #4's figures under run #5's selector.

The fix is one 401 handler in api.ts, registered by App, which acts only for the
credential the request was SENT with; every callback App hands a page is bound to the
credential of the render that made it; and each page effect whose inputs can change while
it is mounted drops answers it has superseded. These pins read the sources (the backend
job has no node), and one test asks the real API what it says for an unknown key.
"""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from tests.spa_source_util import SRC, balanced, calls, definition, flat, joined, source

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
    # Any other 401 quotes the server, with the remedy that fits its reason.
    assert "${reason}" in other and other.rstrip(";").endswith("+ remedy(reason)"), other
    assert "workspace" not in other + definition(source("components/SignIn.tsx"), "remedy")
    every = " ".join(source(rel) for rel in COMPONENTS + ["App.tsx", "api.ts"])
    assert "no longer exists" not in every


def _remedies():
    remedy = joined(definition(source("components/SignIn.tsx"), "remedy"))
    m = re.search(r"reason === ORG_REVOKED \? (\"[^\"]*\") : (\"[^\"]*\");", remedy)
    assert m, remedy
    return m.groups()


def test_a_revoked_organisation_is_not_sent_to_its_own_administrator():
    """Revoking an ORGANISATION stops every credential it issued, its administrators'
    included, and it cannot lift that itself: rotating its key needs a live admin
    credential. Its token's holder was told to ask that administrator for a new
    credential, which nobody there can issue."""
    revoked, other = _remedies()
    assert "administrators' included" in revoked and "whoever runs this deployment" in revoked
    assert "Ask your organisation's administrator" not in revoked, revoked
    # A revoked, expired or suspended token of a live organisation: its administrator can.
    assert "Ask your organisation's administrator for a new credential" in other, other
    # Both places that word a 401 give the same remedy: the notice after a sign-out, and
    # the sign-in screen's own check of a pasted key.
    sign_in = flat(source("components/SignIn.tsx"))
    assert "`That key cannot sign in: ${e.message}. ${remedy(e.message)}`" in sign_in, sign_in
    assert sign_in.count("remedy(") == 2      # the notice and the check
    assert "import { api, isAuthError, KEY_NOT_ACCEPTED, ORG_REVOKED, Settings } from" in sign_in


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
    tok = client.post("/tokens", params={"scopes": "read"}, json={"label": "t"},
                      headers={"X-API-Key": new_key})
    assert tok.status_code == 200, tok.text
    client.post(f"/tokens/{tok.json()['id']}/revoke", headers={"X-API-Key": new_key})
    dead = client.get("/me", headers={"X-API-Key": tok.json()["api_key"]})
    assert dead.status_code == 401
    assert dead.json().get("detail") != m.group(1)


def test_the_revoked_organisation_wording_matches_what_the_api_answers(client):
    """The SPA singles out the revoked-organisation detail, and tells its holder that no
    administrator of theirs can help. Ask the real API both: that it words a revoked
    organisation's token exactly so, and that its administrators are locked out too."""
    m = re.search(r'export const ORG_REVOKED = "([^"]+)";', source("api.ts"))
    assert m, "api.ts names no revoked-organisation detail"
    unknown = re.search(r'export const KEY_NOT_ACCEPTED = "([^"]+)";', source("api.ts")).group(1)
    key = client.post("/organisations", params={"name": "Halted"}).json()["api_key"]
    org = {"X-API-Key": key}

    def token(scopes):
        t = client.post("/tokens", params={"scopes": scopes}, json={"label": scopes},
                        headers=org)
        assert t.status_code == 200, t.text
        return {"X-API-Key": t.json()["api_key"]}

    admin, reader = token("admin"), token("read")
    revoked = client.post("/organisations/revoke_key", params={"confirm_org_name": "Halted"},
                          headers=org)
    assert revoked.status_code == 200, revoked.text
    for holder in (admin, reader):
        r = client.get("/me", headers=holder)
        assert (r.status_code, r.json().get("detail")) == (401, m.group(1))
    # Its administrator can neither issue a credential that works nor lift the revocation:
    # the admin token cannot mint one, and the organisation key, refused like an unknown
    # one, cannot rotate itself back.
    minted = client.post("/tokens", params={"scopes": "read"}, json={"label": "again"},
                         headers=admin)
    assert (minted.status_code, minted.json().get("detail")) == (401, m.group(1))
    for path in ("/organisations/rotate_key", "/tokens"):
        r = client.post(path, params={"scopes": "read"}, json={"label": "x"}, headers=org)
        assert (r.status_code, r.json().get("detail")) == (401, unknown), path


# --- what App hands a page belongs to one credential ------------------------------------

def test_every_callback_app_hands_a_page_is_bound_to_its_credential():
    app = source("App.tsx")
    scoped = flat(definition(app, "scoped"))
    assert "if (credKey(liveCred.current) === mine) f(...a);" in scoped, scoped
    assert "const mine = credKey(settings);" in app
    bound = set(re.findall(r"const (\w+) = scoped\(", app))
    content = app[app.index('<div className="content">'):]
    props = re.findall(r"\b(go|on[A-Z]\w*)=\{", content)
    assert props, "no page callbacks found"
    for prop in sorted(set(props)):
        for m in re.finditer(r"\b" + prop + r"=\{", content):
            value = content[m.end():m.end() + 80]
            assert value.startswith("scoped(") or re.match(r"(\w+)\}", value) and \
                re.match(r"(\w+)\}", value).group(1) in bound, (prop, value)


def test_a_new_key_is_a_new_session():
    """The previous session's sign-out notice and page are not the next one's: a key
    saved over another (or over none) clears the notice and opens Get started."""
    update = flat(definition(source("App.tsx"), "update"))
    assert re.search(r"if \(s\.apiKey && s\.apiKey !== liveCred\.current\.apiKey\) "
                     r"\{ setNotice\(null\); setPage\(\"home\"\); \}", update), update


def test_crosswalks_uses_apps_access_and_unknown_is_not_a_yes():
    xw = source("components/Crosswalks.tsx")
    assert "api.me(" not in xw and "mayWrite: true" not in xw
    assert re.search(r"const canWrite = shown\?\.mayWrite === true;", xw), xw
    assert ("<Crosswalks settings={settings} version={version} access={access} "
            "meError={meError} onRecheck={checkAgain} />") in flat(source("App.tsx"))


def test_a_failed_me_is_asked_again_and_asking_again_forgets_nothing_else():
    """App asked GET /me once per credential. One transient failure (a 503, a dropped
    connection) then withheld a writer's crosswalk controls and kept Settings at 'Not
    confirmed' until the next sign-in, while Crosswalks promised a check nothing would
    make. Opening a page now asks again after a failure, as does 'Check again'."""
    app = source("App.tsx")
    effects = [flat(e) for e in calls(app, "useEffect")]
    me = [e for e in effects if "api.me(" in e]
    assert len(me) == 1 and me[0].endswith(", [settings.apiKey, settings.baseUrl, meAsk])"), me
    # Asking again is not a new credential: what the workspace had (its selected run, the
    # checklist, the review count) is reset by an effect of its own, on a credential change
    # only, so a re-ask does not drop the run the user picked.
    reset = [e for e in effects if "setRunId(undefined);" in e]
    assert len(reset) == 1 and "api." not in reset[0], reset
    assert reset[0].endswith("}, [settings.apiKey, settings.baseUrl])"), reset[0]
    assert "setAccess(null); setMeError(null);" in reset[0], reset[0]
    recheck = flat(definition(app, "recheck"))
    assert "() => { setMeError(null); setMeAsk((n) => n + 1); };" in recheck, recheck
    # Opening a page asks again if the last ask failed, from the sidebar or a page's link
    # (and asks App's workspace reads again too: tests/test_spa_unknown_is_not_no.py).
    open_page = flat(definition(app, "openPage"))
    assert "(p: Page) => { setPage(p); if (meError) recheck(); if (" in open_page, open_page
    assert "const go = scoped(openPage);" in app and "const checkAgain = scoped(recheck);" in app
    sidebar = flat(app[app.index('<aside className="sidebar">'):app.index('<div className="main">')])
    assert "setPage(" not in sidebar and sidebar.count("onClick={() => openPage(") == 2, sidebar
    page = flat(app)[flat(app).index("<SettingsPage "):]
    assert "meError={meError} onRecheck={checkAgain} />" in page[:page.index("/>") + 2], page[:300]


def test_where_me_is_unknown_the_page_says_why_and_offers_to_ask_again():
    xw = flat(source("components/Crosswalks.tsx"))
    m = re.search(r"\) : shown === null && \( <p className=\"muted\">(.*?)</p> \);", xw)
    assert m, "Crosswalks says nothing while /me is unknown"
    assert m.group(1) == ("Registering, adding rows and retiring are offered once the server "
                          "has said this credential may write.{meError && <> Asking it failed: "
                          "{meError}.{\" \"} <button className=\"link\" onClick={onRecheck}>Check "
                          "again</button></>}"), m.group(1)
    page = flat(source("components/SettingsPage.tsx"))
    assert re.search(r": meError \? <><span className=\"badge warn\">Not confirmed</span>\{\" \"\} "
                     r"<span className=\"muted\">Could not confirm this credential with the server: "
                     r"\{meError\}</span>\{\" \"\} <button className=\"link\" onClick=\{onRecheck\}>"
                     r"Check again</button></>", page), page


# --- an answer a page has superseded is dropped -----------------------------------------

# Every page effect that asks the API, by file and dependency list. Each can see an input
# change while its component stays mounted (a run picked, a refetch after a write, a page
# of rows, the base URL edited on Settings or the sign-in screen), so each checks that its
# answer is still the newest before it sets anything.
GUARDED = {
    ("App.tsx", "[settings.apiKey, settings.baseUrl, meAsk]"),                   # /me
    ("App.tsx", "[settings.apiKey, settings.baseUrl, version, readAsk]"),        # /runs, ...
    ("components/Home.tsx", "[settings.apiKey, settings.baseUrl, version, hasRun]"),
    ("components/Dashboard.tsx", "[settings.apiKey, settings.baseUrl, runId, version]"),
    ("components/Lineage.tsx", "[settings.apiKey, settings.baseUrl, version]"),
    ("components/Lineage.tsx", "[selected, settings.apiKey, settings.baseUrl, version]"),
    ("components/Obligations.tsx", "[settings.apiKey, settings.baseUrl, version]"),
    ("components/SectorCard.tsx", "[settings.baseUrl, settings.apiKey, profileAsk]"),
    ("components/Crosswalks.tsx", "[settings.apiKey, settings.baseUrl, version, reload]"),
    ("components/CrosswalkTable.tsx",
     "[settings.apiKey, settings.baseUrl, id, offset, reload]"),
    ("components/SignIn.tsx", "[settings.baseUrl]"),
    ("components/Activities.tsx",
     "[settings.apiKey, settings.baseUrl, version, offset, filter, reload]"),
    ("components/Entities.tsx",
     "[settings.apiKey, settings.baseUrl, version, offset, reload]"),
    ("components/EntityView.tsx", "[settings.apiKey, settings.baseUrl, id, reload]"),
    ("components/EntityInTheWay.tsx",
     "[settings.apiKey, settings.baseUrl, entity.id, refusals, reload]"),
    ("components/TargetSelect.tsx", "[settings.apiKey, settings.baseUrl]"),
}
# Effects whose inputs cannot change while the component is mounted, and why.
UNGUARDED = {
    # The runner is mounted for ONE framework (back to the catalogue unmounts it), and the
    # credential changes only on Settings or the sign-in screen, where Reports is not.
    ("components/Reports.tsx", "[needsRuns, settings.apiKey, settings.baseUrl]"),
}


def _guarded(callback: str) -> bool:
    return bool(re.search(r"\bif \(!?live\)|!== \w+\.current|=== \w+\.current", callback))


def test_page_effects_drop_answers_they_have_superseded():
    """Home's summary, Footprint's runs, summary and periods, Audit trail's runs and
    lineage, What applies to you, the sector card, the crosswalk list and table, the
    sign-in sectors and App's own /me and /runs: every answer is checked first. (Review's
    queue and factor search are the next test: its effect calls `refresh`.)"""
    found, unguarded = set(), []
    for rel in COMPONENTS + ["App.tsx"]:
        text = source(rel)
        for effect in calls(text, "useEffect"):
            if "api." not in effect:
                continue
            deps = flat(effect[effect.rindex("["):])[:-1].strip()
            found.add((rel, deps))
            if (rel, deps) in UNGUARDED:
                continue
            for cb in calls(effect, ".then") + [c for c in calls(effect, ".catch")
                                                 if re.search(r"\bset[A-Z]|\bon[A-Z]", c)]:
                if not _guarded(cb):
                    unguarded.append((rel, flat(cb)[:90]))
            if "let live = true;" in effect:
                assert "return () => { live = false; };" in flat(effect), (rel, deps)
    # A new effect that asks the API has to be classified here, guarded or not.
    assert found == GUARDED | UNGUARDED
    assert unguarded == []


def test_review_drops_superseded_queue_and_factor_answers():
    review = source("components/Review.tsx")
    refresh = flat(definition(review, "refresh"))
    queue_then, factor_then = calls(refresh, ".then")
    assert "if (q !== queueAsk.current) return;" in queue_then, queue_then
    assert "if (f === factorAsk.current) setFactors(d.factors);" in factor_then, factor_then
    assert "if (q !== queueAsk.current) return;" in calls(refresh, ".catch")[0]
    effect = [e for e in calls(review, "useEffect") if "refresh()" in e]
    assert effect and "return () => { queueAsk.current++; factorAsk.current++; };" in \
        flat(effect[0]), effect


# --- unknown is never a verdict -----------------------------------------------------------

def test_the_review_queue_is_called_empty_only_after_a_read_said_so():
    review = flat(source("components/Review.tsx"))
    chain = re.search(r"\{loadError \? \( <p className=\"bad\">Could not load the review queue: "
                      r"\{loadError\}</p> \) : !loaded \? \( <p className=\"muted\">Loading…</p> "
                      r"\) : page\?\.total_matched === 0 \? \( <p className=\"ok\">Queue is empty",
                      review)
    assert chain, "the empty-queue verdict is not behind loadError, loaded and total_matched"
    assert "queue.length === 0 ?" not in review
    failed = calls(flat(definition(source("components/Review.tsx"), "refresh")), ".catch")[0]
    assert "setQueue([]); setPage(null); setLoaded(false); setLoadError(e.message);" in failed

"""What the SPA SAYS a credential can do must be what GET /me says it can do.

The read-only pass (#153) removed write controls from a read-only credential's pages, but
the words around them kept describing a writer, and some described every credential as
the most powerful one:

* Settings told any credential that was not known to be read-only that it "grants full
  access to your organisation's data". A member's write token cannot list users, tokens
  or PACT partners. With no answer from /me at all (before it answers, when it fails, and
  on every keystroke in the base-URL field) a read-only token was told the same, beside a
  hard-coded 'Connected'.
* Home told a reader that queued items stay out "until you approve a factor match"; the
  sector card left a reader a live form, its save instructions, and the read-only note
  last; Footprint hid the reporting periods from a reader altogether and promised "every
  run" from a picker that lists 100.
* Reports, What applies to you, two page subtitles and the review queue's paging line
  still told a reader to add data, complete the profile, upload, approve and clear.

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


# --- Home, the sector card and Footprint, for a reader ----------------------------------

def test_home_tells_a_reader_who_can_approve():
    home = _joined(source("components/Home.tsx"))
    assert ("{ro ? \"They are excluded from your totals until someone with write access "
            "approves a factor match.\" : \"They are excluded from your totals until you "
            "approve a factor match.\"}") in home, home


def test_the_sector_card_is_disabled_for_a_reader_and_says_so_first():
    card = flat(source("components/SectorCard.tsx"))
    opened, closed = card.find("<fieldset disabled={!!ro}"), card.find("</fieldset>")
    assert -1 < opened < closed, "the profile form is not disabled for a reader"
    note = card.find("<ReadOnlyNote")
    assert -1 < note < opened, "the read-only note comes after the form"
    # Every control that edits the profile is inside the disabled fieldset...
    for control in re.finditer(r"<input|<select|<button key=", card):
        assert opened < control.start() < closed, card[control.start():control.start() + 60]
    # ...and the one that saves it is not offered at all.
    save = card.find("Save profile")
    assert closed < save and "{!ro && ( <div className=\"row\" style={{ marginTop: 16 }}> " \
        "<button className=\"primary\" onClick={save}" in card
    joined = _joined(source("components/SectorCard.tsx"))
    assert re.search(r"\{ro \? \"These decide[^{}]*?A blank field is[^{}]*?\" : "
                     r"\"These decide[^{}]*?Leave a field blank", joined), joined
    assert joined.count("Leave a field blank") == 1
    assert "{!ro && \" If you are unlisted, click one then click it again" in joined


def test_footprint_lists_the_reporting_periods_to_a_reader():
    dash = flat(source("components/Dashboard.tsx"))
    line = _joined(definition(source("components/Dashboard.tsx"), "periodLine"))
    for part in ("p.label", "p.start_date", "p.end_date", "(p.frozen ? \"frozen\" : \"open\")"):
        assert part in line, (part, line)
    m = re.search(r"\{ro && periodsRead && \( <div className=\"muted\" style=\{\{ marginTop: 10 \}\}> "
                  r"\{periods\.length === 0 \? \"No reporting periods have been recorded\.\" : "
                  r"\(<> Reporting periods: <ul[^>]*> "
                  r"\{periods\.map\(\(p\) => <li key=\{p\.id\}>\{periodLine\(p\)\}</li>\)\}", dash)
    assert m, "a read-only credential is shown no reporting periods"
    # Only a successful read can say there are none.
    reads = [c for c in re.findall(r"setPeriodsRead\(true\)", dash)]
    assert len(reads) == 1 and "if (live) { setPeriods(r.items); setPeriodsRead(true); }" in dash


def test_footprint_promises_no_more_runs_than_its_picker_lists():
    dash = flat(source("components/Dashboard.tsx"))
    assert "every run" not in dash
    assert ("Read-only: you can view this workspace's runs and reporting periods; a new "
            "calculation run or reporting period needs a credential with write access.") in dash


# --- pages that told a reader to write ------------------------------------------------

def test_reports_does_not_send_a_reader_to_add_data():
    reports = flat(source("components/Reports.tsx"))
    ro_at = reports.find("{!hasRun && readOnly(access) && (")
    rw_at = reports.find("{!hasRun && !readOnly(access) && (")
    end = reports.find("<div className=\"filters\">")
    assert -1 < ro_at < rw_at < end, "the no-run banner is not split by access"
    ro_banner, rw_banner = reports[ro_at:rw_at], reports[rw_at:end]
    assert "Add data" not in ro_banner and "go(\"data\")" not in ro_banner, ro_banner
    assert "need a credential with write access" in ro_banner, ro_banner
    assert reports.count("go(\"data\")") == 1 and "go(\"data\")" in rw_banner


def test_obligations_does_not_send_a_reader_to_complete_the_profile():
    page = flat(source("components/Obligations.tsx"))
    assert re.search(r"\{ro \? \( <div className=\"muted\" style=\{\{ marginTop: 10 \}\}> "
                     r"Completing the entity profile needs a credential with write access\. "
                     r"</div> \) : \( <button className=\"primary\" style=\{\{ marginTop: 10 \}\} "
                     r"onClick=\{\(\) => go\(\"settings\"\)\}>", page), page
    assert page.count("go(\"settings\")") == 1


def test_page_subtitles_describe_a_page_to_a_reader_without_an_instruction():
    app = flat(source("App.tsx"))
    titles = re.search(r"const TITLES: Record<Page, \{ title: string; sub: string; "
                       r"roSub\?: string \}> = \{(.*?)\};", app)
    assert titles, "TITLES has no read-only subtitle"
    entries = dict(re.findall(r"(\w+): \{ (title: .*?) \}", titles.group(1)))
    for page, verb in (("data", "Upload"), ("review", "Approve"), ("crosswalks", "Map"),
                       ("home", "what to do next")):
        assert verb in entries[page], (page, entries[page])
        ro_sub = re.search(r"roSub: \"([^\"]+)\"", entries[page])
        assert ro_sub and verb not in ro_sub.group(1), (page, entries[page])
    assert "<div className=\"sub\">{ro && t.roSub ? t.roSub : t.sub}</div>" in app
    assert "<Reports settings={settings} runId={runId} go={go} hasRun={hasRun} access={access} />" \
        in app
    assert "<Obligations settings={settings} go={go} version={version} access={access} />" in app


def test_the_review_queue_does_not_tell_a_reader_to_clear_it():
    review = flat(source("components/Review.tsx"))
    m = re.search(r"\{ro \? `The other \$\{page\.total_matched - page\.returned\} are at offset "
                  r"\$\{page\.next_offset\}\.` : `Clearing this page does not empty the queue",
                  review)
    assert m, "the paging line tells every credential to clear the page"
    assert review.count("Clearing this page") == 1

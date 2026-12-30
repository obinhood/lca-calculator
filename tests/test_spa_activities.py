"""The Activities page: every row of the inventory, and voiding a wrong one.

POST /activities/{id}/void has no place in the app until this page, and no page listed the
activities at all: a row typed 100,000 kWh for 10,000 could be corrected only by hand-made
API calls. The page sends what the API takes, says a void is final and what to do next, and
names the runs that are out of date.

These run the page's own request code against the real API (tests/spa_call.mjs), render its
parts (tests/spa_render.mjs), and pin in the source what only an effect does.
"""
import json
import re

import pytest

from tests.spa_source_util import calls, definition, flat, source
from tests.test_spa_unknown_is_not_no import _node, _render, env  # noqa: F401

HEAD = "date,category,subcategory,description,quantity,unit,geo\n"
S = {"baseUrl": "http://testserver", "apiKey": ""}
ACTIVITY = {"id": 12, "date": "2025-03-01", "category": "electricity", "subcategory": None,
            "description": "HQ", "quantity": 100000, "unit": "kWh", "geo": "GB",
            "source_file": "a.csv", "voided_at": None, "void_reason": None,
            "voided_actor": None}
# What the list says of a row besides, and the answer to a void does not.
LISTED = {**ACTIVITY, "entity_id": None, "mapping_status": "auto", "coverage_start": None,
          "coverage_end": None}
WRITER = {"mayWrite": True, "mayAdminister": True, "kind": "org_key", "tokenId": None,
          "role": None, "scopes": "write", "actor": "org_key"}
READER = {**WRITER, "mayWrite": False, "mayAdminister": False, "why": "Signed in as aud."}


def sent_by_the_page(client, key, fn, *args):
    """What api.ts sends for this call, replayed on the real app: (request, response)."""
    out = _node("spa_call.mjs", {"module": "api", "fn": fn, "record": True,
                                 "calls": [[{**S, "apiKey": key}, *args]]}, ["typescript"])
    req, = out["sent"]
    return req, client.request(req["method"], req["url"], headers=req["headers"],
                               content=req["body"])


def text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).replace("&quot;", '"')


@pytest.fixture
def org(env):  # noqa: F811
    key = env.post("/organisations", params={"name": "Rows"}).json()["api_key"]
    up = env.post("/activities/upload_csv", headers={"X-API-Key": key}, files={"file": (
        "a.csv", HEAD + "2025-01-15,electricity,,HQ,10000,kWh,GB\n"
                        "2025-03-01,electricity,,HQ,100000,kWh,GB\n", "text/csv")})
    assert up.status_code == 200, up.text
    return key


def reader_of(client, key):
    h = {"X-API-Key": key}
    user = client.post("/users", json={"email": "aud@r.test", "role": "auditor"}, headers=h)
    tok = client.post("/tokens", params={"scopes": "read", "user_id": user.json()["id"]},
                      json={"label": "aud"}, headers=h)
    assert tok.status_code == 200, tok.text
    return tok.json()["api_key"]


def test_the_page_lists_and_voids_through_the_real_api(env, org):  # noqa: F811
    run = env.post("/calculate/run", params={"gwp_set": "AR6"}, headers={"X-API-Key": org})
    assert run.status_code == 200, run.text
    run_id = run.json()["run"]["id"]
    _, listed = sent_by_the_page(env, org, "api.activities", 100, 0)
    page = listed.json()
    assert (page["total_matched"], page["offset"], page["has_more"]) == (2, 0, False), page
    wrong, right = page["items"]                       # newest first
    assert wrong["id"] > right["id"] and wrong["quantity"] == 100000, page
    assert set(LISTED) <= set(wrong), set(LISTED) - set(wrong)

    # Refused, and nothing changed: a blank reason, an unknown row, a read-only credential.
    for key, row, reason, status in ((org, wrong["id"], "  ", 400), (org, 9999, "typo", 404),
                                     (reader_of(env, org), wrong["id"], "typo", 403)):
        _, r = sent_by_the_page(env, key, "api.voidActivity", row, reason)
        assert (r.status_code, bool(r.json()["detail"])) == (status, True), r.text
    assert sent_by_the_page(env, org, "api.activities", 100, 0)[1].json() == page

    req, done = sent_by_the_page(env, org, "api.voidActivity", wrong["id"], "typed 100,000")
    assert "?" not in req["url"] and json.loads(req["body"]) == {"reason": "typed 100,000"}, req
    assert done.status_code == 200, done.text
    # The runs the page names, and the row it puts back in its list.
    assert done.json()["runs_that_froze_it"] == [run_id], done.json()
    assert done.json()["findings_superseded"] == [], done.json()
    assert set(ACTIVITY) <= set(done.json()["activity"]), done.json()
    after = sent_by_the_page(env, org, "api.activities", 100, 0)[1].json()
    assert after["total_matched"] == 2, "a voided row left the list"
    assert after["items"][0]["void_reason"] == "typed 100,000" and after["items"][0]["voided_at"]
    again = sent_by_the_page(env, org, "api.voidActivity", wrong["id"], "again")[1]
    assert again.status_code == 409 and again.json()["error"]["context"]["voided_at"], again.text


def test_the_form_says_a_void_is_final_and_a_refusal_is_not_an_unknown():
    base = {"activity": ACTIVITY, "busy": False, "sending": False, "onVoid": "<fn>",
            "onCancel": "<fn>", "onReload": "<fn>", "error": None}
    plain, refused, silent = map(text, _render("components/ActivityVoid", [
        base, {**base, "error": {"status": 409, "message": "activity 12 was voided"}},
        {**base, "error": {"message": "Failed to fetch"}}]))
    assert "This is final: a void cannot be undone." in plain
    assert "void it, then upload the right one" in plain and "Reason (required)" in plain
    assert "Not voided. activity 12 was voided" in refused, refused
    assert "not known" not in refused
    assert "it is not known whether this row was voided" in silent and "Not voided" not in silent


def test_the_outcome_names_the_runs_that_are_out_of_date():
    done = {"voided": True, "activity": {**ACTIVITY, "voided_at": "2026-12-29T09:00:00+00:00"},
            "note": "", "findings_superseded": []}
    cases = [{**done, "runs_that_froze_it": r} for r in ([4, 7], [7], [])]
    two, one, none = map(text, _render_outcome(cases))
    assert "Voided activity #12 (100,000 kWh, electricity, 2025-03-01)." in two, two
    assert "Out of date now: runs #4, #7." in two and "Calculate again" in two, two
    assert "Out of date now: run #7." in one, one
    assert "No run has a figure from this row." in none and "Calculate again" not in none, none
    for said in (two, one, none):
        # A run that only listed the row as unmatched is not in the answer (its `note`).
        assert "A run that listed the row as unmatched is out of date too" in said
        assert "upload the right one in a file of its own" in said


def _render_outcome(results):
    return _node("spa_render.mjs", {
        "component": "components/ActivityVoid", "export": "VoidOutcome",
        "renders": [{"r": r, "go": "<fn>", "onDismiss": "<fn>"} for r in results]},
        ["esbuild", "react", "react-dom"])


def test_write_controls_wait_for_the_server_to_say_the_credential_may_write():
    """The note both this page and Reporting entities show, and the one rule both read."""
    base = {"cannot": "You can see every row.", "actions": "Voiding a row is offered",
            "onRecheck": "<fn>", "meError": None, "refused": None}
    writer, reader, unknown, failed = map(text, _render("components/WriteAccess", [
        {**base, "shown": WRITER}, {**base, "shown": READER}, {**base, "shown": None},
        {**base, "shown": None, "meError": "service unavailable"}]))
    assert writer.strip() == "", writer
    assert "This credential is read-only. You can see every row." in reader, reader
    assert "read-only" not in unknown and "once the server has said" in unknown, unknown
    assert "service unavailable" in failed and "Check again" in failed, failed
    rule = flat(definition(source("components/WriteAccess.tsx"), "useWriteAccess"))
    assert "canWrite: shown?.mayWrite === true" in rule, rule
    page = flat(source("components/Activities.tsx"))
    assert "{canWrite && open === a.id && !a.voided_at && (" in page
    assert "{canWrite && ( <td>{!a.voided_at && ( <button disabled={busy}" in page, page


def test_a_list_not_read_is_never_an_empty_one():
    props = {"settings": {**S, "apiKey": "k"}, "version": 0, "access": WRITER, "meError": None,
             "onRecheck": "<fn>", "onChanged": "<fn>", "go": "<fn>"}
    first = text(_render("components/Activities", [props])[0])
    assert "Loading…" in first and "No activities" not in first, first
    src = source("components/Activities.tsx")
    effect, = [flat(e) for e in calls(src, "useEffect") if "api.activities(" in e]
    assert calls(effect, ".catch")[0] == ("((e) => { if (live) { setView(null); "
                                          "setLoadError(e.message); } })"), effect
    assert re.search(r"\{loadError \? \(.*?\) : view === null \? \(.*?Loading….*?\) : "
                     r"view\.total_matched === 0 \? \( <p className=\"muted\">No activities yet\.",
                     flat(src)), "the empty list is not behind a read"


def test_one_write_at_a_time_and_none_outlives_its_credential():
    """The rule every page with more than one write reads, and that this one sends by it."""
    alone = flat(definition(source("components/useOneAtATime.ts"), "alone"))
    assert ("{ if (acting.current) return; acting.current = true; setSending(what); "
            "try { await send(); } catch (e: any) { if (e?.status === 403) onReadOnly(e.message); "
            "else onFailed(e); } finally { acting.current = false; setSending(null); } }"
            ) in alone, alone
    src = source("components/Activities.tsx")
    assert "= useOneAtATime(setRefused);" in src
    act = flat(definition(src, "voidRow"))
    assert act.startswith('const voidRow = (a: Activity, reason: string) => alone("void", '
                          "async () => { setVoidError(null);"), act
    # The row is voided on screen by the answer, not only by a read that may fail.
    answered = act.find("await api.voidActivity(settings, a.id, reason);")
    assert -1 < answered < act.find("setOutcome(r);") < act.find(
        "wrote([r.activity.id], r.activity); }, setVoidError);"), act
    assert "ids.includes(x.id) ? { ...x, ...now } : x" in flat(definition(src, "wrote"))
    assert "<Activities key={mine} settings={settings}" in flat(source("App.tsx"))

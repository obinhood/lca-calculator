"""The Reporting entities page: what each entity states, correcting it, withdrawing it.

An entity's share and control decide how much of its emissions every run counts, and the app
showed none of them: neither GET /entities, POST /entities/{id}/correct nor the history had a
place in it. What must hold of the page is that a fact nobody stated is never shown, or sent,
as "no" or as 0; that a correction sends the changed facts and no other; and that a value it
cannot read is refused by the server and never stored as a cleared one.

These run the page's own rules and request code (tests/spa_call.mjs) against the real API,
and render its parts (tests/spa_render.mjs).
"""
import json
import re

import pytest

from app.services.boundary import ACCOUNTING_CATEGORIES
from app.services.entity_corrections import CORRECTABLE
from tests.spa_source_util import calls, definition, flat, source
from tests.test_spa_activities import HEAD, READER, S, WRITER, reader_of, sent_by_the_page, text
from tests.test_spa_unknown_is_not_no import _call, _render, env  # noqa: F401

BLANK = {k: "" for k in CORRECTABLE}
STORED = {**{k: None for k in CORRECTABLE}, "id": 1, "name": "Harbour JV",
          "accounting_category": "associate", "equity_share_pct": 40,
          "operational_control": False, "created_at": "2026-01-02T03:04:05+00:00",
          "declared_actor": "org_key", "declared_at": None}
FORM = {**BLANK, "name": "Harbour JV", "accounting_category": "associate",
        "equity_share_pct": "40", "operational_control": "no"}


@pytest.fixture
def key(env):  # noqa: F811
    return env.post("/organisations", params={"name": "Group"}).json()["api_key"]


def declared(client, key):
    out, = _call("entityFacts", "declaration", [[FORM]])
    req, r = sent_by_the_page(client, key, "api.declareEntity", out["params"], out["json"])
    assert r.status_code == 200, r.text
    return req, r.json()


def test_the_form_holds_every_fact_the_api_corrects():
    form, = _call("entityFacts", "formOf", [[None]])
    assert form == BLANK, set(form) ^ set(BLANK)
    # The categories are mirrored from the API, which serves no list of them.
    listed = source("entityFacts.ts")
    listed = listed[listed.index("export const CATEGORIES"):listed.index("export const FACTS")]
    assert re.findall(r'\["(\w+)", "', listed) == list(ACCOUNTING_CATEGORIES)


def test_a_fact_nobody_stated_is_not_a_no():
    said = _call("entityFacts", "factText", [
        ["operational_control", None], ["operational_control", False],
        ["operational_control", True], ["equity_share_pct", None], ["equity_share_pct", 0],
        ["equity_share_pct", 40], ["equity_share_pct", "forty"],
        ["accounting_category", "associate"],
        ["accounting_category", "a_new_one"], ["effective_from", None]])
    assert said == ["not stated", "No", "Yes", "not stated", "0%", "40%", "forty", "Associate",
                    "a_new_one", "not stated"], said
    form, = _call("entityFacts", "formOf", [[STORED]])
    assert form == FORM, form


def test_a_correction_sends_the_changed_facts_and_no_other():
    def changed(**typed):
        return _call("entityFacts", "changedFacts", [[STORED, {**FORM, **typed}]])[0]
    assert changed() == {}
    assert changed(equity_share_pct="30") == {"equity_share_pct": 30}
    # Cleared is null, "not stated": never 0, never false, never left out.
    assert changed(equity_share_pct="", operational_control="") == {
        "equity_share_pct": None, "operational_control": None}
    assert changed(financial_control="no") == {"financial_control": False}
    # The same value typed another way is no change, and blanks around a fact are not of it.
    assert changed(equity_share_pct="40.0", name=" Harbour JV ", entity_ref="  ") == {}
    # The field is in percent, so a typed "%" says nothing more.
    assert changed(equity_share_pct="30%") == {"equity_share_pct": 30}
    assert changed(equity_share_pct="12.5 %") == {"equity_share_pct": 12.5}
    assert changed(equity_share_pct="40%") == {}
    # No number: sent as typed for the server to refuse. As NaN it is null in JSON, and
    # would clear the stored share.
    for typed in ("%", "30%%", "forty", "1e999", "3O"):
        assert changed(equity_share_pct=typed) == {"equity_share_pct": typed}, typed


def test_the_page_declares_corrects_and_reads_through_the_real_api(env, key):  # noqa: F811
    req, made = declared(env, key)
    # A fact left blank is not sent; the two reasons are never in the URL.
    assert "operational_control=false" in req["url"] and "financial_control" not in req["url"]
    assert made["name"] == "Harbour JV" and made["note"], made
    _, listed = sent_by_the_page(env, key, "api.entities", 100, 0)
    row, = listed.json()["items"]
    assert set(STORED) <= set(row), set(STORED) - set(row)
    assert (row["equity_share_pct"], row["operational_control"], row["financial_control"]) == \
        (40.0, False, None), row

    # Refused, and nothing changed: a blank reason, an unknown entity, a read-only
    # credential, a share that is no number, and one out of range (the server's own rule).
    share = {"equity_share_pct": 30}
    for k, eid, fields, reason, status in (
            (key, row["id"], share, "  ", 400), (key, 9999, share, "sold", 404),
            (reader_of(env, key), row["id"], share, "sold", 403),
            (key, row["id"], {"equity_share_pct": "30%"}, "sold", 422),
            (key, row["id"], {"equity_share_pct": 130}, "sold", 400)):
        _, r = sent_by_the_page(env, k, "api.correctEntity", eid, fields, reason)
        assert (r.status_code, bool(r.json()["detail"])) == (status, True), r.text
    assert sent_by_the_page(env, key, "api.entityHistory", row["id"])[1].json()["corrections"] == []

    fields, = _call("entityFacts", "changedFacts", [
        [row, {**FORM, "equity_share_pct": "30", "operational_control": ""}]])
    req, done = sent_by_the_page(env, key, "api.correctEntity", row["id"], fields, "sold a part")
    assert "?" not in req["url"] and json.loads(req["body"]) == {
        "equity_share_pct": 30, "operational_control": None, "reason": "sold a part"}, req
    assert done.status_code == 200, done.text
    assert done.json()["boundary_changed"] is True and done.json()["note"], done.json()
    assert done.json()["entity"]["operational_control"] is None

    kept = sent_by_the_page(env, key, "api.entityHistory", row["id"])[1].json()
    assert kept["entity"]["equity_share_pct"] == 30 and kept["as_declared"]["equity_share_pct"] == 40
    c, = kept["corrections"]
    assert (c["reason"], c["actor"], bool(c["at"])) == ("sold a part", "org_key", True), c
    assert c["changes"]["equity_share_pct"] == {"before": 40.0, "after": 30.0}, c
    assert sent_by_the_page(env, key, "api.entityHistory", 9999)[1].status_code == 404


def test_the_withdrawal_carries_its_reason_in_the_body_only(env, key):  # noqa: F811
    req, _ = sent_by_the_page(env, key, "api.withdrawEntity", 3, "declared twice")
    assert (req["method"], req["url"]) == ("POST", "http://testserver/entities/3/withdraw"), req
    assert json.loads(req["body"]) == {"reason": "declared twice"}, req


def test_a_refused_withdrawal_lists_what_still_names_the_entity():
    base = {"settings": {**S, "apiKey": "k"}, "entity": STORED, "busy": False,
            "sending": False, "onWithdraw": "<fn>", "onReload": "<fn>", "error": None,
            "moving": False, "moveError": None, "moved": None, "onMove": "<fn>"}
    refused = {"status": 409, "message": "still in use", "context": {
        "message": "still in use", "activity_ids": [4, 9], "activities": 60,
        "meter_ids": [2], "meters": 1}}
    plain, held, moved, meters, silent = map(text, _render("components/EntityWithdraw", [
        base, {**base, "error": refused}, {**base, "moved": "Moved 60 activities to Plant."},
        {**base, "error": {**refused, "context": {"meter_ids": [2]}}},
        {**base, "error": {"message": "Failed to fetch"}}]))
    assert "This is final: a withdrawn entity cannot be brought back." in plain, plain
    assert "Not withdrawn. still in use" in held and "Activities: #4, #9 and 58 more" in held, held
    # The way out is on the refusal itself: all of them, not only the ones it lists.
    assert "Hourly meters: #2 " in held and "Move all 60 activities to" in held, held
    assert "Hourly meters: #2" in meters and "activities to" not in meters, meters
    assert "Moved 60 activities to Plant." in moved and "Moved" not in plain, moved
    assert "it is not known whether this was withdrawn" in silent, silent


def test_the_activities_in_the_way_are_moved_from_the_page(env, key):  # noqa: F811
    def entity(name):
        return env.post("/entities", headers={"X-API-Key": key}, params={
            "name": name, "accounting_category": "subsidiary"}).json()["id"]

    def withdraw(eid):
        return sent_by_the_page(env, key, "api.withdrawEntity", eid, "declared twice")[1]
    twice, plant = entity("Plant (again)"), entity("Plant")
    up = env.post("/activities/upload_csv", headers={"X-API-Key": key}, files={"file": (
        "a.csv", HEAD + "".join(f"2025-0{m}-15,electricity,,HQ,10,kWh,GB\n" for m in (1, 2, 3))
        + "2025-04-15,natural_gas,,HQ,10,kWh,GB\n", "text/csv")})
    assert up.status_code == 200, up.text
    env.post("/activities/entity", headers={"X-API-Key": key},
             params={"entity_id": twice, "category": "electricity"})
    assert (withdraw(twice).status_code, withdraw(plant).status_code) == (409, 200)

    # Refused, and nothing moved: to a withdrawn entity, by a read-only credential.
    for k, to, status in ((key, plant, 409), (reader_of(env, key), None, 403)):
        _, r = sent_by_the_page(env, k, "api.moveActivities", twice, to)
        assert r.status_code == status, r.text
    assert withdraw(twice).json()["error"]["context"]["activities"] == 3

    real = entity("Plant")
    req, r = sent_by_the_page(env, key, "api.moveActivities", twice, real)
    assert r.json()["updated"] == 3 and "to_organisation" not in req["url"], (req, r.text)
    # Its own and no other: the gas line, the organisation's, stays where it was.
    rows = env.get("/activities", headers={"X-API-Key": key}).json()["items"]
    assert sorted(((a["category"], a["entity_id"]) for a in rows), key=str) == \
        [("electricity", real)] * 3 + [("natural_gas", None)], rows
    # The organisation itself is said, never an entity left out.
    req, r = sent_by_the_page(env, key, "api.moveActivities", real, None)
    assert r.json()["updated"] == 3 and "to_organisation=true" in req["url"], (req, r.text)
    assert (withdraw(twice).status_code, withdraw(real).status_code) == (200, 200)


def test_moving_offers_no_target_until_one_is_chosen():
    props = {"settings": {**S, "apiKey": "k"}, "entity": STORED, "count": 1, "busy": False,
             "sending": False, "error": None, "onMove": "<fn>"}
    one, silent = _render("components/EntityMove", [
        props, {**props, "error": {"message": "Failed to fetch"}}])
    assert "Move this activity to" in text(one) and "The organisation itself" in text(one), one
    assert re.search(r"<button[^>]* disabled=\"\"[^>]*>Move them", one), one
    assert "it is not known whether they were moved" in text(silent), text(silent)
    page = flat(source("components/EntityMove.tsx"))
    # Neither the entity being emptied nor a withdrawn one is a place to move to.
    assert "filter((e) => !e.withdrawn_at && e.id !== entity.id)" in page, page
    move = flat(definition(source("components/EntityView.tsx"), "move"))
    assert "if (acting.current) return; acting.current = true;" in move, move
    assert "if (e?.status === 403) onReadOnly(e.message); else setMoveError(e);" in move, move


def test_a_withdrawn_entity_says_so_and_is_offered_nothing():
    live, gone = map(text, _render_withdrawal([STORED, {
        **STORED, "withdrawn_at": "2026-12-29T09:00:00+00:00", "withdrawn_actor": "user:a@g.test",
        "withdrawn_reason": "declared twice"}]))
    assert live == ""
    assert "Withdrawn 2026-12-29 09:00 UTC by user:a@g.test : declared twice" in gone, gone
    view = flat(source("components/EntityView.tsx"))
    forms = view.find("{canWrite && !e.withdrawn_at && (")
    assert -1 < forms < view.find("<EntityCorrect ") < view.find("<EntityWithdraw "), forms
    assert view.count("<EntityCorrect ") == view.count("<EntityWithdraw ") == 1


def _render_withdrawal(entities):
    from tests.test_spa_unknown_is_not_no import _node
    return _node("spa_render.mjs", {
        "component": "components/EntityView", "export": "Withdrawal",
        "renders": [{"e": e} for e in entities]}, ["esbuild", "react", "react-dom"])


def test_the_correction_form_starts_from_what_is_stored():
    props = {"entity": STORED, "busy": False, "sending": False, "error": None,
             "onCorrect": "<fn>", "onReload": "<fn>"}
    html, = _render("components/EntityCorrect", [props])
    assert 'value="Harbour JV"' in html and 'value="40"' in html, html
    assert "Nothing is changed yet." in html and "You are changing" not in html
    # A correction somebody else made meanwhile starts the form again: kept, its old values
    # would read as this user's change back.
    assert "<EntityCorrect key={view.corrections.length} entity={e}" in \
        flat(source("components/EntityView.tsx"))


def test_a_list_not_read_is_never_an_empty_one():
    props = {"settings": {**S, "apiKey": "k"}, "version": 0, "meError": None,
             "onRecheck": "<fn>", "go": "<fn>"}
    writer, reader, unknown = map(text, _render("components/Entities", [
        {**props, "access": a} for a in (WRITER, READER, None)]))
    for said in (writer, reader, unknown):
        assert "Loading…" in said and "No entities" not in said, said
    assert "Declare an entity" in writer
    assert "Declare an entity" not in reader and "This credential is read-only." in reader
    assert "Declare an entity" not in unknown and "once the server has said" in unknown
    for component, ask in (("Entities", "api.entities("), ("EntityView", "api.entityHistory(")):
        effect, = [flat(e) for e in calls(source(f"components/{component}.tsx"), "useEffect")
                   if ask in e]
        assert calls(effect, ".catch")[0] == ("((e) => { if (live) { setView(null); "
                                              "setLoadError(e.message); } })"), effect


def test_one_action_at_a_time_and_none_outlives_its_credential():
    assert "<Entities key={mine} settings={settings}" in flat(source("App.tsx"))
    act = flat(definition(source("components/EntityView.tsx"), "act"))
    assert ("{ if (acting.current) return; acting.current = true; setSending(action); "
            "setFailed(null); setMoveError(null); try { setDone({ action, r: await send() }); setView(null); again();"
            ) in act, act
    assert "if (e?.status === 403) onReadOnly(e.message); else setFailed({ action, error: e });" \
        in act, act

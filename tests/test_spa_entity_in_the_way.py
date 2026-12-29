"""What refuses a withdrawal can be taken out of its way from the entity's page.

POST /entities/{id}/withdraw is refused while an activity, a removal or an hourly meter
belongs to the entity. The page moved the activities and only showed the other two: with one
removal and one meter left, the reader was sent to POST /removals/{id}/void and POST
/hourly/meters/{id}/correct by hand. It also had nothing to ask in between but the withdrawal
itself, which withdraws once nothing is left.

These run the page's request code against the real API (tests/spa_call.mjs), render its parts
from the real answers (tests/spa_render.mjs), and pin in the source what only an effect does.
"""
import json
import re

import pytest

from tests.spa_source_util import calls, definition, flat, source
from tests.test_entity_withdrawal import REMOVAL
from tests.test_spa_activities import HEAD, S, reader_of, sent_by_the_page, text
from tests.test_spa_entities import STORED
from tests.test_spa_unknown_is_not_no import _call, _node, _render, env  # noqa: F401


class Held:
    """An organisation whose entity `jv` holds 2 activities, a reversed removal and 2 meters."""

    def __init__(self, client):
        self.c = client
        self.key = client.post("/organisations", params={"name": "Group"}).json()["api_key"]
        self.h = {"X-API-Key": self.key}
        self.jv, self.plant = self.entity("Harbour JV"), self.entity("Plant")
        up = client.post("/activities/upload_csv", headers=self.h, files={"file": (
            "a.csv", HEAD + "2025-01-15,electricity,,HQ,10,kWh,GB\n"
                            "2025-02-15,electricity,,HQ,20,kWh,GB\n", "text/csv")})
        assert up.status_code == 200, up.text
        self.post("/activities/entity", entity_id=self.jv)
        self.removal = self.post("/removals", **REMOVAL, entity_id=self.jv)["id"]
        self.reversal = self.post("/removals", **{**REMOVAL, "quantity_tco2e": 4}, record_kind=(
            "reversal"), reverses_record_id=self.removal, entity_id=self.plant)["id"]
        self.meters = [self.post("/hourly/meters", metering_point=p, entity_id=self.jv,
                                 active_from="2025-01-01")["id"] for p in ("P-1", "P-2")]

    def post(self, path, **params):
        r = self.c.post(path, params=params, headers=self.h)
        assert r.status_code == 200, (path, r.text)
        return r.json()

    def entity(self, name):
        return self.post("/entities", name=name, accounting_category="subsidiary")["id"]

    def page(self, fn, *args, key=None):
        return sent_by_the_page(self.c, key or self.key, fn, *args)

    def view(self, entity_id):
        listed = self.c.get("/entities", headers=self.h).json()["items"]
        return next(e for e in listed if e["id"] == entity_id)

    def still(self):
        r = self.page("api.entityHistory", self.jv)[1]
        assert r.status_code == 200, r.text
        return r.json()["still_attributed"]


@pytest.fixture
def held(env):  # noqa: F811
    return Held(env)


ENTITIES = {"list": None, "failed": None}


def shown(still, **more):
    """The page's way out, rendered from what the API answered."""
    out, = _node("spa_render.mjs", {
        "component": "components/EntityInTheWay", "export": "StillInTheWay", "renders": [{
            "settings": {**S, "apiKey": "k"}, "entity": {**STORED, "id": 1}, "held": still,
            "entities": ENTITIES,
            "busy": False, "sending": None, "open": None, "error": None, "go": "<fn>",
            "onOpen": "<fn>", "onReload": "<fn>", "onClear": "<fn>", **more}]},
        ["esbuild", "react", "react-dom"])
    return out


def test_each_thing_in_the_way_is_cleared_by_the_calls_the_page_sends(held):
    """To the withdrawal itself, asking what is left after each and never by withdrawing."""
    assert held.page("api.withdrawEntity", held.jv, "declared twice")[1].status_code == 409
    still = held.still()
    assert (still["activities"], still["removals"], still["meters"]) == (2, 1, 2), still
    # The record that must go first is offered first, though it is another entity's.
    assert [r["id"] for r in still["removal_records"]] == [held.reversal, held.removal]

    # Refused, and nothing changed: out of order, by a read-only credential, without a reason.
    reader = reader_of(held.c, held.key)
    for args, key, status in (
            (("api.voidRemoval", held.removal, "typo"), None, 409),
            (("api.voidRemoval", held.reversal, "typo"), reader, 403),
            (("api.voidRemoval", held.reversal, " "), None, 400),
            (("api.moveMeter", held.meters[0], held.plant, "sold"), reader, 403),
            (("api.moveMeter", held.meters[0], held.plant, ""), None, 400),
            (("api.moveMeter", held.meters[0], 9999, "sold"), None, 404),
            (("api.withdrawMeter", held.meters[0], "typo"), reader, 403),
            (("api.withdrawMeter", held.meters[0], " "), None, 400)):
        r = held.page(*args, key=key)[1]
        assert (r.status_code, bool(r.json()["detail"])) == (status, True), (args, r.text)
    assert held.still() == still

    for i, left in ((held.reversal, [held.removal]), (held.removal, [])):
        req, r = held.page("api.voidRemoval", i, "entered twice")
        assert r.status_code == 200 and "?" not in req["url"], (req, r.text)
        assert json.loads(req["body"]) == {"reason": "entered twice"}, req
        assert r.json()["removal"]["id"] == i and r.json()["runs_that_froze_it"] == []
        assert [x["id"] for x in held.still()["removal_records"]] == left

    # One meter goes to the organisation itself, said as null and never left out; its other
    # facts stay as they were. The other was registered by mistake.
    req, r = held.page("api.moveMeter", held.meters[0], None, "it is the site's")
    assert json.loads(req["body"]) == {"entity_id": None, "reason": "it is the site's"}, req
    assert r.status_code == 200 and (r.json()["entity_id"], r.json()["active_from"]) == (
        None, "2025-01-01"), r.text
    assert [m["id"] for m in held.still()["meter_records"]] == [held.meters[1]]
    assert held.page("api.withdrawMeter", held.meters[1], "registered twice")[1].status_code == 200

    assert held.page("api.moveActivities", held.jv, held.plant)[1].json()["updated"] == 2
    still = held.still()
    assert (still["activities"], still["removals"], still["meters"]) == (0, 0, 0), still
    assert "Nothing that counts belongs to it any more." in text(shown(still))
    assert held.page("api.withdrawEntity", held.jv, "declared twice")[1].status_code == 200


def test_the_page_offers_each_call_and_the_reversal_first(held):
    still = held.still()
    html = shown(still)
    said = text(html)
    assert "Move all 2 activities to" in said and "Removal records: 1" in said, said
    assert "tick the ones to move" in said, said
    offered = re.findall(r'aria-label="([^"]+)"', html)
    assert offered == [f"Void removal record #{held.reversal}",
                       f"Move meter P-1, #{held.meters[0]}", f"Withdraw meter P-1, #{held.meters[0]}",
                       f"Move meter P-2, #{held.meters[1]}", f"Withdraw meter P-2, #{held.meters[1]}"]
    assert f"Void #{held.reversal} first" in said, said
    # "#2" alone, beside "#2 reversal of #1", read as record 2: by its name, as an entity,
    # and by its number alone only while the name is not known.
    assert f"belongs to entity #{held.plant}" in said, said
    named = {"items": [held.view(held.plant)], "total_matched": 1}
    assert f"belongs to Plant (entity #{held.plant})" in text(
        shown(still, entities={"list": named, "failed": None}))
    assert "4 tCO₂e" in said and "POST /removals" in said, said
    # Once the reversal is voided, the removal is what is offered.
    held.page("api.voidRemoval", held.reversal, "entered twice")
    after = shown(held.still())
    assert f'aria-label="Void removal record #{held.removal}"' in after and " first" not in text(after)


def test_a_void_and_a_meters_withdrawal_say_they_are_final_before_they_are_sent(held):
    still, meter = held.still(), held.meters[0]
    void = text(shown(still, open=f"void {held.reversal}"))
    assert "This is final: a void cannot be undone." in void and "Reason (required)" in void, void
    gone = text(shown(still, open=f"withdraw meter {meter}"))
    assert "This is final: a withdrawn meter cannot be brought back." in gone, gone
    move = text(shown(still, open=f"move meter {meter}"))
    assert "Register it for" in move and "final" not in move and "Reason (required)" in move, move
    # It asks once more: what sends it is not there until the reason has been given.
    assert "Void this record…" in void and "Yes, void" not in void, void
    assert "Withdraw this meter…" in gone and "Yes, withdraw it" not in gone, gone
    form = flat(source("components/FinalForm.tsx"))
    assert form.count("onSend(") == 1 and "useState(false)" in form, form
    assert form.index("{!confirming ? (") < form.index("This cannot be undone.") < \
        form.index("onSend(reason.trim())"), form
    assert "disabled={busy || !reason.trim()} onClick={() => setConfirming(true)}" in form, form
    # A removal a live record reverses opens no form, whatever was open before.
    assert "This is final" not in text(shown(still, open=f"void {held.removal}"))


def test_a_refusal_is_not_an_unknown_and_shows_on_the_form_it_answers(held):
    still = held.still()
    form = f"void {held.reversal}"
    refused = text(shown(still, open=form, error={"status": 409, "message": "record was voided"}))
    assert "Not voided. record was voided" in refused and "not known" not in refused, refused
    silent = text(shown(still, open=form, error={"message": "Failed to fetch"}))
    assert "it is not known whether this record was voided" in silent, silent
    assert "Not voided" not in silent and "Ask again what is in the way" in silent, silent
    moved = text(shown(still, open=f"move meter {held.meters[0]}",
                       error={"message": "Failed to fetch"}))
    assert "it is not known whether this meter was moved" in moved, moved
    # One of the activities' move is on that form, and an open form's is not.
    act = text(shown(still, error={"status": 409, "message": "entity was withdrawn"}))
    assert "Not moved. entity was withdrawn" in act and "Not moved" not in refused, act


def test_the_runs_a_void_leaves_out_of_date_are_the_ones_the_api_names(held):
    run = held.post("/calculate/run")["run"]["id"]
    answer = held.page("api.voidRemoval", held.reversal, "entered twice")[1].json()
    assert answer["runs_that_froze_it"] == [run], answer
    assert _voided([answer, {**answer, "runs_that_froze_it": [4, 7]},
                    {**answer, "runs_that_froze_it": []}]) == [
        f"Voided removal record #{held.reversal}. Out of date now: run #{run}. It includes this "
        "record, so its removals statement is blocked until you calculate again.",
        f"Voided removal record #{held.reversal}. Out of date now: runs #4, #7. They include this "
        "record, so their removals statement is blocked until you calculate again.",
        f"Voided removal record #{held.reversal}. No run includes it."]


def _voided(answers):
    out = _node("spa_render.mjs", {
        "component": "components/HeldRemovals", "export": "removalVoided",
        "renders": answers}, ["esbuild", "react", "react-dom"])
    return [re.sub(r"<[^>]+>", "", s) for s in out]


def test_what_is_not_listed_or_not_stated_is_said(held):
    still = held.still()
    many = text(shown({**still, "removals": 60, "meters": 52}))
    # 1 of the 60 is listed (the reversal is another entity's), and 2 of the 52 meters.
    assert "59 more are listed once these are voided" in many, many
    assert "50 more are listed once these are moved or withdrawn" in many, many
    bare = {**still["removal_records"][0], "quantity_tco2e": None, "as_of_date": None,
            "entity_id": None}
    none = text(shown({**still, "removal_records": [bare]}))
    assert "not stated" in none and "no date" in none and " 0 tCO₂e" not in none, none
    assert "belongs to the organisation itself" in none, none


def test_it_asks_again_after_each_and_a_read_that_failed_is_not_nothing():
    way = source("components/EntityInTheWay.tsx")
    first = text(_render("components/EntityInTheWay", [{
        "settings": {**S, "apiKey": "k"}, "entity": STORED, "refusals": 1, "busy": False,
        "sending": None, "alone": "<fn>", "onCleared": "<fn>", "go": "<fn>"}])[0])
    assert "Asking what is still in the way…" in first and "Nothing" not in first, first
    effect, = [flat(e) for e in calls(way, "useEffect") if "api.entityHistory(" in e]
    # From nothing: an open form or an old refusal, put back with the new list, would take
    # the focus from the withdrawal that was just refused again.
    assert ("setHeld(null); setLoadError(null); show(null); api.entityHistory(settings, "
            "entity.id)") in effect, effect
    assert calls(effect, ".catch")[0] == ("((e) => { if (live) { setHeld(null); "
                                          "setLoadError(e.message); } })"), effect
    clear = flat(definition(way, "clear"))
    assert ("alone(what, async () => { setError(null); setDone({ text: await send() }); "
            "onCleared(); askAgain(); }, setError);") in clear, clear
    assert "api.withdrawEntity" not in way
    view = flat(source("components/EntityView.tsx"))
    # Offered with the withdrawal, so never to a credential that may not write.
    assert "{refusals > 0 && ( <EntityInTheWay " in view, view
    assert view.index("{canWrite && !e.withdrawn_at && (") < view.index("<EntityInTheWay ")
    assert ('if (action === "withdraw" && heldBy(error).length > 0) setRefusals((n) => n + 1);'
            ) in view, view

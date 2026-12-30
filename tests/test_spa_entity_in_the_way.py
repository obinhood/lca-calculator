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

from tests.spa_source_util import flat, source
from tests.test_entity_withdrawal import REMOVAL
from tests.test_spa_activities import HEAD, S, reader_of, sent_by_the_page, text
from tests.test_spa_entities import STORED
from tests.test_spa_said import ENTITY, drive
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


def test_nothing_is_in_the_way_only_once_none_of_the_three_is(held):
    """Each of them alone refuses the withdrawal, and the move is of activities only."""
    still = held.still()
    none = {"activities": 0, "removals": 0, "meters": 0, "removal_records": [], "meter_records": []}
    assert "Nothing that counts belongs to it any more." in text(shown(none))
    for kind, listed, offer in (("removals", "removal_records", "Removal records: 1"),
                                ("meters", "meter_records", "Hourly meters: 2")):
        alone = text(shown({**none, kind: still[kind], listed: still[listed]}))
        assert offer in alone and "Nothing that counts" not in alone, alone
        assert "activities to" not in alone and "tick the ones to move" not in alone, alone
    acts = text(shown({**none, "activities": 1}))
    assert "Move this activity to" in acts and "Nothing that counts" not in acts, acts


# The way out as the page shows it, and a history in which it was cleared.
WAY = ENTITY + """
  const at = {}, NONE = { ...HELD, activities: 0, removals: 0, removal_records: [] };
  const way = () => text().match(/In the way of withdrawing Harbour JV(.*)$/)?.[1] ?? null;
  await press("Open Harbour JV, entity #7"); await reads(NONE);
  await type("Reason for withdrawing", "declared twice");
  await withdraw(); await wrote("/entities/7/withdraw", held, 409);
"""


def test_the_page_and_the_way_out_go_by_one_read_of_the_entity():
    """Each kept its own: after "Reload the entity" the way out still said "Nothing that counts
    belongs to it any more. You can withdraw it above" under an answer of 2 activities."""
    out = drive(WAY + """
      at.asked = waiting("/entities/7/history").length; at.asking = way(); await reads();
      at.held = way();
      await type("activities to", "8"); await press("Move them");
      await wrote("/activities/entity", { updated: 2, note: "" }); at.moved = way();
      await reads(NONE); at.clear = way();
      await withdraw(); await fail("/entities/7/withdraw", "POST");
      await press("Reload the entity"); at.reloading = way(); await reads(HELD); at.reloaded = way();
      at.reason = field("Reason for withdrawing").value;
      await press("Void removal record #11"); await type("Reason (required)", "typo");
      await press("Void this record…"); await press("Yes, void #11");
      await wrote("/removals/11/void", { removal: { id: 11 }, runs_that_froze_it: [] });
      await fail("/entities/7/history"); at.unread = way(); at.page = text();
      await press("Ask again"); await reads(NONE); at.again = way();
      return at;""")
    assert out["asked"] == 1 and out["asking"] == "Asking what is still in the way…", out
    assert "Move all 2 activities to" in out["held"], out
    # What was done stays said, and nothing is said of what is left until it is answered.
    assert out["moved"].startswith("Moved 2 activities to Plant."), out
    for asked in ("moved", "reloading"):
        assert out[asked].endswith("Asking what is still in the way…"), (asked, out)
    assert out["clear"].endswith("belongs to it any more. You can withdraw it above."), out
    assert "Move all 2 activities to" in out["reloaded"] and "Nothing" not in out["reloaded"], out
    assert out["reason"] == "declared twice", out
    # A read that failed is not "nothing", for the page either, which keeps what it had.
    assert out["unread"].startswith("Voided removal record #11."), out
    assert "Could not read what is still in the way: Failed to fetch" in out["unread"], out
    assert "Nothing" not in out["unread"] and "Removal records:" not in out["unread"], out
    assert "Could not load this entity again: Failed to fetch. What is below was" in out["page"], out
    assert "Nothing that counts belongs to it any more." in out["again"], out


def test_the_places_to_move_to_are_read_again_with_the_entity():
    """They were read once for the page, so one withdrawn since was offered after a reload."""
    out = drive(WAY + """
      const places = () => field("activities to").options.map((o) => o.value).filter(Boolean);
      await reads(); at.first = places(); at.asked = waiting("/entities").length;
      await withdraw(); await wrote("/entities/7/withdraw", held, 409);
      at.again = waiting("/entities").length; await read("/entities/7/history", history({ still_attributed: HELD }));
      at.kept = places();
      await read("/entities", list([jv, { ...plant, withdrawn_at: "2026-12-29T10:00:00+00:00" }]));
      at.now = places(); return at;""")
    assert (out["first"], out["asked"], out["again"]) == (["org", "8"], 0, 1), out
    assert (out["kept"], out["now"]) == (["org", "8"], ["org"]), out


def test_an_entity_found_withdrawn_is_not_offered_to_be_withdrawn():
    out = drive(WAY + """
      await reads();
      await type("activities to", "8"); await press("Move them");
      await wrote("/activities/entity", { updated: 2, note: "" });
      await read("/entities/7/history", history({ still_attributed: NONE, entity: { ...jv,
        withdrawn_at: "2026-12-29T10:00:00+00:00", withdrawn_actor: "user:b", withdrawn_reason: "dup" } }));
      return { way: way(), page: text(), offered: offered("Withdraw this entity…"), focus: focus() };""")
    assert (out["way"], out["offered"]) == (None, None), out
    assert "You can withdraw it above" not in out["page"], out
    # What the reader just did is still said, with why it leads nowhere now.
    assert out["focus"].startswith("Harbour JV has been withdrawn since."), out
    assert "Moved 2 activities to Plant." in out["focus"], out
    assert "Withdrawn 2026-12-29 10:00 UTC by user:b: dup" in out["page"], out


def test_a_withdrawal_refused_as_done_already_is_not_offered_again_beside_it():
    """ "Not withdrawn. entity 7 was withdrawn" stood over "You can withdraw it above": only a
    refusal over what is held read the entity again. One with no answer may have withdrawn it."""
    out = drive(WAY + """
      const gone = { still_attributed: NONE, entity: { ...jv, withdrawn_at: "2026-12-29T10:00:00+00:00",
                                                       withdrawn_actor: "user:b", withdrawn_reason: "dup" } };
      await reads(NONE); at.clear = way();
      await withdraw(); await fail("/entities/7/withdraw", "POST"); at.silent = way(); await reads(NONE);
      await withdraw(); await wrote("/entities/7/withdraw", { detail: "entity 7 was withdrawn" }, 409);
      at.refused = way(); at.why = text().includes("Not withdrawn. entity 7 was withdrawn");
      await read("/entities/7/history", history(gone)); at.then = [way(), focus(), text().includes("Not withdrawn")];
      return at;""")
    assert "You can withdraw it above." in out["clear"] and out["why"] is True, out
    assert out["silent"] == out["refused"] == "Asking what is still in the way…", out
    assert out["then"][0] is None and out["then"][2] is False, out
    assert out["then"][1].startswith("Harbour JV has been withdrawn since."), out


def test_a_refused_step_is_not_left_beside_a_newer_withdrawal():
    out = drive(WAY + """
      await reads();
      await type("activities to", "8"); await press("Move them");
      await wrote("/activities/entity", { detail: "entity 8 was withdrawn" }, 409); at.step = way();
      await withdraw(); at.sent = way();
      await wrote("/entities/7/withdraw", { detail: "name the reason" }, 409); await reads(); at.refused = way();
      return at;""")
    assert "Not moved. entity 8 was withdrawn" in out["step"], out
    for then in ("sent", "refused"):
        assert "Not moved." not in out[then] and "Move all 2 activities to" in out[then], out


def test_the_way_out_is_first_asked_for_and_only_with_the_withdrawal():
    props = {"settings": {**S, "apiKey": "k"}, "entity": STORED, "busy": False, "sending": None,
             "alone": "<fn>", "onCleared": "<fn>", "onAsk": "<fn>", "go": "<fn>", "done": None}
    asking, failed = map(text, _render("components/EntityInTheWay", [
        {**props, "held": None, "loadError": None}, {**props, "held": None, "loadError": "down"}]))
    assert "Asking what is still in the way…" in asking and "Nothing" not in asking, asking
    assert "Could not read what is still in the way: down" in failed and "Asking" not in failed, failed
    way = source("components/EntityInTheWay.tsx")
    assert "api.withdrawEntity" not in way and "api.entityHistory" not in way
    view = flat(source("components/EntityView.tsx"))
    # Offered with the withdrawal, so never to a credential that may not write.
    assert view.count("api.entityHistory(") == 1 and "{inTheWay && ( <EntityInTheWay " in view, view
    assert view.index("{canWrite && !e.withdrawn_at && (") < view.index("<EntityInTheWay ")

"""The Activities page shows the rows it is asked for, and moves the ones that are ticked.

The page listed every row there is, 100 at a time, and the only move the app had was of all
the activities of an entity. Finding one meter's rows among 2,000 was 20 pages of reading,
and giving 3 of an entity's 60 rows to another one was a hand-made call.

These run the page's request code against the real API (tests/spa_call.mjs), render its parts
(tests/spa_render.mjs), and pin in the source what only an effect does.
"""
import re

import pytest

from app.services.activity_filters import MAPPING_STATUSES
from tests.spa_source_util import SRC, definition, flat, source
from tests.test_spa_activities import READER, S, WRITER, reader_of, sent_by_the_page, text
from tests.test_spa_said import ACTIVITIES, ENTITY, drive
from tests.test_spa_unknown_is_not_no import _call, _render, env  # noqa: F401

BLANK = {"whose": "", "category": "", "source_file": "", "date_from": "", "date_to": "",
         "mapping_status": ""}
HEAD = "date,category,subcategory,description,quantity,unit,geo,coverage_start,coverage_end\n"


@pytest.fixture
def org(env):  # noqa: F811
    """Five rows of two files; the first two belong to Plant."""
    key = env.post("/organisations", params={"name": "Rows"}).json()["api_key"]
    h = {"X-API-Key": key}
    for name, rows in (("jan.csv", "2025-01-15,electricity,,a,10,kWh,GB,,\n"
                                   "2025-02-15,electricity,,b,20,kWh,GB,2024-12-01,2024-12-31\n"),
                       ("rest.csv", "2025-03-15,electricity,,c,30,kWh,GB,,\n"
                                    "2025-04-15,not_a_category,,d,40,kWh,GB,,\n"
                                    ",electricity,,e,50,kWh,GB,,\n")):
        r = env.post("/activities/upload_csv", headers=h,
                     files={"file": (name, HEAD + rows, "text/csv")})
        assert r.status_code == 200, r.text
    env.plant, env.depot = (env.post("/entities", headers=h, params={
        "name": n, "accounting_category": "subsidiary"}).json()["id"] for n in ("Plant", "Depot"))
    env.key = key
    assert env.post("/activities/entity", headers=h, params={
        "entity_id": env.plant, "source_file": "jan.csv"}).json()["updated"] == 2
    return env


def asked(client, **typed):
    """What the form typed so lists: the rows' descriptions, newest first, and the request."""
    only, = _call("activityFilter", "filterOf", [[{**BLANK, **typed}]])
    req, r = sent_by_the_page(client, client.key, "api.activities", 100, 0, only)
    assert r.status_code == 200, r.text
    assert r.json()["total_matched"] == len(r.json()["items"])
    return "".join(a["description"] for a in r.json()["items"]), req["url"]


def test_the_form_asks_for_what_was_typed_and_the_api_answers_it(org):
    listed, url = asked(org)
    assert (listed, url) == ("edcba", "http://testserver/activities?limit=100&offset=0")
    for typed, rows in (({"whose": str(org.plant)}, "ba"), ({"whose": "org"}, "edc"),
                        ({"whose": str(org.depot)}, ""), ({"category": "Electricity "}, "ecba"),
                        ({"source_file": "rest.csv"}, "edc"),
                        ({"mapping_status": "unmapped"}, "d"),
                        # b's date is in 2025 and the days it covers are not; e has no date.
                        ({"date_from": "2025-01-01", "date_to": "2025-03-31"}, "eca"),
                        ({"date_to": "2024-12-31"}, "eb"),
                        ({"whose": "org", "category": "electricity",
                          "date_from": "2025-01-01"}, "ec")):
        assert asked(org, **typed)[0] == rows, typed
    # Blanks alone are no filter; anything else goes as typed, for the server to refuse.
    assert _call("activityFilter", "filterOf", [[{**BLANK, "category": "  "}],
                                                [{**BLANK, "date_from": "soon"}]]) == \
        [{}, {"date_from": "soon"}]
    _, r = sent_by_the_page(org, org.key, "api.activities", 100, 0, {"date_from": "soon"})
    assert r.status_code == 400 and "date_from" in r.json()["detail"], r.text


def test_the_ticked_rows_move_and_no_other(org):
    rows = {a["description"]: a for a in sent_by_the_page(
        org, org.key, "api.activities", 100, 0)[1].json()["items"]}
    ids = [rows["b"]["id"], rows["c"]["id"]]
    # Refused, and nothing moved: by a read-only credential, with a voided row among them.
    assert sent_by_the_page(org, reader_of(org, org.key), "api.moveTheseActivities", ids,
                            org.depot)[1].status_code == 403
    sent_by_the_page(org, org.key, "api.voidActivity", rows["d"]["id"], "typed twice")
    assert sent_by_the_page(org, org.key, "api.moveTheseActivities",
                            [*ids, rows["d"]["id"]], org.depot)[1].status_code == 409
    assert asked(org, whose=str(org.depot))[0] == ""

    req, r = sent_by_the_page(org, org.key, "api.moveTheseActivities", ids, org.depot)
    assert r.json()["updated"] == 2, r.text
    assert f"activity_ids={ids[0]}%2C{ids[1]}" in req["url"], req
    assert "from_entity_id" not in req["url"] and "to_organisation" not in req["url"], req
    assert [asked(org, whose=w)[0] for w in (str(org.depot), str(org.plant), "org")] == \
        ["cb", "a", "ed"]
    # The organisation itself is said, never an entity left out.
    req, r = sent_by_the_page(org, org.key, "api.moveTheseActivities", ids[:1], None)
    assert r.json()["updated"] == 1 and "to_organisation=true" in req["url"], (req, r.text)
    assert asked(org, whose="org")[0] == "edb"


def test_the_match_of_a_row_is_said_in_the_apis_own_statuses():
    listed = source("activityFilter.ts")
    listed = listed[listed.index("export const MATCHES"):listed.index("export const matchText")]
    assert re.findall(r'\["(\w+)", "', listed) == list(MAPPING_STATUSES)
    assert _call("activityFilter", "matchText", [[None], ["needs_review"], ["a_new_one"]]) == [
        "No factor matched", "Waiting for review", "a_new_one"]


def test_the_form_names_the_entities_and_says_when_they_were_not_read():
    listed = {"items": [{"id": 3, "name": "Plant", "withdrawn_at": None},
                        {"id": 4, "name": "Old", "withdrawn_at": "2026-01-01T00:00:00+00:00"}],
              "total_matched": 2}
    base = {"shown": BLANK, "busy": False, "onShow": "<fn>", "onEvery": "<fn>"}
    read, failed, filtered = map(text, _render("components/ActivityFilters", [
        {**base, "entities": {"list": listed, "failed": None}},
        {**base, "entities": {"list": None, "failed": "service unavailable"}},
        {**base, "entities": {"list": listed, "failed": None},
         "shown": {**BLANK, "whose": "org"}}]))
    # A withdrawn entity may still hold rows, voided ones: they can be looked for.
    assert "Plant (#3)" in read and "Old (#4), withdrawn" in read, read
    assert "The organisation itself" in read and "could not be loaded" not in read
    assert "Your entities could not be loaded: service unavailable" in failed, failed
    assert "Show every row" in filtered and "Show every row" not in read, filtered


def test_a_move_is_offered_once_a_place_is_chosen_and_an_unknown_is_not_a_refusal():
    rows = [{"id": i, "entity_id": 7} for i in (1, 2, 3)]
    base = {"entities": {"list": None, "failed": None}, "rows": rows, "to": None, "busy": False,
            "sending": False, "onTo": "<fn>", "onMove": "<fn>", "onClear": "<fn>",
            "onReload": "<fn>", "error": None}
    org = {"id": None, "name": "the organisation itself"}
    plain, silent, refused, ready, none = _render("components/ActivityMove", [
        base, {**base, "error": {"message": "Failed to fetch"}},
        {**base, "error": {"status": 409, "message": "activities already voided"}},
        {**base, "to": org}, {**base, "to": org, "rows": []}])
    assert "Move 3 ticked rows to" in text(plain), text(plain)
    # Nothing to press without a place, nor without a row; there all the same (below).
    held = r"<button[^>]* disabled=\"\"[^>]*>Move them"
    assert [bool(re.search(held, h)) for h in (plain, ready, none)] == [True, False, True]
    assert "Move 0 ticked rows to" in text(none) and "Tick the rows to move." in text(none), none
    assert "it is not known whether they were moved" in text(silent), text(silent)
    assert "Not moved. activities already voided" in text(refused), text(refused)
    said = flat(definition(source("components/EntityMove.tsx"), "movedText"))
    # The API says how many moved, and not which runs counted them: neither does the page.
    assert "is out of date" in said and "calculate again each one you still report from" in said


def test_only_live_rows_on_screen_are_ticked_and_only_by_a_writer():
    page = flat(source("components/Activities.tsx"))
    assert ("const live = (view?.items ?? []).filter((a) => !a.voided_at).map((a) => a.id); "
            "const chosen = live.filter((id) => ticked.includes(id));") in page, page
    assert "{canWrite && ( <td>{!a.voided_at && ( <input type=\"checkbox\"" in page, page
    move = flat(definition(source("components/Activities.tsx"), "move"))
    assert "api.moveTheseActivities(settings, ids, to.id);" in move, move
    # The place goes with the move it was chosen for: the bar stays, and would keep it.
    assert ("setTicked([]); setTo(null); wrote(ids, { entity_id: to.id }); }, (e) =>"
            ) in move, move
    # The rows on screen go with the page and the filter they were ticked under.
    assert "const leave = () => { show(null); tick([]); };" in page, page
    assert "onOffset={(o) => { leave(); setOffset(o); }}" in page, page
    assert ("const filterBy = (f: FilterForm) => { leave(); setView(null); setOffset(0); "
            "setFilter({ ...f }); };") in page, page


def test_ticking_choosing_and_a_refusal_move_no_row():
    """The panel opened above the table on the first tick: every row dropped 183 px, and a
    second click made at once where row 3 had been unticked row 1. The browser's side of it is
    looked at in a browser; this pins what keeps the rows where they are."""
    page = flat(source("components/Activities.tsx"))
    # Below the rows, and there before anything is ticked: opening it could not move a row,
    # but closing it could, by making a page that is scrolled to its end shorter.
    assert "</tbody> </table></div> {canWrite && ( <ActivityMove " in page, page
    assert page.count("<ActivityMove ") == 1, page
    css = " ".join((SRC / "styles.css").read_text().split())
    bar = re.search(r"\} \.move-bar \{([^}]*)\}", css)[1]
    # As high whatever it says and wherever it is, in both layouts, and what does not fit
    # scrolls inside it. Sticking changes where it is seen and not the room it takes.
    assert " height: var(--move-bar); margin-top: 10px;" in f" {bar}", bar
    assert "position" not in bar, bar
    assert re.search(r"\.rows\.moving \.move-bar \{([^}]*)\}", css)[1].strip() == (
        "position: sticky; bottom: 0; z-index: 4;"), css
    assert re.findall(r"--move-bar: (\d+)px", css) == ["106", "172"], css
    says = re.search(r"\.move-bar \.says \{([^}]*)\}", css)[1]
    assert "min-height: 0;" in says, says
    said = re.search(r"\.move-bar \.says > div \{([^}]*)\}", css)[1]
    assert "max-height: 100%; overflow-y: auto;" in said, said
    # What the keyboard reaches in a row is not left under it, while it is there.
    assert ("scroll-margin-bottom: calc(var(--move-bar) + 12px);" in re.search(
        r"\.rows\.moving table :is\(input, button, textarea, \[tabindex\]\) \{([^}]*)\}", css)[1]), css
    assert css.count("scroll-margin-bottom") == 1, css


BAR = """
  const rows_ = () => root.all((e) => e.className.split(" ").includes("rows"))[0];
  const bar = () => root.all((e) => e.className === "move-bar")[0];
  /** Whether the bar stays at the bottom of the window. */
  const stays = () => rows_().className === "rows moving";
"""


def test_the_bar_stays_in_the_window_only_while_it_has_something_to_do():
    """With nothing ticked it covered all but one row of a window of 1024 x 768, to say
    "Tick the rows to move"."""
    out = drive(ACTIVITIES + BAR + """
      const at = { opened: stays() };
      await press("Tick activity #3"); at.ticked = stays();
      await press("Tick activity #3"); at.cleared = stays();
      await press("Tick activity #2"); await type("ticked row to", "8"); await press("Move them");
      at.moving = stays();
      // The refusal names the only ticked row: none is ticked, and the refusal is still to be read.
      await wrote("/activities/entity", { detail: "voided activity: [2]", error: { context: {
        message: "voided activity: [2]", activity_ids: [2], voided: 1 } } }, 409);
      at.refused = [stays(), text(bar()).startsWith("Move 0 ticked rows to"), focus().slice(0, 10)];
      await press("Reload the list"); at.reloaded = [stays(), focus()];
      await read("/activities", list([row(3), row(1)]));
      await press("Tick activity #1"); await type("ticked row to", "8"); await press("Move them");
      await wrote("/activities/entity", { updated: 1, note: "" }); at.moved = stays();
      return at;""")
    assert (out["opened"], out["ticked"], out["cleared"], out["moving"]) == (
        False, True, False, True), out
    assert out["refused"] == [True, True, "Not moved."], out
    # The bar is out of sight again: the focus is on the list that is being read.
    assert out["reloaded"] == [False, "Your activities"] and out["moved"] is False, out


def test_a_row_ticked_where_the_bar_comes_up_is_scrolled_clear_of_it():
    """Only by what the bar hides of it, only as the bar comes up, and never under the header,
    which is 81 px high here. The window is 768 px high, and the bar 106."""
    out = drive(ACTIVITIES + BAR + """
      const place = (id, top, bottom) => {
        named(`Tick activity #${id}`).closest("tr").getBoundingClientRect = () => ({ top, bottom }); };
      // Below the list until it stays in the window.
      bar().getBoundingClientRect = () => (stays() ? { top: 662, bottom: 768 } : { top: 1500, bottom: 1606 });
      const at = {}, by = async (name) => { did.scrolled.length = 0; await press(name); return [...did.scrolled]; };
      place(3, 300, 395); place(2, 640, 735); place(1, 90, 700);
      at.clear = await by("Tick activity #3"); at.later = await by("Tick activity #2");
      at.gone = [await by("Tick activity #3"), await by("Tick activity #2")];
      at.under = await by("Tick activity #2"); await by("Tick activity #2");
      at.tall = await by("Tick activity #1"); await by("Tick activity #1");
      place(1, 60, 700); at.cut = await by("Tick activity #1");
      return at;""")
    assert out["clear"] == [], out
    # The bar was up already: the rows stay where they are for the next click.
    assert out["later"] == [] and out["gone"] == [[], []], out
    assert out["under"] == [["by", 73]], out
    assert (out["tall"], out["cut"]) == ([["by", 9]], []), out


def test_what_the_bar_says_takes_the_focus_and_moves_no_row():
    """The bar is in sight where it is: a scroll to what it says would move every row. Once
    the rows are unticked it is not, so the focus goes back to the box pressed last."""
    out = drive(ACTIVITIES + """
      const bar = () => root.all((e) => e.className === "move-bar")[0];
      const at = { before: text(bar()), offered: offered("Move them") };
      did.scrolled.length = 0;
      await press("Tick activity #3"); await press("Tick activity #1"); at.ticked = text(bar());
      await type("ticked rows to", "8"); await press("Move them");
      await wrote("/activities/entity", { detail: "entity 8 was withdrawn" }, 409); at.refused = focus();
      await press("Untick them"); at.unticked = [focus(), offered("Move them")];
      at.scrolled = did.scrolled;
      return at;""")
    # There before a row is ticked, and there when none is ticked any more.
    assert "Move 0 ticked rows to" in out["before"] and out["offered"] is False, out
    assert "Move 2 ticked rows to" in out["ticked"], out
    assert out["refused"].startswith("Not moved. entity 8 was withdrawn"), out
    assert out["unticked"] == ["Tick activity #1", False] and out["scrolled"] == [], out


def test_a_row_somebody_else_voided_does_not_stop_the_others():
    """The refusal of a move over it offered nothing, and it stayed ticked: the same three rows
    were sent again, and refused again, until the page was opened afresh."""
    out = drive(ACTIVITIES + """
      const at = {}, sent_ = () => sent.filter((c) => c.path === "/activities/entity").at(-1).query;
      for (const id of [3, 2, 1]) await press(`Tick activity #${id}`);
      await type("ticked rows to", "8"); await press("Move them");
      at.held = ["Tick activity #2", "Tick every row on this page that is not voided"].map(offered);
      await wrote("/activities/entity", { detail: "voided activity: [2]", error: { context: {
        message: "voided activity: [2]", activity_ids: [2], voided: 1 } } }, 409);
      at.refused = focus(); at.left = text().match(/Move \\d ticked rows? to/)[0];
      at.ticked = [3, 2, 1].map((id) => named(`Tick activity #${id}`).checked);
      await press("Reload the list"); at.reloading = focus();
      await read("/activities", list([row(3), row(2, { voided_at: "2026-12-29T10:00:00+00:00" }), row(1)]));
      at.boxes = [3, 2, 1].map((id) => named(`Tick activity #${id}`)?.checked ?? null);
      await press("Move them"); at.sent = sent_().activity_ids;
      // A refusal names 50 rows at most: one it left out goes with the list that has it no more.
      await wrote("/activities/entity", { detail: "activity not found" }, 404);
      await press("Reload the list"); await read("/activities", list([row(3)]));
      at.erased = text().match(/Move \\d ticked rows? to/)[0];
      return at;""")
    # Nothing is ticked or unticked while a move is out: it would change what was sent.
    assert out["held"] == [False, False], out
    assert out["refused"].startswith("Not moved. voided activity: [2]"), out
    assert (out["left"], out["ticked"]) == ("Move 2 ticked rows to", [True, False, True]), out
    # Whatever is still there stays ticked, and the voided one can be ticked no more.
    assert out["reloading"].startswith("What belongs to the organisation itself"), out
    assert (out["boxes"], out["sent"]) == ([True, None, True], "3,1"), out
    assert out["erased"] == "Move 1 ticked row to", out


def test_a_place_withdrawn_meanwhile_is_not_offered_once_the_list_is_read_again():
    """The refusal of a move to it offered "Reload the list", which read the rows and not the
    entities: the same place stayed chosen, and the same move was refused again."""
    out = drive(ACTIVITIES + """
      const places = () => field("ticked row").options.map((o) => o.value).filter(Boolean);
      const at = {};
      await type("Belongs to", "7"); await press("Show these rows"); await read("/activities", list([row(1)]));
      await press("Tick activity #1"); await type("ticked row to", "8"); await press("Move them");
      await wrote("/activities/entity", { detail: "entity 8 was withdrawn", error: { context: {
        message: "entity 8 was withdrawn", entity_id: 8 } } }, 409);
      await press("Reload the list"); await read("/activities", list([row(1)]));
      // What was read stays up while it is asked for again: the filter is still Plant's.
      at.reading = [places(), field("Belongs to").value, text().includes("still being loaded")];
      const entities = list([entity(7, "Harbour JV"),
                             entity(8, "Plant", { withdrawn_at: "2026-12-29T10:00:00+00:00" })]);
      await read("/entities", entities);
      at.read = [places(), offered("Move them"), named("Tick activity #1").checked];
      await type("ticked row to", "7"); at.other = offered("Move them");
      return at;""")
    assert out["reading"] == [["7", "8"], "7", False], out
    assert (out["read"], out["other"]) == ([["7"], False, True], True), out


def test_a_row_that_is_there_already_is_not_moved_nor_said_to_be():
    """Of two rows, one of Plant's, "Moved 2 activities to Plant ... any that counted them is out
    of date" was said of both, and Plant was offered to rows that were all Plant's."""
    out = drive("""
      const at = {}, bar = () => text(root.all((e) => e.className === "move-bar")[0]);
      const places = () => field("ticked row").options.map((o) => o.value).filter(Boolean);
      await open("Activities");
      await read("/entities", list([entity(7, "Plant"), entity(8, "Depot")]));
      await read("/activities", list([row(4, { entity_id: 7 }), row(3, { entity_id: 7 }), row(2), row(1)]));
      at.none = places();
      await press("Tick activity #4"); at.plants = [places(), bar()];
      await press("Tick activity #3"); at.both = bar();
      await press("Tick activity #2"); at.mixed = places();
      await type("ticked rows to", "7"); at.told = [bar(), offered("Move them")];
      // The place chosen is no place once only its own rows are ticked, and is one again after.
      await press("Tick activity #2"); at.stay = offered("Move them");
      await press("Tick activity #2"); await press("Move them");
      at.sent = sent.at(-1).query;
      await wrote("/activities/entity", { updated: 1, note: "" }); at.said = focus();
      await read("/activities", list([row(4, { entity_id: 7 }), row(3, { entity_id: 7 }),
                                      row(2, { entity_id: 7 }), row(1)]));
      await press("Tick activity #1"); at.org = places();
      await press("Tick activity #2"); await press("Tick activity #3");
      await type("ticked rows to", "org"); await press("Move them");
      await wrote("/activities/entity", { updated: 2, note: "" }); at.two = focus();
      return at;""")
    assert (out["none"], out["mixed"]) == (["org", "7", "8"], ["org", "7", "8"]), out
    places, said = out["plants"]
    assert places == ["org", "8"] and "It belongs to Plant (entity #7) now." in said, out
    assert "They all belong to Plant (entity #7) now." in out["both"], out
    # Counted once the place is chosen: 1 of the 3 goes, and the other 2 are accounted for.
    assert out["told"][0].startswith("Move 1 ticked row to"), out
    assert "2 other ticked rows belong to Plant already." in out["told"][0], out
    assert (out["told"][1], out["stay"]) == (True, False), out
    assert out["sent"] == {"activity_ids": "2", "entity_id": "7"}, out
    assert out["said"].startswith("Moved 1 activity to Plant. A footprint already"), out
    # The organisation itself is a place like another: no move for its own rows.
    assert out["org"] == ["7", "8"], out
    assert out["two"].startswith("Moved 2 activities to the organisation itself."), out


LISTS = {"the filter": ("Activities", "Belongs to", ""),
         "moving rows": ("Activities", "ticked row", ""),
         "moving an entity's": ("Entities", "activities to", ""),
         "moving a meter": ("Entities", "Register it for", 'await press("Move meter P-1, #3");')}


@pytest.mark.parametrize("which", LISTS)
def test_a_list_of_entities_not_read_yet_says_so_and_one_that_failed_is_asked_for_again(which):
    """While they were read, and once the read had failed, the select listed "The organisation
    itself" and nothing else, as if there were no entity; a failed read could not be repeated."""
    page, label, first = LISTS[which]
    opened = {"Activities": """
      await open("Activities");
      await read("/activities", list([row(1)]));""", "Entities": ENTITY + """
      await press("Open Harbour JV, entity #7"); await reads();
      await type("Reason for withdrawing", "declared twice"); await withdraw();
      await wrote("/entities/7/withdraw", held, 409);
      await read("/entities/7/history", history({ still_attributed: { ...HELD, meters: 1, meter_records: [
        { id: 3, metering_point: "P-1", label: null, active_from: null, active_to: null }] } }));"""}[page]
    out = drive(opened + first + """
      const listed = () => field(LABEL).options.slice(1).map((o) => o.textContent + (o.disabled ? " -" : ""));
      const at = { reading: listed(), says: text() };
      await fail("/entities"); at.failed = listed(); at.said = text();
      await press("Ask again"); at.asked = [listed(), focus()];
      await read("/entities", list([entity(7, "Harbour JV"), entity(8, "Plant")])); at.read = listed();
      at.quiet = text();
      return at;""".replace("LABEL", repr(label)))
    itself = "The organisation itself"
    assert out["reading"] == [itself, "Loading your entities… -"], out
    assert "Your entities are still being loaded." in out["says"], out
    assert out["failed"] == [itself, "Your entities could not be loaded -"], out
    assert "Your entities could not be loaded: Failed to fetch" in out["said"], out
    assert out["asked"] == [out["reading"], "Your entities are still being loaded."], out
    assert out["read"][-1] == "Plant (#8)" and "Loading" not in str(out["read"]), out
    assert "Your entities" not in out["quiet"], out


def test_blanks_alone_are_no_filter():
    """They are not sent, and the list of every row was headed "Matching rows"."""
    out = drive(ACTIVITIES + """
      await type("Category", "  "); await press("Show these rows");
      const query = sent.at(-1).query;
      await read("/activities", list([row(1)])); const all = text();
      await type("Category", " gas "); await press("Show these rows"); const gas = sent.at(-1).query;
      await read("/activities", list([row(1)])); const some = text(), every = offered("Show every row");
      await type("Category", " "); await press("Show these rows"); await read("/activities", list([]));
      return { query, all, gas, some, every, none: text() };""")
    assert out["query"] == {"limit": "100", "offset": "0"}, out
    assert "Matching rows" not in out["all"] and "Show every row" not in out["all"], out
    # And with none listed there is none, not none that matches.
    assert "No activities yet." in out["none"] and "No row matches" not in out["none"], out
    assert out["gas"]["category"] == " gas " and out["every"] is True, out
    assert "Matching rows" in out["some"], out


def test_a_move_that_found_no_row_puts_no_footprint_out_of_date():
    out = drive(ENTITY + """
      await press("Open Harbour JV, entity #7"); await reads();
      await type("Reason for withdrawing", "declared twice"); await withdraw();
      await wrote("/entities/7/withdraw", held, 409); await reads();
      await type("activities to", "8"); await press("Move them");
      await wrote("/activities/entity", { updated: 0, note: "" });
      return focus();""")
    assert out == "Nothing was left to move to Plant.", out


def test_no_match_is_not_no_activities_and_neither_is_said_before_a_read():
    page = flat(source("components/Activities.tsx"))
    chain = re.search(r"\) : view === null \? \(.*?Loading….*?\) : view\.total_matched === 0 && "
                      r"filtered \? \( <p className=\"muted\">No row matches\..*?\) : "
                      r"view\.total_matched === 0 \? \( <p className=\"muted\">No activities yet\.",
                      page)
    assert chain, page
    props = {"settings": {**S, "apiKey": "k"}, "version": 0, "meError": None,
             "onRecheck": "<fn>", "onChanged": "<fn>", "go": "<fn>"}
    writer, reader = map(text, _render("components/Activities", [
        {**props, "access": a} for a in (WRITER, READER)]))
    # Looking is for every credential; a list not read yet is neither empty nor unmatched.
    for said in (writer, reader):
        assert "Show these rows" in said and "Loading…" in said, said
        assert "No row matches" not in said and "No activities" not in said, said
    # An entity whose name was not read is named by its id, never as none.
    whose = flat(definition(source("components/Activities.tsx"), "Whose"))
    assert ('a.entity_id === null ? "The organisation itself" : entityText(entities, a.entity_id)'
            ) in whose, whose

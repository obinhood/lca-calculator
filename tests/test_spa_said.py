"""After an action the focus is on the message that says what came of it.

The button that sent the action is gone, or disabled, by the time it is answered, and the
browser then puts the focus on the page itself: after a void `document.activeElement` was the
body, so a keyboard or a screen reader started again at the top of the page. The page scrolled
to its top as well, or not at all, and the message was half under the header that stays there.

These press the buttons of the real pages (tests/spa_drive.mjs) and read where the focus is.
"""
import re

import pytest

from tests.spa_source_util import source
from tests.test_spa_unknown_is_not_no import _node

# The parts of the two pages: whatever is said on them after an action is said by one.
PARTS = ["Activities", "ActivityMove", "ActivityVoid", "Entities", "EntityCorrect", "EntityDeclare",
         "EntityInTheWay", "EntityMove", "EntityView", "EntityWithdraw", "FinalForm", "HeldMeters",
         "HeldRemovals", "RefusalNotice", "Said", "WriteAccess"]


def drive(script):
    """What `script` returns, run on a page of the app (tests/spa_drive.mjs)."""
    return _node("spa_drive.mjs", {"script": script}, ["esbuild", "react", "react-dom"])


ACTIVITIES = """
  await open("Activities");
  await read("/entities", list([entity(7, "Plant"), entity(8, "Depot")]));
  await read("/activities", list([row(3), row(2), row(1)]));
  const voidIt = async (id) => {
    await press(`Void activity #${id}`); await type("Reason (required)", "typed twice");
    await press("Void this row…"); await press(`Yes, void #${id}`); };
  const voided = (id) => ({ voided: true, activity: row(id, { voided_at: "2026-12-29T10:00:00+00:00",
    void_reason: "typed twice", voided_actor: "org_key" }), runs_that_froze_it: [], note: "",
    findings_superseded: [] });
"""


def test_a_voided_or_moved_row_is_said_where_the_focus_is():
    out = drive(ACTIVITIES + """
      await voidIt(1);
      const sending = focus();
      did.focused.length = did.scrolled.length = 0;
      await wrote("/activities/1/void", voided(1));
      const first = { focus: focus(), ...structuredClone(did) };
      await read("/activities", list([row(3), row(2), voided(1).activity]));
      const kept = focus();
      // A second one, which says the same of another row, is said again.
      await voidIt(2); await wrote("/activities/2/void", voided(2));
      const second = focus();
      await read("/activities", list([row(3), voided(2).activity, voided(1).activity]));
      await press("Dismiss");
      const dismissed = focus();
      await press("Tick activity #3"); await type("ticked row to", "8");
      await press("Move 1 ticked row");
      await wrote("/activities/entity", { updated: 1, note: "" });
      return { sending, first, kept, second, dismissed, moved: focus() };""")
    assert out["sending"] == "the page"                 # what the defect left it at
    first = out["first"]
    assert first["focus"].startswith("Voided activity #1 "), first
    # Read out once: it takes the focus once, and nothing else does.
    (said, still), = first["focused"]
    assert said == first["focus"] and still is True, first
    # Scrolled only as far as it takes, and clear of the header (81 px in this document).
    assert [s[1:] for s in first["scrolled"]] == [["nearest", "93px"]], first
    assert out["kept"] == first["focus"] and out["second"].startswith("Voided activity #2 "), out
    assert out["dismissed"] == "Your activities" and out["moved"].startswith("Moved 1 "), out


def test_a_refusal_is_said_where_the_focus_is_and_a_closed_form_gives_it_back():
    out = drive(ACTIVITIES + """
      const at = {};
      await press("Void activity #1"); await press("Cancel"); at.cancel = focus();
      await press("Void activity #1"); await type("Reason (required)", "typo");
      await press("Void this row…"); at.asked = focus();
      await press("Keep it"); at.kept = document.activeElement.localName;
      await press("Void this row…"); await press("Yes, void #1");
      await wrote("/activities/1/void", { detail: "activity 1 was voided" }, 409); at.refused = focus();
      await press("Void this row…"); await press("Yes, void #1");
      await fail("/activities/1/void", "POST"); at.silent = focus();
      did.scrolled.length = 0;
      await press("Reload the list"); at.reloaded = [focus(), did.scrolled.length];
      await read("/activities", list([row(3), row(2), row(1)]));
      await type("Category", "gas"); await press("Show these rows"); at.shown = focus();
      await read("/activities", list([])); await press("Show every row"); at.every = focus();
      await fail("/activities"); await press("Try again"); at.again = focus();
      await read("/activities", list([row(3), row(2), row(1)]));
      await voidIt(2); await wrote("/activities/2/void", { detail: "needs a write scope" }, 403);
      at.readOnly = focus();
      return at;""")
    assert out["cancel"] == "Void activity #1", out
    assert out["asked"] == "Keep it" and out["kept"] == "textarea", out
    assert out["refused"].startswith("Not voided. activity 1 was voided"), out
    assert out["silent"].startswith("No answer from the server"), out
    # The row is still there and its list is not left for the top of the page.
    assert out["reloaded"] == ["Void activity #1", 0], out
    assert (out["shown"], out["every"], out["again"]) == ("Show these rows", *["Your activities"] * 2), out
    assert out["readOnly"].startswith("This credential is read-only."), out


def test_an_answer_that_comes_after_the_page_was_left_moves_nothing():
    assert drive(ACTIVITIES + """
      await voidIt(1); await open(null);
      did.focused.length = did.scrolled.length = 0;
      await wrote("/activities/1/void", voided(1));
      return { focus: focus(), ...did };""") == {"focus": "the page", "focused": [], "scrolled": []}


ENTITY = """
  const jv = entity(7, "Harbour JV"), plant = entity(8, "Plant");
  const history = (o) => ({ entity: jv, as_declared: jv, corrections: [], withdrawal: null, ...o });
  const HELD = { activities: 2, removals: 1, meters: 0, meter_records: [], removal_records: [
    { id: 11, entity_id: 7, record_kind: "removal", reverses_record_id: null, method: "dac",
      removal_category: "technological", quantity_tco2e: 10, as_of_date: "2025-01-01" }] };
  const held = { detail: "entity 7 was not withdrawn: move first", error: { context: {
    entity_id: 7, activity_ids: [1, 2], activities: 2, removal_ids: [11], removals: 1 } } };
  const withdraw = async () => {
    await press("Withdraw this entity…"); await press("Yes, withdraw it"); };
  /** Whatever asked for the history or the entities is answered, once each. */
  const reads = async (still_attributed = HELD) => {
    for (const c of [...waiting("/entities/7/history"), ...waiting("/entities")])
      if (c.open) await read(c.path, c.path === "/entities" ? list([jv, plant]) : history({ still_attributed })); };
  await open("Entities"); await reads();
"""


def test_the_entity_page_says_what_each_action_did_where_the_focus_is():
    out = drive(ENTITY + """
      const at = {};
      await press("Declare an entity"); await type("Name", "Depot"); await type("Category", "subsidiary");
      await press("Declare entity"); await wrote("/entities", { detail: "name in use" }, 409);
      at.notDeclared = focus();
      await press("Declare entity");
      await wrote("/entities", { id: 9, name: "Depot", note: "" }); at.declared = focus(); await reads();
      await press("Open Harbour JV, entity #7"); await reads();
      await type("Name", "Harbour"); await type("Reason for the correction", "typo");
      await press("Correct entity"); await wrote("/entities/7/correct", { detail: "no" }, 409);
      at.notCorrected = focus();
      await press("Reload the entity"); at.reloaded = focus(); await reads();
      await type("Name", "Harbour"); await type("Reason for the correction", "typo");
      await press("Correct entity");
      await wrote("/entities/7/correct", { entity: jv, boundary_changed: false, note: "" });
      at.corrected = focus(); await reads();
      await press("Dismiss"); at.dismissed = focus();
      await type("Reason for withdrawing", "declared twice"); await press("Withdraw this entity…");
      await press("Keep it"); at.kept = document.activeElement.localName;
      await withdraw(); await wrote("/entities/7/withdraw", held, 409); await reads(); at.held = focus();
      await type("activities to", "8"); await press("Move them");
      await wrote("/activities/entity", { detail: "entity 8 was withdrawn" }, 409); at.notMoved = focus();
      // The newer refusal is the one that is said, though the list under it is read again.
      await withdraw(); await wrote("/entities/7/withdraw", held, 409); await reads(); at.heldAgain = focus();
      await press("Void removal record #11"); await press("Cancel"); at.cancel = focus();
      await press("Void removal record #11"); await type("Reason (required)", "typo");
      await press("Void this record…"); await press("Yes, void #11"); did.focused.length = 0;
      await wrote("/removals/11/void", { removal: { id: 11 }, runs_that_froze_it: [] });
      await reads({ ...HELD, removals: 0, removal_records: [] });
      at.voided = focus(); at.once = did.focused.length;
      return at;""")
    assert out["notDeclared"].startswith("Not declared. name in use"), out
    assert out["declared"].startswith("Declared Depot."), out
    assert out["notCorrected"].startswith("Not corrected. no"), out
    assert out["corrected"].startswith("Corrected Harbour JV."), out
    assert (out["reloaded"], out["dismissed"], out["kept"]) == (*["Harbour JV"] * 2, "textarea"), out
    for at in ("held", "heldAgain"):
        assert out[at].startswith("Not withdrawn. entity 7 was not withdrawn"), (at, out)
    assert out["notMoved"].startswith("Not moved. entity 8 was withdrawn"), out
    assert out["cancel"] == "Void removal record #11", out
    assert (out["voided"], out["once"]) == (
        "Voided removal record #11. No run includes it.", 1), out


@pytest.mark.parametrize("part", PARTS)
def test_what_takes_the_focus_is_no_live_region_as_well(part):
    """One of those is read out when its text changes, and the focus reads it out again."""
    assert not re.search(r'role="(status|alert|log)"|aria-live', source(f"components/{part}.tsx"))

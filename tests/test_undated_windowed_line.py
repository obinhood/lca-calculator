"""An activity whose own date cannot be read, priced by its consumption window, says so.

Such a row is right to count: its window says when the power was used. But its date is the
field a reader checks the bill by, and only the answer to the upload ever said it was not
read. Measured on 59c95f48: 100 kWh dated "31/13/2025" for June 2025 is stored with the date
"", counted in FY2025 at 100 x 0.17 = 17.00 kg, and the run, its lineage and its evidence
pack showed `"date": ""` beside a figure and no word about it.

The note is derived where the line is read, from the date stored and the basis the run froze
(`pricing_date`), so a run already filed shows it too: nothing frozen is written, and the
pack prints it in section 4, which describes the records as they stand and is outside
content_hash.
"""
import json
import re

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.models import ActivityRecord, EmissionLineItem
from app.services import dates
from tests.spa_source_util import flat, source
from tests.test_window_decides_pricing_date import _tenant, env  # noqa: F401  (fixture)

UNREAD = "31/13/2025,electricity,,June power,100,kWh,GB,2025-06-01,2025-06-30\n"
READ = "2025-08-05,electricity,,July power,100,kWh,GB,2025-07-01,2025-07-31\n"
NOTE = ("the activity's own date is missing or cannot be read: it is counted and priced by "
        "its consumption window, at 2025-06-01")


def _pack(c, hdr, run_id):
    r = c.get("/assurance/evidence_pack", headers=hdr, params={"run_id": run_id})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("period", [("2025-01-01", "2025-12-31"), None])
def test_the_lineage_the_summary_and_the_pack_say_the_date_was_not_read(env, period):
    """Two rows of 100 kWh at 0.17: 34.00 kg, as before. Only the first row's lines, one for
    each Scope 2 method, carry the note."""
    hdr, s, lines = _tenant(env, UNREAD + READ, period=period)
    assert s["total_co2e"] == pytest.approx(34.0)
    first = min(li["activity"]["id"] for li in lines)
    said = [(li["activity"]["id"] - first, li["method"], li["activity"].get("date_note"))
            for li in lines]
    assert sorted(said, key=str) == sorted([
        (0, "location", NOTE), (0, "market", NOTE), (1, "location", None),
        (1, "market", None)], key=str)
    assert "date_note" not in lines[-1]["activity"]
    summary = env.get("/results/summary", headers=hdr,
                      params={"run_id": s["run"]["id"]}).json()
    assert summary["coverage"]["warning"] == (
        "1 activity has a missing or unreadable date and is counted and priced by its "
        "consumption window. The run's lineage says which "
        f"(GET /runs/{s['run']['id']}/lineage, date_note).")
    records = [li["source_record"] for li in
               _pack(env, hdr, s["run"]["id"])["sections"]["4_transaction_detail"]["lines"]]
    assert sorted(r.get("date_note") or "" for r in records) == ["", "", NOTE, NOTE]


def test_a_filed_reports_export_says_how_many_and_the_call_it_prints_says_which(env):
    """The warning is printed in every export built on the summary, and it listed the ids of
    the activities there: a published SECR report read "...consumption window: 1, 3.". An id
    is this platform's own and tells the report's reader nothing. The count stays, and the
    call beside it, followed as printed, names the two of the three."""
    hdr, s, lines = _tenant(env, UNREAD + READ + UNREAD.replace("June", "Later"))
    run, ids = s["run"]["id"], sorted({li["activity"]["id"] for li in lines})
    told = ("2 activities have a missing or unreadable date and are counted and priced by "
            "their consumption window. The run's lineage says which "
            f"(GET /runs/{run}/lineage, date_note).")
    for key in ("cdp", "esrs_e1", "gri", "issb_s2", "sb253", "secr"):
        for path, params in ((f"/reports/{key}", {}), (f"/export/{key}", {"format": "csv"})):
            r = env.get(path, headers=hdr, params={"run_id": run, "year": 2025, **params})
            assert r.status_code == 200 and told in r.text, (path, r.text[:400])
    [call] = re.findall(r"GET (/runs/\d+/lineage)", told)
    named = {li["activity"]["id"] for li in env.get(call, headers=hdr).json()["line_items"]
             if "date_note" in li["activity"]}
    assert named == {ids[0], ids[2]}


def test_the_lineage_page_says_the_date_was_not_read():
    """The page printed "100 kWh ()" for such a line and dropped the note the API had put
    beside it. So too the note on a line whose stored details cannot be read
    (tests/test_frozen.py), whose trace opened on "{}"."""
    page = flat(source("components/Lineage.tsx"))
    shown = page[page.index("{li.activity.quantity} {li.activity.unit}"):page.index(
        "<td>{li.scope}</td>")]
    assert '({li.activity.date || "no readable date"})' in shown, shown
    assert '{li.activity.date_note && <div className="warn">{li.activity.date_note}</div>}' in shown
    assert '{li.detail_note && <div className="warn">{li.detail_note}</div>}' in shown


def test_the_assuror_reads_it_in_the_engagements_lineage(env):
    hdr, s, _ = _tenant(env, UNREAD + READ)
    r = env.post("/assurance/engagements", headers=hdr, params={
        "run_id": s["run"]["id"], "standard": "ISAE_3410", "level": "limited"})
    assert r.status_code == 200, r.text
    lines = env.get(f"/assurance/engagements/{r.json()['id']}/lineage",
                    headers=hdr).json()["line_items"]
    assert sorted(li["activity"].get("date_note") or "" for li in lines) == ["", "", NOTE, NOTE]


def test_the_note_moves_no_figure_and_no_content_hash(env, monkeypatch):
    """The same run read with the note and without it: one content_hash. No record changed
    between the two, and current_state_hash moved all the same, since section 4 describes the
    line in more words. The pack told an assuror that a move means a record moved."""
    hdr, s, _ = _tenant(env, UNREAD)
    run = s["run"]["id"]
    noted = _pack(env, hdr, run)
    monkeypatch.setattr(dates, "unread_date_note", lambda *a: None)
    bare = _pack(env, hdr, run)
    assert "date_note" in str(noted) and "date_note" not in str(bare)
    assert noted["pack"]["content_hash"] == bare["pack"]["content_hash"]
    assert noted["pack"]["pack_version"] == bare["pack"]["pack_version"] == "evp-v13"
    assert noted["pack"]["current_state_hash"] != bare["pack"]["current_state_hash"]
    assert ("It also moves when a later version of this platform describes the same records "
            "differently") in noted["pack"]["hash_note"]


def test_a_prorated_bill_across_the_periods_edge_is_noted_at_the_start_of_its_share(env):
    """17 December 2024 to 15 January 2025 is 30 days, 15 of them in the period: 100 kWh x
    15/30 x 0.17 = 8.50 kg. Its share is priced at its first day in the period, 1 January,
    under a basis of its own (`consumption_window_overlap_start`)."""
    hdr, s, lines = _tenant(env, UNREAD.replace("2025-06-01", "2024-12-17").replace(
        "2025-06-30", "2025-01-15"))
    assert s["total_co2e"] == pytest.approx(8.5)
    assert {li["detail"]["pricing_date"]["basis"] for li in lines} == {
        "consumption_window_overlap_start"}
    assert [li["activity"].get("date_note") for li in lines] == [
        NOTE.replace("2025-06-01", "2025-01-01")] * 2
    said = env.get("/results/summary", headers=hdr,
                   params={"run_id": s["run"]["id"]}).json()["coverage"]["warning"]
    assert said.startswith("1 activity has a missing or unreadable date"), said


@pytest.mark.parametrize("stored", ["2025-06-01", ["2025-06-01"], None, {}, {"basis": None}])
def test_a_line_that_does_not_say_what_priced_it_gets_no_note_and_is_still_read(env, stored):
    """Details from before the basis was frozen, or edited by hand: what priced the line is not
    known, so nothing is said of it, and the lineage, the summary and the pack answer."""
    hdr, s, lines = _tenant(env, UNREAD)
    run = s["run"]["id"]
    db = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    for li in lines:
        db.query(EmissionLineItem).filter(EmissionLineItem.id == li["id"]).update(
            {"details": json.dumps({**li["detail"], "pricing_date": stored})})
    db.commit()
    quiet = TestClient(main_mod.app, raise_server_exceptions=False)
    for path in (f"/runs/{run}/lineage", "/results/summary", "/assurance/evidence_pack"):
        r = quiet.get(path, headers=hdr, params={"run_id": run})
        assert r.status_code == 200, (path, r.text)
        assert "the activity's own date is missing" not in r.text, path
        assert "missing or unreadable date" not in r.text, path


def test_a_stored_date_that_is_not_a_date_is_noted_and_a_priced_by_date_line_is_not(env):
    """A row stored before dates were normalised holds its text. A row with neither a date
    nor a window is priced with no date at all in a run with no period: not this note."""
    hdr, s, lines = _tenant(env, READ + ",electricity,,bare,100,kWh,GB,,\n", period=None)
    assert [li["activity"].get("date_note") for li in lines] == [None] * 4
    db = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    db.query(ActivityRecord).filter(ActivityRecord.description == "July power").update(
        {"date": "summer"})
    db.commit()
    again = env.get(f"/runs/{s['run']['id']}/lineage", headers=hdr).json()["line_items"]
    assert [li["activity"].get("date_note") for li in again] == [
        NOTE.replace("2025-06-01", "2025-07-01")] * 2 + [None] * 2

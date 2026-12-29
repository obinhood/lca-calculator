"""What each reader of the inventory as it stands makes of a voided activity: nothing.

services/activity_void.live() is the one predicate. Before it each of these went on
reading the row: the review queue offered it for a decision, a bulk declaration counted it
as updated, the mapping pass bound it, an open finding on it blocked every later run, and
`largest_unmapped` told the preparer to go and map it. Where a request NAMES a voided row
it is refused (409) and nothing is updated; where one selects in bulk, the row is passed
over. Every case holds a live row beside the voided one, handled as before.

A filed run's readers, the lists and the erasures are in tests/test_activity_void.py.
"""
import json

import pytest

from tests.report_gates_util import ELEC_KG_PER_KWH, api, seeded  # noqa: F401  (fixtures)
from tests.test_activity_void import said, uploaded, void
from tests.test_pact import _doc

ELEC = ("2025-02-15", "electricity", "", "HQ February", 1000, "kWh", "GB")
ELEC_2 = ("2025-03-15", "electricity", "", "HQ March", 2000, "kWh", "GB")
STEEL = ("2025-02-15", "unobtainium", "", "castings", 500, "kg", "GB")       # no factor
STEEL_2 = ("2025-03-15", "unobtainium", "", "forgings", 70, "kg", "GB")
CHAIN = [{"from_scheme": "UNSPSC", "from_code": "15111501", "to_scheme": "ISIC"}]

def updated(r):
    """The count a declaration answers with, under either of its two names."""
    return r.get("activities_updated", r.get("updated"))


# How each declaration names its rows by id, and in bulk by a category: (path, its own
# query, body, the column it writes).
DECLARATIONS = {
    "scope": ("/activities/scope", {"scope": "3"}, None, "scope"),
    "coverage_window": ("/activities/coverage_window",
                        {"coverage_start": "2025-02-01", "coverage_end": "2025-02-28"}, None,
                        "coverage_start"),
    "crosswalk_chain": ("/activities/crosswalk_chain", {}, CHAIN, "crosswalk_chain"),
    "series_key": ("/activities/series_key", {"series_key": "meter-1"}, None, "series_key"),
    "entity": ("/activities/entity", {}, None, "entity_id"),
    "ghgp_category": ("/activities/ghgp-categories", {"ghgp_category": 1}, None,
                      "ghgp_category"),
}
BY_ID = ("scope", "coverage_window", "crosswalk_chain", "series_key")


def stored(api, *ids):
    from app.models import ActivityRecord
    with api.Session() as db:
        rows = [db.get(ActivityRecord, i) for i in ids]
        return [{c.name: getattr(a, c.name) for c in ActivityRecord.__table__.columns}
                for a in rows]


# --- declarations ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", BY_ID)
def test_a_declaration_naming_a_voided_row_updates_nothing(api, kind):
    o = api.org("Named")
    voided, kept = uploaded(o, ELEC, ELEC_2)
    void(o, voided)
    before = stored(api, voided, kept)
    path, query, body, column = DECLARATIONS[kind]
    r = o.post(path, body, activity_ids=f"{kept},{voided}", **query)
    assert r.status_code == 409, r.text[:300]
    assert f"voided activity: [{voided}]" in said(r) and "nothing was updated" in said(r)
    assert r.json()["error"]["context"]["activity_ids"] == [voided]
    assert stored(api, voided, kept) == before
    # The control: the live row alone is declared.
    assert updated(o.ok(o.post(path, body, activity_ids=str(kept), **query))) == 1
    assert stored(api, kept)[0][column] not in (None, before[1][column])


@pytest.mark.parametrize("kind", sorted(DECLARATIONS))
def test_a_bulk_declaration_passes_over_a_voided_row(api, kind):
    o = api.org("Bulk")
    voided, kept = uploaded(o, ELEC, ELEC_2)
    void(o, voided)
    before = stored(api, voided, kept)
    path, query, body, column = DECLARATIONS[kind]
    if kind == "entity":
        query = {"entity_id": o.ok(o.post("/entities", name="Plant",
                                            accounting_category="subsidiary"))["id"]}
    out = o.ok(o.post(path, body, category="electricity", **query))
    assert updated(out) == 1, out
    after = stored(api, voided, kept)
    assert after[0] == before[0]
    assert after[1][column] not in (None, before[1][column])


# --- the mapping queue and the passes ---------------------------------------------------------

def _factor(api, category, value, geography="GB"):
    api.load_factors("category,subcategory,unit,value,geography,year,gwp_set\n"
                     f"{category},,kg,{value},{geography},2024,AR6\n")


def test_the_review_queue_does_not_offer_a_voided_row_nor_take_a_decision_on_it(api):
    """A GB-only factor for a row in FR is proposed for review (category only)."""
    o = api.org("Queue")
    _factor(api, "castings", 2.0)
    fr = ("2025-02-15", "castings", "", "Paris", 100, "kg", "FR")
    voided, kept = uploaded(o, fr, ("2025-03-15", "castings", "", "Lyon", 10, "kg", "FR"))

    def queue():
        return {a["activity_id"]: a for a in o.ok(o.get("/mappings/review"))["activities"]}
    offered = queue()
    assert set(offered) == {voided, kept}
    factor = offered[voided]["suggested_factor"]["id"]
    void(o, voided)
    assert set(queue()) == {kept}
    before = stored(api, voided)
    for r in (o.post(f"/mappings/{voided}/approve"),
              o.post(f"/mappings/{voided}/override", factor_id=factor)):
        assert r.status_code == 409 and f"voided activity: [{voided}]" in said(r), r.text[:300]
    assert stored(api, voided) == before
    # Its journal is still read: nothing recorded about the row is hidden.
    assert o.get("/mappings/audit", activity_id=voided).status_code == 200
    assert o.post(f"/mappings/{kept}/approve").status_code == 200


def test_the_automatic_pass_leaves_a_voided_row_as_it_was(api):
    """Both rows had no factor; one is then loaded, and the next upload's pass maps every
    pending row but the voided one. 500 kg voided, 70 kg x 2.0 = 140 kg counted."""
    o = api.org("Pass")
    voided, kept = uploaded(o, STEEL, STEEL_2)
    void(o, voided)
    before = stored(api, voided)
    _factor(api, "unobtainium", 2.0)
    body = o.upload([ELEC], name="later.csv")                  # its pass looks at every row
    assert stored(api, voided) == before
    # Nor is it reported, upload after upload, as a row the pass left to another writer.
    assert not any("mapping pass" in i for i in body["issues"]), body["issues"]
    assert stored(api, kept)[0]["factor_id"] is not None
    s = o.ok(o.get("/results/summary", run_id=o.run()))
    assert s["total_co2e"] == pytest.approx(70 * 2.0 + 1000 * ELEC_KG_PER_KWH)


def _pact(o, *rows):
    """Two lines bound to one supplier footprint: (footprint, factor id, activity ids)."""
    doc = _doc()
    held = o.ok(o.post("/pact/footprints/import", doc))
    fid = o.ok(o.post(f"/pact/footprints/{held['id']}/materialise"))["factor_id"]
    return held, fid, uploaded(o, *rows)


PP = ("2026-06-15", "resin", "", "PP one", 100, "kg", "DE")
PP_2 = ("2026-07-15", "resin", "", "PP two", 200, "kg", "DE")


def test_a_supplier_factor_is_not_bound_to_a_voided_row(api):
    o = api.org("Bind")
    _, fid, (voided, kept) = _pact(o, PP, PP_2)
    void(o, voided)
    before = stored(api, voided, kept)
    r = o.post(f"/pact/factors/{fid}/bind", activity_ids=f"{voided},{kept}")
    assert r.status_code == 409 and f"voided activity: [{voided}]" in said(r), r.text[:300]
    assert stored(api, voided, kept) == before
    assert o.ok(o.post(f"/pact/factors/{fid}/bind", activity_ids=str(kept)))["bound"] == 1


def test_a_withdrawn_footprint_releases_its_live_lines_and_leaves_a_voided_one(api):
    """A release puts a line back in the review queue and journals it. A voided line is in
    neither the queue nor a run: it keeps the binding a filed run may have priced it by."""
    o = api.org("Withdrawn")
    held, fid, (voided, kept) = _pact(o, PP, PP_2)
    o.ok(o.post(f"/pact/factors/{fid}/bind", activity_ids=f"{voided},{kept}"))
    void(o, voided)
    before = stored(api, voided)
    out = o.ok(o.post("/pact/footprints/import", _doc(
        id="3893bb5d-da16-4dc1-9185-11d97476c255", precedingPfIds=[held["pf_id"]],
        pcf={"pcfExcludingBiogenicUptake": "38.0", "fossilGhgEmissions": "37.2"})))
    assert out["bindings_released"] == 1, out
    assert stored(api, voided) == before and before[0]["factor_id"] == fid
    assert stored(api, kept)[0]["factor_id"] != fid


def test_a_line_outside_its_footprints_validity_is_released_before_a_run_unless_voided(api):
    o = api.org("Expired")
    _, fid, (voided, kept) = _pact(o, PP, PP_2)
    o.ok(o.post(f"/pact/factors/{fid}/bind", activity_ids=f"{voided},{kept}"))
    # A window past the footprint's validity, declared after both were bound.
    o.ok(o.post("/activities/coverage_window", activity_ids=f"{voided},{kept}",
                coverage_start="2034-01-01", coverage_end="2034-12-31"))
    void(o, voided)
    before = stored(api, voided)
    o.run()
    assert stored(api, voided) == before and before[0]["factor_id"] == fid
    assert stored(api, kept)[0]["factor_id"] != fid


# --- the screens ----------------------------------------------------------------------------------

def _findings(o, **q):
    return {f["id"]: f for f in o.ok(o.get("/activities/findings", **q))["findings"]}


def test_an_open_finding_on_a_voided_row_blocks_no_run_and_stays_on_record(api):
    """-5,000 kWh is a blocking finding, and the run over it says so until the row is
    voided: with nobody screening again in between, the next run is not blocked. The
    finding is kept, superseded (ISAE 3410 para 69)."""
    o = api.org("Finding")
    negative = ("2025-04-15", "electricity", "", "credit note", -5000, "kWh", "GB")
    voided, _ = uploaded(o, negative, ELEC)
    o.ok(o.post("/activities/screen"))
    (fid,) = [i for i, f in _findings(o, severity="blocking").items() if f["status"] == "open"]

    def blocked(run):
        sections = o.ok(o.get("/assurance/evidence_pack", run_id=run))["sections"]
        return sections["11_screening_register"]["statement"]["open_blocking"]
    assert blocked(o.run()) == 1
    assert void(o, voided)["findings_superseded"] == [fid]
    assert blocked(o.run()) == 0
    kept = _findings(o)[fid]
    assert (kept["status"], kept["check_code"]) == ("superseded", "non_physical_quantity")
    assert o.ok(o.get("/activities/findings"))["summary"]["findings_total"] == 0
    # A screen after it agrees: it reads the live rows, and finds the defect gone.
    again = o.ok(o.post("/activities/screen"))
    assert again["activities_screened"] == 1 and again["findings_superseded"] == 0, again


def test_three_copies_of_a_bill_are_still_a_duplicate_until_two_are_voided(api):
    """Three copies of 1,000 kWh: every copy but one is overstated, 2 x 169.972 kg. With
    one voided it is 1 x 169.972; with two, the bill is counted once and there is nothing
    left to find."""
    o = api.org("Copies")
    one, two, _ = uploaded(o, ELEC, ELEC, ELEC)
    o.ok(o.post("/activities/screen"))
    ((fid, f),) = [(i, f) for i, f in _findings(o).items()
                   if f["check_code"] == "duplicate_row"]
    assert f["estimated_effect_kg"] == pytest.approx(2 * 169.972)
    assert void(o, one)["findings_superseded"] == []
    f = _findings(o)[fid]
    assert f["status"] == "open" and f["estimated_effect_kg"] == pytest.approx(169.972)
    assert void(o, two)["findings_superseded"] == [fid]
    assert _findings(o)[fid]["status"] == "superseded"


def test_the_screens_and_their_materiality_are_of_the_live_rows(api):
    """5% of the live 2,000 kWh (339.944 kg) is 16.9972 kg; with the voided 100,000 kWh
    counted it was 866.8572, so a misstatement fifty times material read as trivial."""
    o = api.org("Materiality")
    voided, kept = uploaded(o, ("2025-02-15", "electricity", "", "typo", 100000, "kWh", "GB"),
                            ELEC_2)
    o.ok(o.post("/activities/series_key", series_key="m1", activity_ids=f"{voided},{kept}"))
    void(o, voided)
    out = o.ok(o.post("/activities/screen"))
    assert out["activities_screened"] == 1, out
    ledger = o.ok(o.get("/activities/findings"))["summary"]["misstatement_ledger"]
    assert ledger["materiality_kg"] == pytest.approx(0.05 * 2000 * ELEC_KG_PER_KWH)
    assert ledger["materiality_kg"] == pytest.approx(16.9972)
    # The run after it is of the data that screen read, so its register describes it.
    p = o.ok(o.get("/assurance/evidence_pack", run_id=o.run()))
    statement = p["sections"]["11_screening_register"]["statement"]
    assert statement["screened_against_run_data"] is True, statement
    assert (statement["activities_screened"], statement["activities_at_freeze"]) == (1, 1)
    series = o.ok(o.get("/activities/series"))
    assert (series["activities_total"], series["activities_enrolled"]) == (1, 1)


# --- what the summary and the pack say is there now -----------------------------------------------

def test_the_summary_asks_nobody_to_map_a_voided_row(api):
    o = api.org("Coverage")
    voided, kept, _ = uploaded(o, STEEL, STEEL_2, ELEC)
    run = o.run()

    def coverage(run_id):
        return o.ok(o.get("/results/summary", run_id=run_id))["coverage"]
    was = coverage(run)
    assert [a["quantity"] for a in was["largest_unmapped"]] == [500, 70], was
    assert was["activities_unmapped_now"] == 2 and "unobtainium" in json.dumps(was)
    void(o, voided)
    after = coverage(run)
    assert [a["quantity"] for a in after["largest_unmapped"]] == [70], after
    assert after["activities_unmapped_now"] == 1
    assert after["unmapped_by_category"] in ({"unobtainium": 1},
                                             [{"category": "unobtainium", "count": 1}]), after
    c = coverage(o.run())
    assert (c["activities_total"], c["activities_calculated"]) == (2, 1), c


def test_the_live_attribution_counts_the_decisions_the_inventory_rests_on(api):
    """Two declared scopes and two bindings by hand, one of each on a voided row. The
    pack's current state counts the live one; the run that froze both still counts both."""
    o = api.org("Attribution")
    voided, kept = uploaded(o, ELEC, ELEC_2)
    factor = stored(api, kept)[0]["factor_id"]
    for aid in (voided, kept):
        o.ok(o.post(f"/mappings/{aid}/override", factor_id=factor))
    o.ok(o.post("/activities/scope", activity_ids=f"{voided},{kept}", scope="2"))
    run = o.run()

    def counts():
        p = o.ok(o.get("/assurance/evidence_pack", run_id=run))

        def of(block):
            r = {x["record"]: x for x in block["by_record"]}
            return r["binding_decision"]["judgements"], r["activity_scope"]["judgements"]
        return (of(p["judgement_attribution"]),
                of(p["current_state"]["judgement_attribution"]),
                p["current_state"]["journal_coverage"]["bound_activities"])
    assert counts() == ((2, 2), (2, 2), 2)
    void(o, voided)
    assert counts() == ((2, 2), (1, 1), 1)


def test_the_sample_loader_enrols_no_voided_row(api):
    from app.models import ActivityRecord
    from app.services.demo_sample import SAMPLE_UPLOAD_HASH
    from app.services.demo_seed import seed_series_keys
    o = api.org("Sample")
    o.ok(o.post("/demo/seed"))
    with api.Session() as db:
        rows = db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == o.id,
            ActivityRecord.upload_hash == SAMPLE_UPLOAD_HASH,
            ActivityRecord.series_key.isnot(None)).order_by(ActivityRecord.id).all()
        voided, kept = rows[0].id, rows[1].id
        rows[0].series_key = rows[1].series_key = None      # as an earlier build left them
        db.commit()
    void(o, voided)
    with api.Session() as db:
        assert seed_series_keys(db, o.id) == {"activities_enrolled": 1}
    assert stored(api, voided)[0]["series_key"] is None
    assert stored(api, kept)[0]["series_key"] is not None

"""The shared parsers for frozen run state.

Every renderer reads JSON blobs the engine froze onto a run. Parsing them bare
meant one malformed row raised and took down every report for that organisation.
These parse defensively — and `corrupt_details` is the counterpart that keeps the
softness honest.
"""
import io

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from app import main as main_mod
from app.models import (
    ActivityRecord, CalculationRun, EmissionFactor, EmissionLineItem, Organisation,
)
from app.services.calc import compute_co2e
from app.services.frozen import (
    corrupt_details, parse_detail, parse_optional,
)
from tests.spa_source_util import flat, source
from tests.test_window_decides_pricing_date import _tenant, env  # noqa: F401  (fixture)


@pytest.mark.parametrize("raw", [
    None, "", "{not json", "[]", "null", "7", '"a string"', 7, [], object(),
])
def test_parse_detail_always_returns_a_dict(raw):
    assert parse_detail(raw) == {}


def test_parse_detail_returns_a_real_object():
    assert parse_detail('{"factor_id": 7}') == {"factor_id": 7}


@pytest.mark.parametrize("raw", [None, "", "{not json", "[]", "null"])
def test_parse_optional_returns_none_for_absent_or_unusable(raw):
    assert parse_optional(raw) is None


def test_parse_optional_distinguishes_absent_from_empty():
    """None means 'not present'; {} means 'present and empty'. Callers test both."""
    assert parse_optional(None) is None
    assert parse_optional("{}") == {}


def test_corrupt_details_counts_and_names_the_bad_lines(db):
    org = Organisation(name="FrozenOrg")
    db.add(org); db.commit(); db.refresh(org)
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh",
                       gwp_set="AR6", value=0.2)
    db.add(f); db.commit(); db.refresh(f)
    for i in range(4):
        db.add(ActivityRecord(organisation_id=org.id, date="2024-06-01",
                              category="electricity", subcategory="", description="",
                              quantity=100.0 + i, unit="kWh", geo="GB",
                              factor_id=f.id, mapping_basis="exact"))
    db.commit()
    run = compute_co2e(db, org.id)

    assert corrupt_details(db, run.id)["clean"] is True

    lines = db.query(EmissionLineItem).filter(
        EmissionLineItem.run_id == run.id).order_by(EmissionLineItem.id).all()
    lines[0].details = "{broken"
    db.commit()

    out = corrupt_details(db, run.id)
    assert out["clean"] is False
    assert out["lines_unreadable"] == 1
    assert out["line_ids"] == [lines[0].id]
    assert out["lines_total"] == len(lines)
    assert "factor lineage" in out["note"]


ONE_LINE = "2025-07-15,electricity,,July power,100,kWh,GB,,\n"


@pytest.mark.parametrize("stored", ["{broken", "", "[]", "null", None])
def test_one_line_whose_details_cannot_be_read_leaves_the_lineage_readable(env, stored):
    """Both lineages, the run's and the engagement's an assuror drills into, answered 500 for
    every line of a run when the details of one were not JSON. 100 kWh at 0.17 on two rows is
    17.00 kg a line, and the broken line keeps its own, which is stored apart. Where nothing is
    stored there is nothing to call unreadable."""
    hdr, s, lines = _tenant(env, ONE_LINE + ONE_LINE.replace("15", "16"))
    broken = lines[0]["id"]
    db = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    db.query(EmissionLineItem).filter(EmissionLineItem.id == broken).update({"details": stored})
    db.commit()
    eng = env.post("/assurance/engagements", headers=hdr, params={
        "run_id": s["run"]["id"], "standard": "ISAE_3410", "level": "limited"}).json()["id"]
    token = env.post(f"/assurance/engagements/{eng}/grant_access", headers=hdr).json()
    engaged = f"/assurance/engagements/{eng}/lineage"
    for path, headers in ((f"/runs/{s['run']['id']}/lineage", hdr), (engaged, hdr),
                          (engaged, {"X-Assurance-Token": token["assurance_token"]})):
        r = TestClient(main_mod.app, raise_server_exceptions=False).get(path, headers=headers)
        assert r.status_code == 200, (path, r.text)
        got = {li["id"]: li for li in r.json()["line_items"]}
        assert len(got) == len(lines) == 4
        assert got[broken]["detail"] == {}
        assert got[broken]["co2e"] == pytest.approx(17.0)
        assert ("detail_note" in got[broken]) == bool(stored)
        if stored:
            assert got[broken]["detail_note"].startswith(
                "no calculation detail can be read from what is stored for this line")
        for li in lines[1:]:
            assert got[li["id"]]["detail"] == li["detail"] and "detail_note" not in got[li["id"]]


ONE_COUNTED_ONE_LEFT_OUT = ONE_LINE + "2025-07-16,electricity,,credit note,-5,kWh,GB,,\n"
SAID = ("This run's record of the activities it left out, if any, cannot be read: which they "
        "are and why is not shown.")


def _after(env, notes, **counters):
    """(run id, an asker) of a run over 100 kWh and a negative line, which it leaves out, its
    notes then stored as `notes` ("as computed" leaves them) and its counters as `counters`."""
    hdr, s, _ = _tenant(env, ONE_COUNTED_ONE_LEFT_OUT)
    run = s["run"]["id"]
    if notes != "as computed":
        db = next(main_mod.app.dependency_overrides[main_mod.get_db]())
        db.query(CalculationRun).filter(CalculationRun.id == run).update(
            {"notes": notes, **counters})
        db.commit()
    c = TestClient(main_mod.app, raise_server_exceptions=False)

    def ask(path, **params):
        r = c.get(path, headers=hdr, params={"run_id": run, "year": 2025, **params})
        assert r.status_code == 200, (path, r.status_code, r.text[:300])
        return r
    return run, ask


@pytest.mark.parametrize("stored", ["{broken", '{"activity_id": 2}', "null", "7", "[]", "", None])
def test_exclusions_that_cannot_be_read_are_not_reported_as_none(env, stored):
    """One of two activities was left out. The run's lineage answered 500 for notes that are
    not JSON; the summary, six reports and the pack read them as an empty list, so the pack
    stated `excluded_count: 0` beside `data_errors: 1`. A list of none, or nothing stored, says
    no more than they do: the run counted one."""
    run, ask = _after(env, stored)
    for body in (ask(f"/runs/{run}/lineage").json(), ask("/results/summary").json()):
        assert body["exclusions"] is None and SAID in body.get("exclusions_note", ""), body
    assert len(ask(f"/runs/{run}/lineage").json()["line_items"]) == 2
    pack = ask("/assurance/evidence_pack").json()["sections"]["7_completeness_controls"]
    assert (pack["excluded_activities"], pack["excluded_count"]) == (None, None)
    assert SAID in pack["exclusions_note"] and pack["counters"]["data_errors"] == 1
    assert ask("/assurance/evidence_pack").json()["pack"]["pack_version"] == "evp-v20"
    for key in ("cdp", "esrs_e1", "gri", "issb_s2", "sb253", "secr"):
        report = ask(f"/reports/{key}").json()
        assert report["exclusions"] is None and SAID in report["coverage"]["warning"], key
        assert SAID in ask(f"/export/{key}", format="csv").text, key
        assert SAID.replace(" ", "") in _pdf(ask(f"/export/{key}", format="pdf")), key


def _pdf(r):
    pages = PdfReader(io.BytesIO(r.content)).pages
    return "".join("".join(p.extract_text() for p in pages).split())


@pytest.mark.parametrize("notes,counted,listed", [
    ("as computed", {}, 1), ("[]", 0, 0), ("", 0, 0), (None, 0, 0), ("{broken", 0, 0),
    ("[]", None, 0)])
def test_exclusions_that_can_be_told_are_listed_as_before(env, notes, counted, listed):
    """A run that counted none left none out, whatever its text reads; one without counters
    goes by its list, and that has always been written, if empty."""
    run, ask = _after(env, notes, **(counted if counted == {} else {
        "unit_errors": counted, "data_errors": counted, "gwp_mismatch": counted}))
    pack = ask("/assurance/evidence_pack").json()["sections"]["7_completeness_controls"]
    summary, lineage = ask("/results/summary").json(), ask(f"/runs/{run}/lineage").json()
    for held in (summary["exclusions"], lineage["exclusions"], pack["excluded_activities"]):
        assert [e["error"] for e in held] == ["negative quantity"] * listed
    assert pack["excluded_count"] == listed
    assert "exclusions_note" not in {**pack, **summary, **lineage}
    assert SAID not in (summary["coverage"]["warning"] or "")
    assert ask("/assurance/evidence_pack").json()["pack"]["pack_version"] == "evp-v13"
    assert SAID.replace(" ", "") not in _pdf(ask("/export/secr", format="pdf"))


@pytest.mark.parametrize("counters", [
    dict(unit_errors=1, data_errors=0), dict(gwp_mismatch=1, data_errors=0),
    dict(data_errors=0, unit_errors=None)])
def test_each_counter_says_that_a_lost_list_named_some(env, counters):
    """One that was not kept says that nobody knows, where the text cannot be read."""
    run, ask = _after(env, "{broken", **counters)
    assert ask(f"/runs/{run}/lineage").json()["exclusions"] is None


def test_the_lineage_page_says_the_exclusions_cannot_be_read():
    page = flat(source("components/Lineage.tsx"))
    assert '{data.exclusions_note && <p className="warn">{data.exclusions_note}</p>}' in page
    assert "{data.exclusions?.length > 0 && (" in page      # null here took the page down

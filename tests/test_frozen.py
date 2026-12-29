"""The shared parsers for frozen run state.

Every renderer reads JSON blobs the engine froze onto a run. Parsing them bare
meant one malformed row raised and took down every report for that organisation.
These parse defensively — and `corrupt_details` is the counterpart that keeps the
softness honest.
"""
import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.models import (
    ActivityRecord, EmissionFactor, EmissionLineItem, Organisation,
)
from app.services.calc import compute_co2e
from app.services.frozen import (
    corrupt_details, parse_detail, parse_list, parse_optional,
)
from tests.test_window_decides_pricing_date import _tenant, env  # noqa: F401  (fixture)


@pytest.mark.parametrize("raw", [
    None, "", "{not json", "[]", "null", "7", '"a string"', 7, [], object(),
])
def test_parse_detail_always_returns_a_dict(raw):
    assert parse_detail(raw) == {}


def test_parse_detail_returns_a_real_object():
    assert parse_detail('{"factor_id": 7}') == {"factor_id": 7}


@pytest.mark.parametrize("raw", [None, "", "{not json", "{}", "null", "7"])
def test_parse_list_always_returns_a_list(raw):
    assert parse_list(raw) == []


def test_parse_list_returns_a_real_list():
    assert parse_list('[{"a": 1}]') == [{"a": 1}]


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

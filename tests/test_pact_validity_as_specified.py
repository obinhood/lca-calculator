"""A received PACT footprint prices nothing outside its validity (Tech Specs v3.0.3, 4.6.1, 7.3).

The validity end is validityPeriodEnd, or referencePeriodEnd plus 3 years, and it is
exclusive. A footprint prices nothing dated after it: not bound, approved, overridden or
run, and a run does not commit a line that came to rest outside it while the run computed.
Each test drives the real app over a migrated SQLite file, with the fixtures and the
journey of tests/test_pact_footprint_as_specified.py.
"""
import pytest

from app.models import ActivityRecord
from tests.test_pact_footprint_as_specified import (  # noqa: F401  (fixtures)
    CSV_HEAD, _activity, _bind, _doc, _factor, _lines, _materialise, _org, _purchase, _run,
    _upload, env, migrated)


# --- pact-numbers-05: validity -----------------------------------------------------------------

EXPIRED_EXPLICIT = {"validityPeriodStart": "2025-01-01T00:00:00Z",
                    "validityPeriodEnd": "2026-01-01T00:00:00Z"}
VALID_EXPLICIT = {"validityPeriodStart": "2026-01-01T00:00:00Z",
                  "validityPeriodEnd": "2027-12-31T00:00:00Z"}


def _expired_default():
    """No validity period, referencePeriodEnd 2021-01-01: valid until 2024-01-01 (7.3)."""
    return _doc({"referencePeriodStart": "2020-01-01T00:00:00Z",
                 "referencePeriodEnd": "2021-01-01T00:00:00Z"})


@pytest.mark.parametrize("case", ["explicit", "default", "control"])
def test_an_activity_dated_after_the_validity_end_is_not_bound(env, case):
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2027-03-01")
    doc = {"explicit": _doc(**EXPIRED_EXPLICIT), "default": _expired_default(),
           "control": _doc(**VALID_EXPLICIT)}[case]
    m = _factor(env, hdr, doc)
    r = _bind(env, hdr, m["factor_id"], aid)
    if case == "control":
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 400, r.text
    reason = r.json()["error"]["context"]["skipped"][0]["reason"]
    until, clause = {"explicit": ("2026-01-01T00:00:00Z", "4.6.1"),
                     "default": ("2024-01-01T00:00:00Z", "7.3")}[case]
    for said in (f"valid until {until}", clause, "2027-03-01"):
        assert said in reason, (said, reason)
    assert _activity(env, aid)["factor_id"] != m["factor_id"]


@pytest.mark.parametrize("date,bound", [("2025-12-31", True), ("2026-01-01", False)])
def test_the_validity_end_is_exclusive(env, date, bound):
    """validityPeriodEnd 2026-01-01T00:00:00Z (excluding, 7.3): the day before is inside."""
    hdr = _org(env)
    aid = _purchase(env, hdr, date=date)
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    assert _bind(env, hdr, m["factor_id"], aid).status_code == (200 if bound else 400)


def test_an_activity_whose_coverage_runs_past_the_validity_end_is_not_bound(env):
    hdr = _org(env)
    aid = _upload(env, hdr, ("2025-06-01", "polymer", "", "purchased polymer", 100, "kg",
                             "DE", "2025-06-01", "2026-01-15"),
                  head=CSV_HEAD + ",coverage_start,coverage_end")[0]
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    r = _bind(env, hdr, m["factor_id"], aid)
    assert r.status_code == 400, r.text
    assert "2026-01-15" in r.json()["error"]["context"]["skipped"][0]["reason"]


@pytest.mark.parametrize("valid", [False, True], ids=["expired", "control_valid"])
def test_an_expired_suggestion_is_not_approved(env, valid):
    """The mapping pass suggests the footprint's factor for a polymer purchase in DE; approving
    it would bind a figure no longer valid for the purchase's date."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if valid else EXPIRED_EXPLICIT)))
    aid = _purchase(env, hdr, date="2027-03-01")
    assert _activity(env, aid)["suggested"] == m["factor_id"]
    r = env.client.post(f"/mappings/{aid}/approve", headers=hdr)
    if valid:
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 400, r.text
    assert "valid until 2026-01-01T00:00:00Z" in r.json()["detail"], r.json()
    assert _activity(env, aid)["factor_id"] is None


@pytest.mark.parametrize("valid", [False, True], ids=["expired", "control_valid"])
def test_an_expired_footprint_is_not_overridden_onto_an_activity(env, valid):
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2027-03-01")
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if valid else EXPIRED_EXPLICIT)))
    r = env.client.post(f"/mappings/{aid}/override", headers=hdr,
                        params={"factor_id": m["factor_id"]})
    assert r.status_code == (200 if valid else 400), r.text
    assert (_activity(env, aid)["factor_id"] == m["factor_id"]) is valid


@pytest.mark.parametrize("how", ["automatic", "person", "control_valid"])
def test_a_line_resting_on_an_expired_footprint_is_not_priced(env, how):
    """A binding that exists already: made by the mapping pass (an exact match on category,
    subcategory and geography), or by a person before validity was enforced. The run
    releases it for review, journalled, as it releases a withdrawn footprint's lines."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if how == "control_valid"
                                  else EXPIRED_EXPLICIT)))
    aid = _purchase(env, hdr, date="2027-03-01", sub="Acme Chemicals GmbH")
    assert _activity(env, aid)["factor_id"] == m["factor_id"]      # bound automatically
    if how == "person":
        with env.Session() as s:
            s.get(ActivityRecord, aid).mapping_status = "overridden"
            s.commit()
    run = _run(env, hdr)
    lines = _lines(env, hdr, run["run"]["id"])
    if how == "control_valid":
        assert lines[aid][0] == pytest.approx(200.0)              # 100 kg at 2.0
        return
    assert aid not in lines and run["total_co2e"] == pytest.approx(0.0), run["total_co2e"]
    assert _activity(env, aid) == {
        "factor_id": None, "status": "needs_review", "suggested": None,
        "basis": ("pact_footprint_withdrawn_auto" if how == "automatic"
                  else "pact_footprint_withdrawn")}
    events = env.client.get("/mappings/audit", headers=hdr,
                            params={"activity_id": aid}).json()["events"]
    assert events[-1]["action"] == "unmapped" and events[-1]["actor"] == "engine", events
    assert "valid until 2026-01-01T00:00:00Z" in events[-1]["note"], events[-1]


def test_a_footprint_whose_validity_cannot_be_read_is_never_used(env):
    """validityPeriodEnd 'soon' names no instant: nothing shows the footprint valid for
    any date. Refused by the import or by the materialisation, either way."""
    hdr = _org(env)
    imp = env.client.post("/pact/footprints/import", headers=hdr,
                          json=_doc(validityPeriodEnd="soon"))
    if imp.status_code != 200:
        assert imp.status_code in (400, 422), imp.text
        return
    r = _materialise(env, hdr, imp.json()["id"])
    assert r.status_code == 422, r.text
    assert any("validityPeriodEnd" in p for p in r.json()["problems"]), r.json()

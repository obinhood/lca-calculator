"""A share of nothing is null with its reason, never 0%.

Measured on a run over no activity records: `coverage.coverage_pct` was 0.0 for 0 of 0, and
every report's methodology said "coverage 0.0%", as did the assurance readiness check and
section 7 of the evidence pack. 0 of 0 is not a coverage of zero: nothing was there to cover.

The method shares had the same shape: a run whose lines total 0 kgCO2e published 0.0% primary
data and 0.0% spend-based, a finding about emissions there are none of.

The verdicts do not move. A run over nothing is refused by every report, fails the
completeness check of readiness and is not "data complete", as before: a null that read as a
pass would be worse than the 0.0. Nor does any figure or evidence-pack hash of a run that
holds an activity record, or of one with emissions.
"""
import json

import pytest

from app.reports.compliance import evaluate
from app.services import evidence_pack
from app.services.run_coverage import coverage_blocker, coverage_shown
from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)

REASON = ("the run holds no activity records (0 of 0), so activity-data coverage cannot be "
          "measured")
SAID = "not measured (0 of 0 activity records)"
# framework -> (its parameters, whether its methodology names the counting basis)
NO_SHARE = "the run's lines total 0 kgCO2e, so there are no emissions to take a share of"
REPORTS = {"cdp": ({}, False), "gri": ({}, False), "issb_s2": ({}, True),
           "sb253": ({"assurance_level": "limited"}, True),
           "esrs_e1": ({"net_revenue_millions": 10, "revenue_period_days": 365}, True),
           "secr": ({}, True)}


@pytest.fixture
def empty(api):  # noqa: F811
    """An organisation whose one run covers no activity records, and the run."""
    org = api.org("Empty")
    org.consolidate()
    return org, org.run(org.period())


@pytest.fixture
def one_of_two(api):  # noqa: F811
    """1,000 kWh of electricity the seeded factor prices, and a line nothing prices: one
    activity of two is covered, 50%."""
    org = api.org("Half")
    org.consolidate()
    org.upload([("2025-02-15", "electricity", "", "b", 1000, "kWh", "GB"),
                ("2025-02-16", "unobtainium", "", "c", 5, "kg", "GB")])
    return org, org.run(org.period())


def _methodology(report):
    return report.get("methodology_statement") or report["methodology"]


def test_the_coverage_of_no_activity_records_is_null_with_the_reason(empty):
    org, run = empty
    cov = org.ok(org.get("/results/summary", run_id=run))["coverage"]
    assert (cov["activities_total"], cov["coverage_pct"], cov.get("coverage_pct_reason")) == (
        0, None, REASON)
    kpis = org.report("ecovadis", run_id=run)["kpis"]
    assert (kpis["coverage_pct"], kpis.get("coverage_pct_reason")) == (None, REASON)


def test_a_measured_coverage_is_published_as_it_was_and_carries_no_reason(one_of_two):
    org, run = one_of_two
    cov = org.ok(org.get("/results/summary", run_id=run))["coverage"]
    assert (cov["activities_total"], cov["coverage_pct"]) == (2, 50.0)
    assert "coverage_pct_reason" not in cov
    kpis = org.report("ecovadis", run_id=run)["kpis"]
    assert kpis["coverage_pct"] == 50.0 and "coverage_pct_reason" not in kpis


@pytest.mark.parametrize("key", REPORTS)
def test_every_methodology_says_the_coverage_was_not_measured(empty, one_of_two, key):
    params, basis = REPORTS[key]
    org, run = empty
    body = org.report(key, run_id=run, **params)
    text = json.dumps(body, ensure_ascii=False)
    assert SAID in _methodology(body), _methodology(body)
    assert "None%" not in text
    assert "overage 0.0%" not in text and "overage: 0.0%" not in text
    org, run = one_of_two
    said = _methodology(org.report(key, run_id=run, **params))
    shown = {"secr": "Coverage: 50.0% of activity records (activity_count). "}.get(
        key, "overage 50.0% (activity_count); " if basis else "coverage 50.0%; ")
    assert shown in said, said


def test_the_text_report_says_the_coverage_was_not_measured(empty, one_of_two):
    org, run = empty
    assert f"\nCoverage: {SAID}; 0/0 activities" in org.get(
        "/reports/summary.txt", run_id=run).text
    org, run = one_of_two
    assert "\nCoverage: 50.0% (activity_count); 1/2 activities" in org.get(
        "/reports/summary.txt", run_id=run).text


def _completeness(org, run):
    ready = org.ok(org.get("/reports/assurance_readiness", run_id=run))
    return next(c for c in ready["checks"] if c["check"] == "completeness"), ready["ready"]


def test_readiness_still_fails_completeness_and_says_why(empty, one_of_two):
    check, ready = _completeness(*empty)
    assert (check["pass"], ready) == (False, False)
    assert check["detail"] == f"coverage {SAID}; partial=False"
    check, _ = _completeness(*one_of_two)
    assert (check["pass"], check["detail"]) == (False, "coverage 50.0%; partial=True")


@pytest.mark.parametrize("key", REPORTS)
def test_the_checklist_cannot_assess_a_null_coverage_and_is_not_complete(empty, key):
    org, run = empty
    check = org.ok(org.get(f"/compliance/{key}", run_id=run, **REPORTS[key][0]))
    check = check.get("compliance", check)
    row = next(t for t in check["thresholds"] if t["metric"] == "Activity-data coverage")
    assert (row["status"], row["actual"], row["gap"]) == ("not_assessable", None, None)
    assert row["explanation"] == REASON
    assert check["data_complete"] is False


def test_the_threshold_itself_never_passes_a_null():
    """`evaluate` alone, over a payload nothing else refuses: the threshold is what stops it."""
    full = {"disclosure_ready": True, "blockers": [], "coverage": {"coverage_pct": 100.0}}
    null = {**full, "coverage": {"coverage_pct": None, "coverage_pct_reason": REASON}}
    for payload, status in ((full, "met"), (null, "not_assessable")):
        row = evaluate("gri", payload)["thresholds"][0]
        assert row["status"] == status
    assert evaluate("gri", null)["thresholds_not_assessable"] == 1
    # A report that left the field out has no reason to give.
    assert evaluate("gri", {"coverage": {}})["thresholds"][0]["explanation"] == (
        "not present in this report — cannot be checked")


def test_no_sentence_or_gate_reads_a_null_share_as_a_number():
    null = {"coverage_pct": None, "coverage_basis": "activity_count", "activities_total": 0}
    assert coverage_shown(null) == coverage_shown(null, "{pct}% ({basis})") == SAID
    assert coverage_blocker(null).startswith(REASON)
    assert coverage_blocker({"coverage_pct": 99.99}).startswith("coverage is 99.99%")
    assert coverage_blocker({"coverage_pct": 100.0}) is None


@pytest.mark.parametrize("fmt", ["csv", "pdf"])
def test_an_empty_run_exports(empty, fmt):
    org, run = empty
    r = org.get("/export/gri", run_id=run, format=fmt)
    assert r.status_code == 200, r.text[:500]
    if fmt == "csv":
        assert REASON in r.text and "None%" not in r.text


def _pack(org, run):
    return org.ok(org.get("/assurance/evidence_pack", run_id=run))


def test_the_pack_of_an_empty_run_states_the_null_under_its_own_stamp(empty):
    """Section 7 said 0.0 under evp-v13. Its content changed, so the stamp it is filed under
    did: an evp-v13 hash of this run is of the pack that said 0.0."""
    pack = _pack(*empty)
    s7 = pack["sections"]["7_completeness_controls"]
    assert (s7["coverage_pct"], s7["coverage_pct_reason"]) == (None, REASON)
    assert pack["pack"]["pack_version"] == "evp-v14" != evidence_pack.PACK_VERSION
    assert _pack(*empty)["pack"]["content_hash"] == pack["pack"]["content_hash"]


def test_the_pack_of_a_run_over_activities_is_the_pack_it_was(one_of_two):
    """The stamp is inside content_hash: moved for every run, it would move the hash of
    every filed run for a change none of them saw."""
    pack = _pack(*one_of_two)
    s7 = pack["sections"]["7_completeness_controls"]
    assert s7["coverage_pct"] == 50.0 and "coverage_pct_reason" not in s7
    assert pack["pack"]["pack_version"] == evidence_pack.PACK_VERSION


# --- The shares by calculation method --------------------------------------------------

@pytest.fixture
def zero_quantity(api):  # noqa: F811
    """One priced activity of 0 kWh: coverage 1 of 1 is 100%, and its emissions are 0 kg."""
    org = api.org("Vacant")
    org.consolidate()
    org.upload([("2025-02-15", "electricity", "", "b", 0, "kWh", "GB")])
    return org, org.run(org.period())


def test_the_method_shares_of_no_emissions_are_null_with_the_reason(empty, zero_quantity):
    for org, run in (empty, zero_quantity):
        split = org.ok(org.get("/results/summary", run_id=run))["method_split"]
        assert (split["primary_data_share_pct"], split["spend_based_share_pct"],
                split.get("share_pct_reason")) == (None, None, NO_SHARE)
    # The zero-quantity run has a coverage: 100.0 * 1 / 1.
    cov = org.ok(org.get("/results/summary", run_id=run))["coverage"]
    assert cov["coverage_pct"] == 100.0 and "coverage_pct_reason" not in cov


def test_a_measured_zero_share_stays_a_zero(one_of_two):
    """1,000 kWh at an average-data factor: none of the emissions there ARE is primary."""
    org, run = one_of_two
    split = org.ok(org.get("/results/summary", run_id=run))["method_split"]
    assert (split["primary_data_share_pct"], split["spend_based_share_pct"]) == (0.0, 0.0)
    assert "share_pct_reason" not in split


@pytest.mark.parametrize("key", [k for k in REPORTS if k != "gri"])     # GRI prints none
def test_every_methodology_says_the_primary_share_was_not_measured(zero_quantity, one_of_two,
                                                                   key):
    org, run = zero_quantity
    said = _methodology(org.report(key, run_id=run, **REPORTS[key][0]))
    assert "primary-data share not measured (the run's lines total 0 kgCO2e)." in said, said
    org, run = one_of_two
    said = _methodology(org.report(key, run_id=run, **REPORTS[key][0]))
    assert "primary-data share 0.0%." in said, said


def test_the_pack_of_a_run_without_emissions_states_the_null_shares_under_that_stamp(
        zero_quantity):
    pack = _pack(*zero_quantity)
    s8 = pack["sections"]["8_data_quality_and_uncertainty"]
    assert (s8["primary_data_share_pct"], s8["spend_based_share_pct"],
            s8.get("share_pct_reason")) == (None, None, NO_SHARE)
    assert pack["pack"]["pack_version"] == "evp-v14"


def test_the_stamp_is_read_from_the_reason_not_from_a_null(one_of_two):
    """`finite.sanitise` nulls the share of a legacy run holding an infinite line and
    re-derives the hash over the nulled sections. evp-v13 did that too: the stamp holds."""
    sections = _pack(*one_of_two)["sections"]
    sections["8_data_quality_and_uncertainty"]["primary_data_share_pct"] = None
    assert evidence_pack._pack_version(sections) == evidence_pack.PACK_VERSION

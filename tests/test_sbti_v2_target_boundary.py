"""SBTi V2 target_boundary gives a verdict only over a target it has read.

The report called target_boundary(sig) with no covered categories, and the service did
`set(covered_categories or [])`, so "no target was read" became "the target covers no
Scope 3 category": a conformant: false verdict, with missing_categories, reached without
reading any target. GET /reports/sbti_v2 now takes the boundary from a named target
(`target_id`) or a stated list (`scope3_target_categories`), and without one it says
determinable: false. None and [] stay different statements.

The run fixture is the significance file's: with the car line assigned to Cat 7 the
significant categories are [5, 7] (5/26 = 19.23%, 20/26 = 76.92%; Cat 6 at 3.85%).
"""
import pytest

from tests.test_sbti_v2_significance_unassigned import (  # noqa: F401  (fixture)
    _report, _run, app_db,
)


def _target(app_db, hdr, run, coverage, target_type="near_term"):
    r = app_db[0].post("/targets", headers=hdr, params={
        "name": f"T {coverage} {target_type}", "target_type": target_type,
        "base_run_id": run, "base_year": 2025, "target_year": 2030,
        "target_reduction_pct": 0.42, "scope_coverage": coverage})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_no_target_supplied_is_not_a_target_covering_nothing(app_db):
    hdr, run = _run(app_db, "NoTarget", assign={"car": 7})
    tb = _report(app_db, hdr, run_id=run)["target_boundary"]
    assert tb["determinable"] is False, f"a boundary verdict without reading a target: {tb}"
    assert tb["conformant"] is False
    assert tb["covered_categories"] is None
    assert tb["significant_categories"] == [5, 7]
    assert "target_id" in tb["reason"] and "scope3_target_categories" in tb["reason"]
    # A target the org holds is not read unless it is named: still no verdict.
    _target(app_db, hdr, run, "1+2+3")
    assert _report(app_db, hdr, run_id=run)["target_boundary"]["determinable"] is False


def test_stated_categories_are_judged(app_db):
    hdr, run = _run(app_db, "StatedCats", assign={"car": 7})
    both = _report(app_db, hdr, run_id=run, scope3_target_categories="5,7")["target_boundary"]
    assert both["determinable"] is True and both["conformant"] is True, both
    assert both["covered_categories"] == [5, 7] and both["missing_categories"] == []
    one = _report(app_db, hdr, run_id=run, scope3_target_categories="7")["target_boundary"]
    assert one["conformant"] is False and one["missing_categories"] == [5], one
    # [] is a statement, and a different one from "not supplied".
    none = _report(app_db, hdr, run_id=run, scope3_target_categories="none")["target_boundary"]
    assert none["determinable"] is True and none["conformant"] is False, none
    assert none["covered_categories"] == [] and none["missing_categories"] == [5, 7]
    blank = _report(app_db, hdr, run_id=run, scope3_target_categories=" ")["target_boundary"]
    assert blank["determinable"] is False and blank["covered_categories"] is None, blank


def test_a_named_target_is_read(app_db):
    hdr, run = _run(app_db, "NamedTarget", assign={"car": 7})
    whole = _target(app_db, hdr, run, "1+2+3")
    tb = _report(app_db, hdr, run_id=run, target_id=whole)["target_boundary"]
    # A Scope 3 target is computed over every Scope 3 line the run holds (scopes_from_
    # coverage), so it covers every category.
    assert tb["determinable"] is True and tb["conformant"] is True, tb
    assert tb["covered_categories"] == list(range(1, 16))
    assert f"target {whole}" in tb["covered_basis"]
    s12 = _target(app_db, hdr, run, "1+2")
    tb2 = _report(app_db, hdr, run_id=run, target_id=s12)["target_boundary"]
    assert tb2["determinable"] is True and tb2["conformant"] is False, tb2
    assert tb2["covered_categories"] == [] and tb2["missing_categories"] == [5, 7]


@pytest.mark.parametrize("params,status", [
    ({"scope3_target_categories": "5,16"}, 400),
    ({"scope3_target_categories": "5,x"}, 400),
    ({"scope3_target_categories": "0"}, 400),
    ({"target_id": 999_999}, 404),
])
def test_boundary_inputs_are_validated(app_db, params, status):
    hdr, run = _run(app_db, f"Bad{sorted(params.items())}", lines=("waste",), included=(5,))
    r = app_db[0].get("/reports/sbti_v2", headers=hdr, params={"run_id": run, **params})
    assert r.status_code == status, (params, r.status_code, r.text[:200])


def test_boundary_inputs_refuse_ambiguity_and_the_wrong_target(app_db):
    hdr, run = _run(app_db, "AmbiguousInputs", lines=("waste",), included=(5,))
    nt = _target(app_db, hdr, run, "1+2+3")
    lt = _target(app_db, hdr, run, "1+2+3", target_type="long_term")
    c = app_db[0]
    both = c.get("/reports/sbti_v2", headers=hdr, params={
        "run_id": run, "target_id": nt, "scope3_target_categories": "5"})
    assert both.status_code == 400, both.text[:200]
    long_term = c.get("/reports/sbti_v2", headers=hdr, params={"run_id": run,
                                                               "target_id": lt})
    assert long_term.status_code == 400 and "near_term" in long_term.json()["detail"]
    # Another organisation's target is not found, not read.
    hdr2, run2 = _run(app_db, "OtherOrg", lines=("waste",), included=(5,))
    other = c.get("/reports/sbti_v2", headers=hdr2, params={"run_id": run2,
                                                            "target_id": nt})
    assert other.status_code == 404, other.text[:200]

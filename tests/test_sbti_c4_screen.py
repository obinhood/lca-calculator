"""SBTi C4 (Scope 3 coverage) is judged only over a Scope 3 screen the product certifies.

C4 is met under 40% only when the base run's Scope 3 figure is complete. The criterion
used to count frozen declaration statuses and call a screen that "decided every category"
complete. That re-derived part of ghgp.scope3_completeness and skipped its consistency
checks, so it reported "met" over runs GET /reports/scope3_inventory refuses:

  * B8:  a category declared INCLUDED with no lines in the run (relevant and quantified,
         by declaration; nothing was measured);
  * B6b: a category excluded as not material on a screening estimate ABOVE its own
         stated threshold (material by the preparer's own test).

Over either the share is a figure for what was measured, not for Scope 3. The
criterion now takes the gate's blockers and leaves C4 undetermined while any stands,
except B5 (Scope 3 lines with no GHGP category). Those lines are in the Scope 3 total,
so they cannot move the share. Each control varies only the cause.

Figures from the factors below: gas 10,000 kWh x 0.184 = 1,840 kg (S1); waste
1,000 kg x 0.5 = 500 kg (S3, Cat 5); water 100 m3 x 1.0 = 100 kg (S3, assigned Cat 1);
car 100 km x 0.2 = 20 kg (S3, no category: the engine will not pick Cat 6 or Cat 7).
"""
import json
import re

import pytest

from tests.test_sbti_ambition_criteria import (  # noqa: F401  (app_db is a fixture)
    JUST, METHOD, SEVEN, _assess, _org, _target, app_db,
)

INCLUDED = ({"status": "included"}, {"method_description": METHOD})
# scope3_share_pct is published to 4 decimal places, so it is within half a unit of the
# 4th place of the exact share.
HALF_4DP = 5e-5
WATER = (("water", "m3", 1.0, 100),)


def _not_material(estimate_t):
    return ({"status": "not_material", "screening_estimate_tco2e": estimate_t,
             "materiality_threshold_pct": 1.0,
             "criteria_json": json.dumps({k: {"met": False, "note": "low"} for k in SEVEN})},
            {"justification": JUST})


def _inventory_blockers(app_db, hdr, run):
    r = app_db[0].get("/reports/scope3_inventory", headers=hdr, params={"run_id": run})
    assert r.status_code == 200, r.text
    return r.json()["blockers"]


def test_an_included_category_with_no_lines_leaves_c4_open(app_db):
    """B8. Measured Scope 3 is 500 / (1,840 + 500) = 21.37%, but Cat 1 is declared
    relevant and quantified and the run holds none of it."""
    hdr, run = _org(app_db, "IncludedEmpty", 1_000, overrides={1: INCLUDED})
    assert any("category 1 declared INCLUDED but the run contains no emission lines" in b
               for b in _inventory_blockers(app_db, hdr, run))
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21))
    c4 = crit["scope3_coverage"]
    assert c4["met"] is None and c4["determinable"] is False, c4
    assert aa["meets_minimum"] is None, aa
    assert c4["scope3_share_pct"] == pytest.approx(100 * 500 / 2_340, abs=HALF_4DP)
    assert any("category 1 declared INCLUDED" in b for b in c4["scope3_screen_blockers"])
    assert "category 1 declared INCLUDED" in c4["reason"], c4["reason"]

    # Control: the same declaration with a Cat 1 line under it.
    hdr2, run2 = _org(app_db, "IncludedWithLines", 1_000, overrides={1: INCLUDED},
                      lines=WATER, assign={"water": 1})
    assert _inventory_blockers(app_db, hdr2, run2) == []
    aa2, crit2 = _assess(app_db, hdr2, _target(app_db, hdr2, run2, target_year=2030,
                                               pct=0.21))
    assert crit2["scope3_coverage"]["met"] is True, crit2["scope3_coverage"]
    # (500 + 100) / (1,840 + 500 + 100) = 600 / 2,440
    assert crit2["scope3_coverage"]["scope3_share_pct"] == pytest.approx(100 * 600 / 2_440,
                                                                         abs=HALF_4DP)
    assert crit2["scope3_coverage"]["scope3_screen_blockers"] == []
    assert aa2["meets_minimum"] is True, aa2


def test_an_exclusion_its_own_estimate_contradicts_leaves_c4_open(app_db):
    """B6b. Cat 1 is excluded as not material on a 100 t estimate. Against a 1% threshold
    of the screened inventory, 1.84 + 0.5 + 0.001 (Cat 3) + 100 = 102.341 t, the
    allowance is 1.02341 t, so the category is material by the preparer's own test."""
    hdr, run = _org(app_db, "NotMaterialLie", 1_000, overrides={1: _not_material(100.0)})
    # The gate prints the allowance to 3 decimal places: 1% of 102.341 t.
    assert any("EXCEEDS its own stated threshold of 1% = 1.023" in b
               for b in _inventory_blockers(app_db, hdr, run))
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21))
    assert crit["scope3_coverage"]["met"] is None, crit["scope3_coverage"]
    assert aa["meets_minimum"] is None, aa

    # Control: the same exclusion on a 0.001 t estimate, under its 1% allowance of
    # 1.84 + 0.5 + 0.001 + 0.001 = 2.342 t, which is 0.02342 t.
    hdr2, run2 = _org(app_db, "NotMaterialTrue", 1_000, overrides={1: _not_material(0.001)})
    assert _inventory_blockers(app_db, hdr2, run2) == []
    aa2, crit2 = _assess(app_db, hdr2, _target(app_db, hdr2, run2, target_year=2030,
                                               pct=0.21))
    assert crit2["scope3_coverage"]["met"] is True, crit2["scope3_coverage"]
    assert aa2["meets_minimum"] is True, aa2


def test_scope3_lines_with_no_category_do_not_open_c4(app_db):
    """B5 refuses the inventory over the car line, but the line is in the Scope 3 total:
    (500 + 20) / (1,840 + 500 + 20) = 520 / 2,360 = 22.03%, a share it cannot move."""
    hdr, run = _org(app_db, "Unattributed", 1_000, lines=(("car", "km", 0.2, 100),))
    assert any("carry no GHGP category" in b for b in _inventory_blockers(app_db, hdr, run))
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21))
    c4 = crit["scope3_coverage"]
    assert c4["met"] is True, c4
    assert c4["scope3_share_pct"] == pytest.approx(100 * 520 / 2_360, abs=HALF_4DP)
    assert aa["meets_minimum"] is True, aa


def test_a_long_term_target_over_an_inconsistent_screen_is_not_met(app_db):
    """NZ C4 with no Scope 3 measured: 'no relevant Scope 3' needs a screen the gate
    certifies. The waste line is 0 kg here, so the base run measures no Scope 3."""
    hdr, run = _org(app_db, "LTIncludedEmpty", 0, overrides={1: INCLUDED})
    tid = _target(app_db, hdr, run, target_year=2050, pct=0.90, target_type="net_zero")
    aa, crit = _assess(app_db, hdr, tid)
    assert crit["scope3_coverage"]["met"] is None, crit["scope3_coverage"]
    assert aa["meets_minimum"] is None, aa

    hdr2, run2 = _org(app_db, "LTScreened", 0)
    tid2 = _target(app_db, hdr2, run2, target_year=2050, pct=0.90, target_type="net_zero")
    aa2, crit2 = _assess(app_db, hdr2, tid2)
    assert crit2["scope3_coverage"]["met"] is True, crit2["scope3_coverage"]
    assert aa2["meets_minimum"] is True, aa2


def test_evidence_without_a_screen_result_is_not_a_clean_screen():
    """A caller that reads the shares but not the gate has not shown the screen complete:
    a missing screen_blockers is not an empty one. Control: the same evidence with the gate's
    empty result is met."""
    from app.services.sbti import assess_ambition
    ev = {"scope12_kg": 1_000.0, "scope3_kg": 100.0, "scope_split_blockers": []}
    for extra, want in (({}, None), ({"screen_blockers": []}, True)):
        aa = assess_ambition(0.21, 2025, 2030, "1.5C", scope_coverage="1+2",
                             scope3_evidence={**ev, **extra})
        c4 = next(c for c in aa["criteria"] if c["id"] == "scope3_coverage")
        assert c4["met"] is want, (extra, c4)
    assert "was not checked" in assess_ambition(
        0.21, 2025, 2030, "1.5C", scope_coverage="1+2",
        scope3_evidence=ev)["criteria"][-1]["reason"]


def _late_waste(app_db, run, kg):
    """A waste bill for the base period that arrives after the base run froze."""
    from app.models import ActivityRecord, CalculationRun, EmissionFactor
    s = app_db[1]()
    org_id = s.get(CalculationRun, run).organisation_id
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024, category="waste",
                       subcategory="", unit="kg", gwp_set="AR6", value=0.5)
    s.add(f); s.commit(); s.refresh(f)
    s.add(ActivityRecord(organisation_id=org_id, date="2025-09-01", category="waste",
                         subcategory="", description="late bill", quantity=kg, unit="kg",
                         geo="GB", factor_id=f.id))
    s.commit(); s.close()


def test_a_base_run_its_data_has_moved_on_from_leaves_c4_open(app_db):
    """A late FY25 waste bill (10,000 kg x 0.5 = 5 t) arrives after the base run. The run
    still reads 500 / 2,340 = 21.37% and C4 was met, while the base year's data now says
    5,500 / 7,340 = 74.93%. Over a STALE base run C4 is undetermined and names the call
    that settles it; the recomputed base run is the control."""
    from tests.test_sbti_ambition_criteria import LIGHT
    hdr, run = _org(app_db, "StaleC4", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2030, pct=0.21)
    _late_waste(app_db, run, 10_000)
    aa, crit = _assess(app_db, hdr, tid)
    c4 = crit["scope3_coverage"]
    assert c4["met"] is None, f"C4 judged on a share the base year's data contradicts: {c4}"
    assert aa["meets_minimum"] is None, aa
    assert c4["scope3_share_pct"] is None, c4
    assert f"#{run}" in c4["reason"] and "STALE" in c4["reason"], c4["reason"]
    row = next(t for t in app_db[0].get("/compliance/sbti", headers=hdr, params={
        "target_id": tid}).json()["thresholds"] if t["metric"].startswith("Target ambition"))
    assert row["status"] == "not_assessable", row
    # Follow the remedy as printed: recompute the period, set the target on the new run.
    m = re.search(r"POST /calculate/run with reporting_period_id=(\d+) and gwp_set=(AR\d)",
                  c4["reason"])
    assert m, c4["reason"]
    r = app_db[0].post("/calculate/run", headers=hdr, params={
        "reporting_period_id": int(m.group(1)), "gwp_set": m.group(2)})
    assert r.status_code == 200, r.text
    aa2, crit2 = _assess(app_db, hdr, _target(app_db, hdr, r.json()["run"]["id"],
                                              target_year=2030, pct=0.21))
    c4b = crit2["scope3_coverage"]
    assert c4b["met"] is False, c4b
    assert c4b["scope3_share_pct"] == pytest.approx(100 * 5_500 / 7_340, abs=HALF_4DP)
    assert aa2["meets_minimum"] is False

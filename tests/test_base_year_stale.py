"""A corrected base year is a recalculation trigger, and C8.3 measures it.

T3 (round 4). A gas bill dated 5 January 2025 really covers December 2024. The FY25 base
run counted it, so its Scope 1 is 3,680 kg. The preparer then declares the bill's true
window (POST /activities/coverage_window): FY25 is 1,840 kg, a recomputation of FY25 says
so, and the product flags the original base run STALE. The SBTi trajectory went on using
it — a 50% reduction, on track — and SBTi V2's C8.3 test reported no recalculation due,
because the per-scope variation trigger had no caller.

GHG Protocol Corporate Standard ch.5 and SBTi C8.3 both treat the discovery of a
significant error in the base year as a recalculation trigger; C8.3's threshold is a
change of >= 5% in any scope (RECALCULATION_SCOPE_VARIATION).
"""
import pytest

from tests.claims_util import (  # noqa: F401  (api, claims_template: fixtures)
    api, claims_template, GAS_KG_PER_KWH,
)

GAS_T = 10_000 * GAS_KG_PER_KWH / 1000              # 1.84 t per 10,000 kWh


def _corrected_base(api, name, *, recompute=True, screen=False):
    """With `screen`, every Scope 3 category of both years is declared, so C8.3's
    crossing test has two significance sets to compare (nothing is significant in a
    screen that measured none). Unscreened, that test is withheld and "no recalculation
    is due" cannot be said."""
    o = api.org(name)
    fy25 = o.period("FY25", "2025-01-01", "2025-12-31")
    fy26 = o.period("FY26", "2026-01-01", "2026-12-31")
    if screen:
        o.screen(fy25)
        o.screen(fy26)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB")], "fy25.csv")
    o.upload([("2025-01-05", "gas", "", 10_000, "kWh", "GB")], "jan_bill.csv")
    o.upload([("2026-06-01", "gas", "", 10_000, "kWh", "GB")], "fy26.csv")
    stale = o.run(fy25)                                       # 3.68 t, both bills
    o.post("/activities/coverage_window", coverage_start="2024-12-01",
           coverage_end="2024-12-31", source_file="jan_bill.csv")
    fresh = o.run(fy25) if recompute else None                # 1.84 t
    cur = o.run(fy26)                                          # 1.84 t
    assert o.get("/results/summary", run_id=stale)["coverage"]["stale"] is True
    return o, stale, fresh, cur


def test_sbti_v1_refuses_a_stale_base_run_and_names_the_recomputation(api):
    o, stale, fresh, cur = _corrected_base(api, "StaleBase")
    tid = o.target(stale, 2025)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert r["base"]["base_emissions_tco2e"] == pytest.approx(2 * GAS_T)   # the stale 3.68
    assert r.get("trajectory") is None, f"a trajectory on a corrected base year: {r['trajectory']}"
    assert r["ok"] is False
    stale_b = [b for b in r["blockers"] if "STALE" in b]
    assert stale_b and f"#{fresh}" in stale_b[0], r["blockers"]
    # The base year is the target's own property: refused with no current run too.
    alone = o.get("/reports/sbti", target_id=tid)
    assert alone["ok"] is False and any("STALE" in b for b in alone["blockers"])


def test_sbti_v1_on_the_recomputed_base_is_the_control(api):
    o, stale, fresh, cur = _corrected_base(api, "FreshBase")
    tid = o.target(fresh, 2025)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert r["ok"] is True, r["blockers"]
    allowed_t = GAS_T * (1 - 0.42 * (2026 - 2025) / (2030 - 2025))     # 1.68544 t
    t = r["trajectory"]
    assert t["actual_tco2e"] == pytest.approx(GAS_T)
    assert t["pathway_allowed_tco2e"] == pytest.approx(allowed_t)
    assert t["on_track"] is False and t["reduction_vs_base_pct"] == pytest.approx(0.0)


def test_sbti_v2_c83_reports_the_base_year_scope_variation(api):
    o, stale, fresh, cur = _corrected_base(api, "V2StaleBase", screen=True)
    rc = o.get("/reports/sbti_v2", run_id=cur, base_run_id=stale)["recalculation"]
    assert rc["determinable"] is True, rc
    sv = [t for t in rc["triggers"] if t["trigger"] == "scope_variation"]
    # Scope 1 of the base year: 3,680 kg as run, 1,840 kg recomputed -> -50%.
    assert [(t["scope"], t["variation_pct"]) for t in sv] == [
        ("1", pytest.approx(100.0 * (GAS_T - 2 * GAS_T) / (2 * GAS_T)))], rc["triggers"]
    assert rc["recalculation_required"] is True
    assert rc["base_year_recomputation"]["run_id"] == fresh


def test_sbti_v2_c83_on_the_recomputed_base_is_the_control(api):
    o, stale, fresh, cur = _corrected_base(api, "V2FreshBase", screen=True)
    rc = o.get("/reports/sbti_v2", run_id=cur, base_run_id=fresh)["recalculation"]
    assert rc["determinable"] is True, rc
    assert not [t for t in rc["triggers"] if t["trigger"] == "scope_variation"], rc
    assert rc["recalculation_required"] is False


def test_a_scope_the_base_year_gained_is_an_unbounded_variation(api):
    """The base period's electricity bill arrives after the base run: the base year's
    Scope 2 was zero and is 1.7 t. A change from zero has no finite percentage. It must
    trigger, and it must not reach the payload as an infinity JSON cannot carry."""
    o = api.org("BaseGainedScope2")
    fy25 = o.period("FY25", "2025-01-01", "2025-12-31")
    fy26 = o.period("FY26", "2026-01-01", "2026-12-31")
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB")], "fy25.csv")
    o.upload([("2026-06-01", "gas", "", 10_000, "kWh", "GB")], "fy26.csv")
    stale = o.run(fy25)
    o.upload([("2025-07-01", "electricity", "", 10_000, "kWh", "GB")], "late.csv")
    fresh, cur = o.run(fy25), o.run(fy26)
    r = o.c.get("/reports/sbti_v2", params={"run_id": cur, "base_run_id": stale}, headers=o.h)
    assert r.status_code == 200, f"HTTP {r.status_code}: an unbounded variation broke the payload"
    rc = r.json()["recalculation"]
    assert rc["determinable"] is True and rc["recalculation_required"] is True, rc
    sv = {t["scope"]: t for t in rc["triggers"] if t["trigger"] == "scope_variation"}
    assert set(sv) == {"2", "2_market_based"}, rc["triggers"]
    assert all(t["variation_pct"] is None and "zero" in t["variation_basis"]
               for t in sv.values()), sv
    rec = rc["base_year_recomputation"]
    assert rec["run_id"] == fresh
    # Scope 1 and Scope 3 did not move (1,840 kg of gas and nothing, both times).
    assert rec["scope_variation_pct"] == {"1": 0.0, "2": None, "2_market_based": None,
                                          "3": 0.0}


def test_sbti_v2_c83_without_a_recomputation_says_to_recompute(api):
    """Stale, and no later run of the period to measure the change against: the test
    cannot be run, and "no recalculation required" would be a guess."""
    o, stale, _fresh, cur = _corrected_base(api, "V2NoRecompute", recompute=False)
    rc = o.get("/reports/sbti_v2", run_id=cur, base_run_id=stale)["recalculation"]
    assert rc["determinable"] is False, rc
    assert any("STALE" in b and "/calculate/run" in b for b in rc["blockers"]), rc


def test_the_readme_describes_the_c83_triggers_the_endpoint_emits():
    """README said no endpoint emitted the C8.3 triggers; GET /reports/sbti_v2 with a
    base_run_id does, including the per-scope variation the tests above measure."""
    from pathlib import Path
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    assert "no endpoint emits them yet" not in readme
    paras = [p for p in readme.split("\n- ") if "SBTi Corporate Net-Zero Standard V2.0" in p]
    assert len(paras) == 1, paras
    assert "C8.3" in paras[0] and "base_run_id" in paras[0] and "recomputation" in paras[0]

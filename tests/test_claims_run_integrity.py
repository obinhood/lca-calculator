"""A claim is made only over a run whose total is a sound measurement of its own period.

T1 and T7 (round 4). The SBTi trajectory, SBTi V2 significance, ISO 14068 neutrality and
the removals statement asked nothing of the run they were given: a run that EXCLUDED an
activity it could not compute, a run the product itself flags STALE against the data it
covers, and a run that covered NO activities all produced a claim. GRI, ESRS and SECR
already refused the first two for their own reporting run, and comparative.py refused a
partial prior run, while `cross_run_gates` — "EVERY reason two runs cannot be subtracted"
— passed a partial base run straight through to a GRI 305-5 reduction.

T2. The SBTi trajectory subtracts a base-year total from a current total exactly as GRI
305-5 does, but hand-picked its own gates and never asked `scope_basis_comparable`, so a
preparer re-declaring one line from Scope 2 to Scope 3 was published as a 48% reduction.

Every test here drives the real app over HTTP on the database `scripts.init_db` builds
(tests/claims_util.py). Each refusal has a control that varies ONLY the cause — the unit
on one row, whether a late bill was uploaded, whether the period has any activity — and
the control's figures are derived by hand from the catalogue values below.
"""
import pytest

from tests.claims_util import (  # noqa: F401  (api, claims_template: fixtures)
    api, claims_template, GAS_KG_PER_KWH, ELEC_KG_PER_KWH, WASTE_KG_PER_KG,
    CAR_KG_PER_KM, FLIGHT_KG_PER_PKM,
)

GAS_KG = 10_000 * GAS_KG_PER_KWH          # 1,832 kg
ELEC_KG = 10_000 * ELEC_KG_PER_KWH        # 1,700 kg
FY25 = ("FY25", "2025-01-01", "2025-12-31")
FY26 = ("FY26", "2026-01-01", "2026-12-31")


def _gas_and_electricity(year, elec_unit="kWh"):
    """10,000 kWh of gas and 10,000 of electricity. 'kg' on the electricity row is a unit
    no electricity factor takes, so the engine EXCLUDES the row (unmapped)."""
    return [(f"{year}-06-01", "gas", "", 10_000, "kWh", "GB"),
            (f"{year}-06-01", "electricity", "", 10_000, elec_unit, "GB")]


# --- SBTi v1: the trajectory -----------------------------------------------------------

def _sbti(api, name, *, base_unit="kWh", current_unit="kWh"):
    o = api.org(name)
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload(_gas_and_electricity(2025, base_unit), "fy25.csv")
    base = o.run(fy25)
    tid = o.target(base, 2025)
    o.upload(_gas_and_electricity(2026, current_unit), "fy26.csv")
    cur = o.run(fy26)
    return o, tid, cur


def test_sbti_trajectory_is_refused_over_a_partial_current_run(api):
    o, tid, cur = _sbti(api, "PartialCurrent", current_unit="kg")
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    # Pinned so the test fails loudly if the fixture stops producing the distortion: the
    # base year is the complete 3.53 t, and the current run is missing its electricity.
    assert r["base"]["base_emissions_tco2e"] == pytest.approx((GAS_KG + ELEC_KG) / 1000)
    assert r.get("trajectory") is None, f"a trajectory over a partial run: {r['trajectory']}"
    assert r["ok"] is False
    assert any("current run is PARTIAL" in b for b in r["blockers"]), r["blockers"]


def test_sbti_trajectory_over_the_complete_run_is_the_control(api):
    """Same organisation shape, the row computed: the trajectory is produced, and it says
    what the partial run hid — FY26 equals the base year, so the target is OFF track."""
    o, tid, cur = _sbti(api, "CompleteCurrent")
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert r["ok"] is True, r["blockers"]
    base_t = (GAS_KG + ELEC_KG) / 1000                       # 3.53 t
    allowed_t = base_t * (1 - 0.42 * (2026 - 2025) / (2030 - 2025))  # 3.2347 t
    t = r["trajectory"]
    assert t["actual_tco2e"] == pytest.approx(base_t)
    assert t["pathway_allowed_tco2e"] == pytest.approx(allowed_t)
    assert t["on_track"] is False
    assert t["reduction_vs_base_pct"] == pytest.approx(0.0)


def test_sbti_refuses_a_partial_base_run(api):
    """The base run sets every allowance on the pathway. Missing its electricity, it put
    the base year at 1.83 t where the organisation emitted 3.53 t."""
    o, tid, cur = _sbti(api, "PartialBase", base_unit="kg")
    alone = o.get("/reports/sbti", target_id=tid)
    assert alone["ok"] is False
    assert any("base run is PARTIAL" in b for b in alone["blockers"]), alone["blockers"]
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert r.get("trajectory") is None
    assert any("base run is PARTIAL" in b for b in r["blockers"]), r["blockers"]
    assert len([b for b in r["blockers"] if "base run is PARTIAL" in b]) == 1, \
        "the base run's refusal is one fact and must be stated once"


@pytest.mark.parametrize("late_bill", [True, False], ids=["late_bill", "control"])
def test_sbti_trajectory_is_refused_over_a_current_run_the_product_flags_stale(api, late_bill):
    """A second FY26 gas bill arrives after the current run: FY26 really emitted 5.36 t,
    the run says 3.53 t, and the trajectory was placed on the smaller figure."""
    o, tid, cur = _sbti(api, f"StaleCurrent{late_bill}")
    if late_bill:
        o.upload([("2026-11-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    assert o.get("/results/summary", run_id=cur)["coverage"]["stale"] is late_bill
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    if late_bill:
        assert r.get("trajectory") is None, f"a trajectory over superseded figures: {r}"
        assert any("current run is STALE" in b for b in r["blockers"]), r["blockers"]
    else:
        assert r["trajectory"]["actual_tco2e"] == pytest.approx((GAS_KG + ELEC_KG) / 1000)
        assert not any("STALE" in b for b in r["blockers"]), r["blockers"]


def test_sbti_refuses_a_change_of_scope_basis(api):
    """T2: the FY26 electricity line re-declared Scope 3, the base year's left to the
    category rules. Physical consumption is identical, so this 1+2 target has made no
    progress at all; the trajectory reported 48% of it."""
    o = api.org("ScopeRedeclared")
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload(_gas_and_electricity(2025), "fy25.csv")
    tid = o.target(o.run(fy25), 2025)
    o.upload(_gas_and_electricity(2026), "fy26.csv")
    o.post("/activities/scope", scope="3", source_file="fy26.csv", category="electricity")
    cur = o.run(fy26)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert r.get("trajectory") is None, f"a scope re-declaration as progress: {r['trajectory']}"
    assert r["ok"] is False
    assert any("declared by the preparer" in b and "category rules" in b
               for b in r["blockers"]), r["blockers"]


# --- SBTi V2: the significance test --------------------------------------------------

def _v2(api, name, car_unit):
    """Waste (cat 5), flights (cat 6) and 600,000 km of car travel (cat 7). 'kg' on the
    car row is a unit the car factor cannot take, so the row is excluded. Cat 3 is
    screened out as not material: declared not applicable beside a gas bill, it is a
    screen the completeness gate refuses (B9, upstream fuel exists)."""
    o = api.org(name)
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB"),
              ("2025-06-01", "waste", "landfill_msw", 10_000, "kg", "GB"),
              ("2025-06-01", "flight", "short_haul_economy", 10_000, "pkm", "Global"),
              ("2025-06-01", "car", "average", 600_000, car_unit, "GB")])
    o.ghgp("waste", 5)
    o.ghgp("car", 7)
    o.screen(fy, included=(5, 6, 7))
    return o, o.run(fy)


def test_sbti_v2_significance_is_refused_over_a_partial_run(api):
    o, run = _v2(api, "V2Partial", "kg")
    sig = o.get("/reports/sbti_v2", run_id=run)["significance"]
    assert sig["determinable"] is False, (
        f"significance determined over a run missing its largest category: {sig}")
    assert sig["denominator_tco2e"] is None
    assert "PARTIAL" in sig["reason"]


def test_sbti_v2_significance_over_the_complete_run_is_the_control(api):
    o, run = _v2(api, "V2Complete", "km")
    sig = o.get("/reports/sbti_v2", run_id=run)["significance"]
    assert sig["determinable"] is True, sig
    waste_t = 10_000 * WASTE_KG_PER_KG / 1000                # 4.8 t, cat 5
    flight_t = 10_000 * FLIGHT_KG_PER_PKM / 1000             # 1.45 t, cat 6
    car_t = 600_000 * CAR_KG_PER_KM / 1000                           # 102.6 t, cat 7
    assert sig["denominator_tco2e"] == pytest.approx(waste_t + flight_t + car_t)  # 108.83
    # Cat 7 is 94.3% of 108.83 t; cat 5 is 4.4% and cat 6 1.3%, both under the 5% line.
    assert sig["significant"] == [7]


@pytest.mark.parametrize("late_bill", [True, False], ids=["late_bill", "control"])
def test_sbti_v2_significance_is_refused_over_a_run_the_product_flags_stale(api, late_bill):
    """A late gas bill does not move Scope 3, but the run no longer measures its period:
    the 5% test reads the run's inventory, and that inventory is superseded."""
    o, run = _v2(api, f"V2Stale{late_bill}", "km")
    if late_bill:
        o.upload([("2025-11-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    sig = o.get("/reports/sbti_v2", run_id=run)["significance"]
    if late_bill:
        assert sig["determinable"] is False, f"significance over superseded figures: {sig}"
        assert sig["denominator_tco2e"] is None
        assert "STALE" in sig["reason"]
    else:
        assert sig["determinable"] is True, sig
        assert sig["significant"] == [7]


@pytest.mark.parametrize("elec_unit", ["kg", "kWh"], ids=["partial", "control"])
def test_sbti_v2_category_is_refused_over_a_partial_run(api, elec_unit):
    """The A.1 high-income test reads the run's Scope 1 + 2. 60 GWh of electricity
    excluded on a unit put the group at 1.83 t and called it Category B; it emitted
    10,200.15 t, over the 10,000 t line, and is Category A."""
    o = api.org(f"V2Category{elec_unit}")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB"),
              ("2025-06-01", "electricity", "", 60_000_000, elec_unit, "GB")])
    run = o.run(fy)
    cat = o.get("/reports/sbti_v2", run_id=run, turnover_eur=10_000_000, fte=100,
                high_income_country=True)["company_category"]
    if elec_unit == "kg":
        assert cat["determinable"] is False and cat["category"] is None, cat
        assert any("PARTIAL" in b for b in cat.get("run_integrity_blockers", [])), cat
    else:
        scope12_t = (GAS_KG + 60_000_000 * ELEC_KG_PER_KWH) / 1000      # 10,200.15 t
        assert scope12_t >= 10_000
        assert cat["determinable"] is True and cat["category"] == "A", cat


# --- ISO 14068 neutrality and the removals statement ----------------------------------

def _claim_org(api, name, rows, *, removal_t=1.0):
    o = api.org(name)
    fy = o.period(*FY25)
    o.upload(rows)
    o.post("/removals", removal_category="technological", method="dac", scope="1",
           quantity_tco2e=removal_t, quantification_method="metered",
           monitoring_method="continuous CO2 flow metering", expected_durability_years=10_000,
           reporting_period_id=fy, as_of_date="2025-12-31")
    return o, fy


def test_neutrality_is_refused_over_a_partial_run(api):
    o, fy = _claim_org(api, "NeutralPartial", _gas_and_electricity(2025, "kg"))
    run = o.run(fy)
    o.retire_credit(run, 2.0, serial="PURO-NP-1")
    n = o.get("/reports/neutrality", run_id=run)
    # The partial run total (gas only, 1.83 t) is below the 2.0 t retired; the true gross
    # is 3.53 t, so "neutral" was a claim over the missing electricity.
    assert o.get("/results/summary", run_id=run)["total_co2e"] == pytest.approx(GAS_KG)
    assert n["neutral"] is None, "a neutrality verdict over a partial inventory"
    assert n["gross_tco2e"] is None and n["residual_tco2e"] is None
    assert n["iso14068_conformant_claim"] is not True
    assert n.get("disclosure_ready") is False and n["claim_supportable"] is False
    assert any("PARTIAL" in b for b in n.get("blockers", [])), n.get("blockers")


def test_neutrality_over_the_complete_run_is_the_control(api):
    o, fy = _claim_org(api, "NeutralComplete", _gas_and_electricity(2025))
    run = o.run(fy)
    o.retire_credit(run, 2.0, serial="PURO-NC-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["gross_tco2e"] == pytest.approx((GAS_KG + ELEC_KG) / 1000)      # 3.53 t
    assert n["residual_tco2e"] == pytest.approx((GAS_KG + ELEC_KG) / 1000 - 2.0)  # 1.53
    assert n["neutral"] is False
    assert n.get("disclosure_ready") is True and n.get("blockers") == [], n.get("blockers")


def test_the_removals_statement_is_refused_over_a_partial_run(api):
    o, fy = _claim_org(api, "RemovalsPartial", _gas_and_electricity(2025, "kg"))
    run = o.run(fy)
    j = o.get("/reports/removals", run_id=run)
    assert j["disclosure_ready"] is False, (
        f"a removals statement over a partial gross ({j['gross_emissions_kg']} kg)")
    assert any("PARTIAL" in b for b in j["blockers"]), j["blockers"]
    # The exported statement is the same statement: its builder asks the same question.
    csv = o.c.get("/export/removals", params={"run_id": run, "format": "csv"}, headers=o.h)
    assert csv.status_code == 200, csv.text
    assert "PARTIAL" in csv.text, csv.text[:2000]


def test_the_removals_statement_over_the_complete_run_is_the_control(api):
    o, fy = _claim_org(api, "RemovalsComplete", _gas_and_electricity(2025))
    run = o.run(fy)
    j = o.get("/reports/removals", run_id=run)
    assert j["disclosure_ready"] is True, j["blockers"]
    assert j["gross_emissions_kg"] == pytest.approx(GAS_KG + ELEC_KG)               # 3,531
    assert j["net_emissions_after_removals_kg"] == pytest.approx(GAS_KG + ELEC_KG - 1000.0)


@pytest.mark.parametrize("late_bill", [True, False], ids=["late_bill", "control"])
def test_a_claim_is_refused_over_a_run_the_product_flags_stale(api, late_bill):
    """A second FY25 gas bill arrives after the run: the period really emitted 3.66 t,
    the run says 1.83 t, and 2.0 t of credits were retired against the smaller figure."""
    o, fy = _claim_org(api, f"Stale{late_bill}",
                       [("2025-06-01", "gas", "", 10_000, "kWh", "GB")], removal_t=0.5)
    run = o.run(fy)
    o.retire_credit(run, 2.0, serial=f"PURO-ST-{late_bill}")
    if late_bill:
        o.upload([("2025-11-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    assert o.get("/results/summary", run_id=run)["coverage"]["stale"] is late_bill
    n = o.get("/reports/neutrality", run_id=run)
    rm = o.get("/reports/removals", run_id=run)
    if late_bill:
        assert n["neutral"] is None, "a neutrality verdict over superseded figures"
        assert any("STALE" in b for b in n.get("blockers", [])), n.get("blockers")
        assert rm["disclosure_ready"] is False
        assert any("STALE" in b for b in rm["blockers"]), rm["blockers"]
    else:
        assert n["neutral"] is True                    # 2.0 t retired against 1.83 t
        assert n["residual_tco2e"] == pytest.approx(GAS_KG / 1000 - 2.0)   # -0.17
        assert n.get("disclosure_ready") is True, n.get("blockers")
        assert rm["disclosure_ready"] is True, rm["blockers"]
        assert rm["net_emissions_after_removals_kg"] == pytest.approx(GAS_KG - 500.0)


def test_neutrality_is_refused_over_a_run_that_covered_nothing(api):
    """T7: a period with no activity data computes a run 'complete' at 0 of 0 activities,
    total 0.0. That is an absence of data; `0.0 <= tolerance` read it as neutral, and one
    token credit made it 'conformant'."""
    o = api.org("NothingMeasured")
    fy = o.period(*FY25)
    run = o.run(fy)
    n = o.get("/reports/neutrality", run_id=run)
    assert n["neutral"] is None, "neutral over an inventory that measured nothing"
    assert n.get("disclosure_ready") is False
    assert any("ZERO activities" in b for b in n.get("blockers", [])), n.get("blockers")
    # A 0.0 gross is the absence read as a figure, and the requirements checklist counted
    # it as "Quantified GHG footprint for the subject: present".
    assert n["gross_tco2e"] is None
    c = o.get("/compliance/neutrality", run_id=run)
    footprint = next(r for r in c["requirements"] if r.get("field") == "gross_tco2e")
    assert footprint["status"] == "missing", footprint
    o.retire_credit(run, 0.001, serial="PURO-ZERO-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["iso14068_conformant_claim"] is not True
    assert n["neutral"] is None


def test_an_empty_run_control_with_one_row_computed(api):
    o = api.org("OneRowMeasured")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "electricity", "", 10_000, "kWh", "GB")])
    run = o.run(fy)
    n = o.get("/reports/neutrality", run_id=run)
    assert n["gross_tco2e"] == pytest.approx(ELEC_KG / 1000)                  # 1.7 t
    assert n["neutral"] is False and n.get("disclosure_ready") is True, n.get("blockers")
    c = o.get("/compliance/neutrality", run_id=run)
    footprint = next(r for r in c["requirements"] if r.get("field") == "gross_tco2e")
    assert footprint["status"] == "present", footprint


# --- GRI 305-5: the shared cross-run gate covers BOTH runs ----------------------------

@pytest.mark.parametrize("base_unit", ["kg", "kWh"], ids=["partial_base", "control"])
def test_cross_run_gates_refuse_a_partial_base_run(api, base_unit):
    """Identical physical consumption in FY25 and FY26, so the true 305-5 reduction is 0.
    A base run missing its electricity reported an INCREASE of 1.7 t as ready."""
    o = api.org(f"Gri{base_unit}")
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload(_gas_and_electricity(2025, base_unit), "fy25.csv")
    o.upload(_gas_and_electricity(2026), "fy26.csv")
    o.screen(fy25)
    o.screen(fy26)
    base, cur = o.run(fy25), o.run(fy26)
    g = o.get("/reports/gri", run_id=cur, base_run_id=base, intensity_denominator=1,
              intensity_denominator_period_days=365)
    refused = [b for b in g["blockers"] if b.startswith("305-5") and "base run is PARTIAL" in b]
    if base_unit == "kg":
        assert g["disclosure_ready"] is False
        assert refused, g["blockers"]
    else:
        assert g["disclosure_ready"] is True, g["blockers"]
        assert not refused
        assert g["gri_305_5_reductions"]["reduction_location_based_tco2e"] == pytest.approx(0.0)


# --- The gate on its own: the negative control -------------------------------------------

def test_the_run_integrity_gate_is_silent_on_a_sound_run_and_fires_on_each_cause(api):
    """Each refusal on its own cause, and nothing on a sound run: a gate that refused
    every run would pass every test above. `live=False` asks only the frozen questions,
    so a stale run passes it — that split is what lets ISO 14064-2 keep a frozen
    scenario while a claim made today refuses the same run."""
    from app.models import CalculationRun
    from app.services.run_integrity import run_integrity_gate
    o = api.org("GateControl")
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    fy27 = o.period("FY27", "2027-01-01", "2027-12-31")
    o.upload(_gas_and_electricity(2025), "fy25.csv")
    o.upload(_gas_and_electricity(2027, "kg"), "fy27.csv")
    sound, empty, partial = o.run(fy25), o.run(fy26), o.run(fy27)
    legacy = o.run(fy25)

    def gate(run_id, live=True):
        s = api.Session()
        try:
            return run_integrity_gate(s, s.get(CalculationRun, run_id), label="x",
                                      quantity="q", live=live)
        finally:
            s.close()

    def one(reasons, needle):
        assert len(reasons) == 1 and needle in reasons[0], reasons
        return reasons

    assert gate(sound) == [] and gate(sound, live=False) == []
    e = one(gate(empty), "ZERO activities")
    assert gate(empty, live=False) == e
    p = one(gate(partial), "PARTIAL")
    assert "unmapped=1" in p[0] and gate(partial, live=False) == p

    o.upload([("2025-11-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    one(gate(sound), "STALE")
    assert gate(sound, live=False) == [], "a frozen question answered from live data"

    # A run stamped under an older fingerprint scheme: whether it is current cannot be
    # determined, which is a refusal, never a pass. No endpoint writes one, so the stamp
    # is set directly.
    s = api.Session()
    try:
        s.get(CalculationRun, legacy).activities_fingerprint = "v1:deadbeef"
        s.commit()
    finally:
        s.close()
    one(gate(legacy), "cannot be determined")
    assert gate(legacy, live=False) == []

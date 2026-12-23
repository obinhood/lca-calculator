"""SBTi Corporate Net-Zero Standard V2.0.

The tests that matter most are the ones guarding against the CONSULTATION DRAFTS,
because most secondary reporting describes them and they differ materially from
the final text approved 11 June 2026. Three premises circulating widely are wrong,
and building any of them would make this engine reject a conformant company:
there is no dual Scope 2 target, there is no Category C, and "zero-carbon
electricity" is not a V2.0 term.

The other load-bearing test is the denominator: 5% of scope 3 categories 1-14,
minimum boundary PLUS the WTW uplift. Getting it wrong moves categories across the
significance line in either direction.
"""
import pytest

from app.services.sbti_v2 import (
    CATEGORY_A_FTE, CATEGORY_A_TURNOVER_EUR, DENOMINATOR_CATEGORIES,
    EXCLUSION_CONDITIONS, GENERATOR_MAX_AGE_YEARS, LCE_KG_CO2_PER_KWH,
    LCE_KG_CO2_PER_KWH_FROM_2035, SBTI_V2_EFFECTIVE, SCOPE2_TARGET_TYPES,
    SIGNIFICANCE_THRESHOLD, company_category, is_low_carbon, lce_threshold,
    recalculation_triggers, scope2_target_conformance, significance,
    target_boundary, validate_exclusion, version_applicability,
)


# --- guards against the consultation drafts ----------------------------------

def test_there_is_no_dual_scope_2_target_requirement():
    """THE most-repeated error. C12.2 offers 'either of the following options' —
    one target suffices. The location-based + market-based pair was in the drafts
    and was dropped; requiring it would reject conformant companies."""
    # Category B, so C12.4 (which can require an absolute target of Category A) is out.
    r = scope2_target_conformance(["LCE_ALIGNMENT"], company_cat="B", coverage_pct=100.0)
    assert r["conformant"] is True
    assert r["dual_target_required"] is False
    assert "dropped" in r["dual_target_note"]

    r2 = scope2_target_conformance(["ABSOLUTE_EMISSIONS_REDUCTION"], coverage_pct=100.0)
    assert r2["conformant"] is True


def test_there_is_no_category_c():
    """V2.0 defines exactly two company categories."""
    big = company_category(turnover_eur=500_000_000)
    small = company_category(turnover_eur=1_000_000, fte=10)
    assert big["category"] == "A"
    assert small["category"] == "B"
    assert "no Category C" in big["note"]


def test_zero_carbon_electricity_is_not_a_v2_term():
    """The Standard says LOW-carbon and defines it numerically."""
    r = is_low_carbon(0.03, 2027)
    assert r["low_carbon"] is True
    assert "not a" in r["note"] and "V2.0 term" in r["note"]


def test_the_old_67_percent_coverage_floor_is_not_carried_forward():
    """A company whose every category is under 5% legitimately owes zero Scope 3
    target categories. Nothing backstops the removed rule."""
    tiny_spread = {c: 100.0 for c in range(1, 15)}     # each is 1/14 = 7.1%
    r = significance({c: 1.0 for c in range(1, 15)} | {1: 1.0})
    assert r["no_aggregate_floor"] is True
    assert "67%" in r["no_aggregate_floor_note"]


# --- the denominator ----------------------------------------------------------

def test_category_15_is_excluded_from_the_denominator():
    """Cat 15 is carved out to the Financial Institutions standard. Including it
    shrinks every share and silently drops categories below the line."""
    with_15 = significance({1: 100.0, 2: 100.0, 15: 100_000.0})
    assert with_15["denominator_tco2e"] == pytest.approx(200.0)
    assert with_15["category_15_excluded_tco2e"] == pytest.approx(100_000.0)
    assert set(with_15["significant"]) == {1, 2}


def test_the_denominator_is_categories_one_to_fourteen():
    assert DENOMINATOR_CATEGORIES == tuple(range(1, 15))
    r = significance({c: 10.0 for c in range(1, 16)})
    assert r["denominator_tco2e"] == pytest.approx(140.0)


def test_above_minimum_boundary_emissions_leave_the_denominator():
    """C5.6.b removes them."""
    r = significance({1: 200.0, 2: 100.0},
                     outside_minimum_boundary_tco2e={1: 100.0})
    assert r["denominator_tco2e"] == pytest.approx(200.0)
    assert r["excluded_above_minimum_boundary_tco2e"] == {1: 100.0}


def test_the_wtw_uplift_stays_in_the_denominator():
    """THE asymmetry, and the easiest thing to get wrong. WTW is mandatory ON TOP
    of the minimum boundary and fn21 explicitly keeps it in the denominator, while
    every other above-boundary amount is removed."""
    r = significance({4: 100.0}, wtw_uplift_tco2e={4: 50.0})
    assert r["denominator_tco2e"] == pytest.approx(150.0)
    assert "WTW" in r["denominator_basis"]


def test_the_threshold_is_five_percent():
    assert SIGNIFICANCE_THRESHOLD == 0.05
    r = significance({1: 5.0, 2: 95.0})
    assert 1 in r["significant"] and 2 in r["significant"]
    r2 = significance({1: 4.9, 2: 95.1})
    assert 1 not in r2["significant"]


def test_an_empty_inventory_refuses_rather_than_reporting_none_significant():
    r = significance({})
    assert r["determinable"] is False
    assert "cannot be determined" in r["reason"]


# --- exclusions ---------------------------------------------------------------

def test_a_sub_threshold_category_needs_no_justification():
    """Demanding a reason for every excluded category inverts the rule."""
    r = significance({1: 96.0, 2: 4.0})
    assert 2 not in r["significant"]
    assert "NO justification" in r["sub_threshold_note"]


@pytest.mark.parametrize("cond", EXCLUSION_CONDITIONS)
def test_every_declared_exclusion_condition_is_accepted(cond):
    r = validate_exclusion({
        "exclusion_condition": cond, "why_it_applies": "documented reason",
        "excluded_emissions_tco2e": 10.0,
        "planned_mitigation_actions": "supplier engagement programme",
    }, denominator_tco2e=1000.0)
    assert r["conformant"] is True, cond
    assert r["excluded_emissions_pct_of_scope3_1_14"] == pytest.approx(1.0)


def test_an_exclusion_outside_the_closed_list_is_refused():
    r = validate_exclusion({
        "exclusion_condition": "WE_FOUND_IT_HARD", "why_it_applies": "x",
        "excluded_emissions_tco2e": 1.0, "planned_mitigation_actions": "y",
    }, denominator_tco2e=100.0)
    assert r["conformant"] is False
    assert any("closed" in p for p in r["problems"])


@pytest.mark.parametrize("missing", [
    "why_it_applies", "excluded_emissions_tco2e", "planned_mitigation_actions"])
def test_every_c14_3_field_is_required(missing):
    e = {"exclusion_condition": "CAT_7_EMPLOYEE_COMMUTING_ENTIRE",
         "why_it_applies": "x", "excluded_emissions_tco2e": 1.0,
         "planned_mitigation_actions": "y"}
    e.pop(missing)
    r = validate_exclusion(e, denominator_tco2e=100.0)
    assert r["conformant"] is False
    assert any(missing in p for p in r["problems"])


def test_a_non_conformant_exclusion_does_not_shrink_the_target_boundary():
    """Otherwise an invalid justification would silently remove a category."""
    sig = significance({1: 50.0, 2: 50.0})
    r = target_boundary(sig, exclusions=[{
        "category": 2, "exclusion_condition": "NOT_A_REAL_CONDITION",
        "why_it_applies": "x", "excluded_emissions_tco2e": 1.0,
        "planned_mitigation_actions": "y"}], covered_categories=[1])
    assert r["conformant"] is False
    assert 2 in r["missing_categories"]
    assert r["non_conformant_exclusions"]


def test_a_conformant_exclusion_excuses_its_category():
    sig = significance({1: 50.0, 7: 50.0})
    r = target_boundary(sig, exclusions=[{
        "category": 7, "exclusion_condition": "CAT_7_EMPLOYEE_COMMUTING_ENTIRE",
        "why_it_applies": "no influence test required for commuting",
        "excluded_emissions_tco2e": 50.0,
        "planned_mitigation_actions": "hybrid working policy"}],
        covered_categories=[1])
    assert r["conformant"] is True
    assert r["excused_by_conformant_exclusion"] == [7]


def test_a_boundary_missing_a_significant_category_is_non_conformant():
    sig = significance({1: 50.0, 2: 50.0})
    r = target_boundary(sig, covered_categories=[1])
    assert r["conformant"] is False and r["missing_categories"] == [2]


# --- recalculation ------------------------------------------------------------

def test_a_category_crossing_the_threshold_triggers_recalculation():
    """C8.3, and the trigger an engine that computes significance once will miss."""
    base = significance({1: 96.0, 2: 4.0})
    now = significance({1: 90.0, 2: 10.0})
    r = recalculation_triggers(base, now)
    assert r["recalculation_required"] is True
    up = [t for t in r["triggers"] if t["trigger"] == "category_crossed_above_threshold"]
    assert up and up[0]["categories"] == [2]


def test_a_category_falling_below_the_threshold_also_triggers():
    base = significance({1: 90.0, 2: 10.0})
    now = significance({1: 96.0, 2: 4.0})
    r = recalculation_triggers(base, now)
    down = [t for t in r["triggers"] if t["trigger"] == "category_fell_below_threshold"]
    assert down and down[0]["categories"] == [2]


def test_a_five_percent_scope_variation_triggers():
    sig = significance({1: 100.0})
    r = recalculation_triggers(sig, sig, scope_variation={"1": 0.06})
    assert r["recalculation_required"] is True
    assert any(t["trigger"] == "scope_variation" for t in r["triggers"])


def test_a_small_variation_does_not_trigger():
    sig = significance({1: 100.0})
    r = recalculation_triggers(sig, sig, scope_variation={"1": 0.01, "2": -0.02})
    assert r["recalculation_required"] is False


def test_a_withheld_crossing_test_never_reads_as_no_recalculation():
    """C8.3's triggers are independent. Where a significance set is not determinable the
    crossing test alone is withheld: a per-scope trigger that fires still requires the
    recalculation, and with nothing firing the answer is None, never False."""
    refused = significance({1: 50.0}, inventoried={1})        # categories 2-14 unscreened
    ok = significance({1: 100.0})
    assert refused["determinable"] is False and refused["denominator_tco2e"] is None
    for base, cur in ((refused, ok), (ok, refused)):
        r = recalculation_triggers(base, cur)
        assert r["recalculation_required"] is None, r
        assert r.get("determinable") is False, r
        assert r.get("significance_crossing", {}).get("tested") is False, r
        assert r.get("blockers") and all("significance is not determinable" in b
                                         for b in r["blockers"]), r
        r = recalculation_triggers(base, cur, scope_variation={"1": 0.06})
        assert r["recalculation_required"] is True and r.get("determinable") is True, r
        assert [t["trigger"] for t in r["triggers"]] == ["scope_variation"]
        assert r["significance_crossing"]["tested"] is False and r["blockers"] == []
    r = recalculation_triggers(ok, ok, scope_variation={"1": 0.01})
    assert r["recalculation_required"] is False and r.get("determinable") is True, r
    assert r.get("significance_crossing") == {"tested": True, "blockers": []}, r


def test_a_scope3_measured_at_zero_is_a_set_the_crossing_test_compares():
    """A screen that decided every category and measured nothing is a fact, not an
    unknown (denominator 0.0, never None): nothing is significant in it. Two such years
    cross nothing; a category that appears from zero crosses the line."""
    zero = significance({}, inventoried=set(range(1, 16)))
    assert zero["determinable"] is False and zero["denominator_tco2e"] == 0.0
    r = recalculation_triggers(zero, zero)
    assert r["recalculation_required"] is False and r.get("determinable") is True, r
    r = recalculation_triggers(zero, significance({1: 100.0}))
    assert r["recalculation_required"] is True, r
    assert [(t["trigger"], t["categories"]) for t in r["triggers"]] == [
        ("category_crossed_above_threshold", [1])]


# --- low-carbon electricity ---------------------------------------------------

def test_the_lce_threshold_tightens_in_2035():
    assert lce_threshold(2027) == LCE_KG_CO2_PER_KWH == 0.048
    assert lce_threshold(2034) == 0.048
    assert lce_threshold(2035) == LCE_KG_CO2_PER_KWH_FROM_2035 == 0.024
    assert lce_threshold(2040) == 0.024


@pytest.mark.parametrize("intensity,year,expected", [
    (0.048, 2027, True), (0.049, 2027, False),
    (0.030, 2035, False), (0.024, 2035, True),
])
def test_low_carbon_is_a_numeric_per_generator_test(intensity, year, expected):
    assert is_low_carbon(intensity, year)["low_carbon"] is expected


def test_low_carbon_cannot_be_assumed_from_a_technology_label():
    r = is_low_carbon(None, 2027)
    assert r["determinable"] is False
    assert "technology label" in r["reason"]


# --- Scope 2 conformance ------------------------------------------------------

@pytest.mark.parametrize("t", SCOPE2_TARGET_TYPES)
def test_each_permitted_scope2_target_type_is_conformant(t):
    assert scope2_target_conformance([t], company_cat="B",
                                     coverage_pct=100.0)["conformant"] is True


def test_an_unknown_scope2_target_type_is_refused():
    r = scope2_target_conformance(["RENEWABLE_PERCENTAGE"], coverage_pct=100.0)
    assert r["conformant"] is False
    assert any("unknown" in p for p in r["problems"])


def test_no_scope2_target_is_non_conformant():
    r = scope2_target_conformance([], coverage_pct=100.0)
    assert r["conformant"] is False


def test_partial_scope2_coverage_is_non_conformant():
    r = scope2_target_conformance(["LCE_ALIGNMENT"], coverage_pct=80.0)
    assert r["conformant"] is False
    assert any("100%" in p for p in r["problems"])


def test_high_growth_category_a_must_use_absolute_reduction():
    """C12.4 — an LCE alignment target may only be additional."""
    r = scope2_target_conformance(["LCE_ALIGNMENT"], company_cat="A",
                                  projected_electricity_growth=0.35,
                                  coverage_pct=100.0)
    assert r["conformant"] is False
    assert r["absolute_reduction_forced_by_growth"] is True
    assert any("C12.4" in p for p in r["problems"])


def test_high_growth_with_absolute_reduction_is_conformant():
    r = scope2_target_conformance(
        ["ABSOLUTE_EMISSIONS_REDUCTION", "LCE_ALIGNMENT"], company_cat="A",
        projected_electricity_growth=0.35, coverage_pct=100.0)
    assert r["conformant"] is True


def test_category_b_is_not_forced_by_growth():
    r = scope2_target_conformance(["LCE_ALIGNMENT"], company_cat="B",
                                  projected_electricity_growth=0.35,
                                  coverage_pct=100.0)
    assert r["conformant"] is True


def test_ambition_comes_from_the_location_based_inventory():
    r = scope2_target_conformance(["LCE_ALIGNMENT"], coverage_pct=100.0)
    assert "LOCATION-BASED" in r["ambition_basis_note"]
    assert "never set ambition" in r["ambition_basis_note"]


# --- company categorisation ---------------------------------------------------

def test_turnover_alone_reaches_category_a():
    assert company_category(turnover_eur=CATEGORY_A_TURNOVER_EUR)["category"] == "A"


def test_headcount_alone_reaches_category_a():
    assert company_category(fte=CATEGORY_A_FTE)["category"] == "A"


def test_high_income_emissions_route_to_category_a():
    r = company_category(scope12_tco2e=15_000, high_income_country=True,
                         turnover_eur=1_000_000, fte=50)
    assert r["category"] == "A"
    assert any("high-income" in b for b in r["basis"])


def test_high_income_two_of_three_size_tests():
    r = company_category(turnover_eur=60_000_000, fte=300,
                         balance_sheet_eur=10_000_000, high_income_country=True)
    assert r["category"] == "A"


def test_one_of_three_size_tests_is_not_enough():
    r = company_category(turnover_eur=60_000_000, fte=100,
                         balance_sheet_eur=10_000_000, high_income_country=True)
    assert r["category"] == "B"


def test_undeclared_high_income_country_refuses_when_it_decides_the_category():
    """An UNDECLARED country is not a low-income one.

    `high_income_country` arrives as None when the caller never said. Reading that as
    False deleted the whole high-income route to Category A, so a group that already
    meets an A.1 high-income criterion came back determinable: True, category: "B" on a
    question nobody had answered — the exemption this function exists to refuse, reached
    through an absent input rather than an absent figure.
    """
    # The emissions route is decisive.
    r = company_category(scope12_tco2e=15_000, turnover_eur=1_000_000, fte=50)
    assert r["determinable"] is False and r["category"] is None, r
    assert r["high_income_criterion_already_met"]
    assert "high-income country was not supplied" in r["reason"]
    # The two-of-three size route is decisive.
    r = company_category(turnover_eur=60_000_000, fte=300, balance_sheet_eur=10_000_000)
    assert r["determinable"] is False and r["category"] is None, r
    # Each would have been Category A had the country been declared high-income.
    assert company_category(scope12_tco2e=15_000, turnover_eur=1_000_000, fte=50,
                            high_income_country=True)["category"] == "A"
    assert company_category(turnover_eur=60_000_000, fte=300,
                            balance_sheet_eur=10_000_000,
                            high_income_country=True)["category"] == "A"


def test_declared_non_high_income_country_is_an_answer_not_a_gap():
    """False is a DECLARATION. Only None is the missing input, and they must not merge."""
    for kw in (dict(scope12_tco2e=15_000, turnover_eur=1_000_000, fte=50),
               dict(turnover_eur=60_000_000, fte=300, balance_sheet_eur=10_000_000)):
        r = company_category(high_income_country=False, **kw)
        assert r["determinable"] is True and r["category"] == "B", r


def test_undeclared_high_income_country_still_answers_when_it_cannot_decide():
    """Over-refusal guard: the flag is gated only where it changes the outcome.

    Where no high-income route could fire the answer is B whatever the country is, and
    where turnover or FTE already reached Category A that branch is never entered.
    Refusing these would withhold an answer the missing flag cannot change.
    """
    # One of three size tests is not enough, so the route cannot fire either way.
    r = company_category(turnover_eur=60_000_000, fte=100, balance_sheet_eur=10_000_000)
    assert r["determinable"] is True and r["category"] == "B", r
    # Nothing near any threshold.
    r = company_category(turnover_eur=1_000_000, fte=10)
    assert r["determinable"] is True and r["category"] == "B", r
    # Category A already settled on a universal test.
    assert company_category(turnover_eur=CATEGORY_A_TURNOVER_EUR)["category"] == "A"
    assert company_category(fte=CATEGORY_A_FTE)["category"] == "A"


def test_categorisation_refuses_with_no_inputs():
    """Defaulting to B would exempt a large company from criteria that bind only A."""
    r = company_category()
    assert r["determinable"] is False
    assert "exempt a large company" in r["reason"]


def test_categorisation_states_it_is_assessed_on_the_group():
    r = company_category(turnover_eur=500_000_000)
    assert "consolidated group" in r["assessed_on"]
    assert "two most recent" in r["assessed_on"]


# --- version applicability ----------------------------------------------------

def test_v2_effective_date():
    assert SBTI_V2_EFFECTIVE == "2027-02-01"
    assert version_applicability("2027-06-01")["v2_in_force_for_period"] is True
    assert version_applicability("2026-06-01")["v2_in_force_for_period"] is False


def test_version_is_not_treated_as_a_single_switch():
    """Several V2.0 innovations are back-ported into V1, so a boolean mis-routes."""
    r = version_applicability("2027-01-01")
    assert "back-ported" in r["note"]


def test_the_v1_cutoff_is_configuration_not_a_hardcoded_assumption():
    r = version_applicability("2027-01-01", v1_cutoff="2028-01-31")
    assert r["v1_submission_cutoff"] == "2028-01-31"
    assert "disagree" in r["cutoff_note"]


def test_an_undated_period_yields_no_verdict():
    assert version_applicability(None)["v2_in_force_for_period"] is None


# --- endpoints ----------------------------------------------------------------

@pytest.fixture
def env():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from fastapi.testclient import TestClient
    from app.database import Base
    from app import main as main_mod
    from app.models import (ActivityRecord, EmissionFactor, Organisation,
                            ReportingPeriod, Scope3CategoryDeclaration)
    from app.services.calc import compute_co2e

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine)

    def override_get_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
    client = TestClient(main_mod.app)
    key = client.post("/organisations", params={"name": "A"}).json()["api_key"]
    hdr = {"X-API-Key": key}

    seed = TestingSession()
    org = seed.query(Organisation).filter(Organisation.name == "A").one()
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="purchased_goods", subcategory="", unit="kg",
                       gwp_set="AR6", value=2.0, method_type="average_data")
    seed.add(f); seed.commit(); seed.refresh(f)
    for cat, qty in ((1, 100000.0), (4, 20000.0), (6, 1000.0)):
        seed.add(ActivityRecord(organisation_id=org.id, date="2027-06-01",
                                category="purchased_goods", subcategory="",
                                description="d", quantity=qty, unit="kg", geo="GB",
                                factor_id=f.id, scope="3", ghgp_category=cat,
                                mapping_basis="exact", mapping_status="approved"))
    # The screen the run freezes: every run freezes fifteen rows, and a category left
    # undeclared is not inventoried, so significance is only answered over a screen.
    period = ReportingPeriod(organisation_id=org.id, label="FY27", start_date="2027-01-01",
                             end_date="2027-12-31", frozen=False)
    seed.add(period); seed.commit(); seed.refresh(period)
    for c in range(1, 16):
        kw = (dict(status="included", method_description="Supplier invoices x factor.")
              if c in (1, 4, 6) else
              dict(status="not_applicable", justification="No such activity in the "
                   "reporting entity's operations for the period."))
        seed.add(Scope3CategoryDeclaration(organisation_id=org.id,
                                           reporting_period_id=period.id, category=c,
                                           screened_at="2027-06-30", updated_at="2027-06-30",
                                           **kw))
    seed.commit()
    compute_co2e(seed, org.id, reporting_period_id=period.id)
    seed.close()
    yield client, hdr
    main_mod.app.dependency_overrides.clear()


def test_report_endpoint_computes_significance(env):
    client, hdr = env
    body = client.get("/reports/sbti_v2", headers=hdr,
                      params={"turnover_eur": 500_000_000}).json()
    assert body["company_category"]["category"] == "A"
    sig = body["significance"]
    assert sig["determinable"] is True
    assert 1 in sig["significant"] and 4 in sig["significant"]
    assert 6 not in sig["significant"]        # under 5%
    assert sig["no_aggregate_floor"] is True


@pytest.mark.parametrize("params,bad", [
    ({"turnover_eur": "nan"}, "turnover_eur"),
    ({"turnover_eur": "nan", "fte": 300}, "turnover_eur"),
    ({"turnover_eur": "-inf"}, "turnover_eur"),
    ({"turnover_eur": "inf"}, "turnover_eur"),
    ({"balance_sheet_eur": "nan", "turnover_eur": 100_000_000, "fte": 300},
     "balance_sheet_eur"),
    ({"turnover_eur": -5}, "turnover_eur"),
    ({"balance_sheet_eur": -1}, "balance_sheet_eur"),
    ({"fte": -3}, "fte"),
])
def test_company_figures_that_are_not_figures_are_refused(env, params, bad):
    """Every A.1 test is `value >= threshold` and NaN >= anything is False, so a NaN
    turnover read as a small company: determinable Category B on a number that says
    nothing. With 300 FTE beside it, the high-income route lost the size test the NaN
    stood in for. A negative turnover, balance sheet or headcount is no size either."""
    client, hdr = env
    r = client.get("/reports/sbti_v2", headers=hdr, params=params)
    assert r.status_code == 400, (params, r.status_code, r.text[:300])
    assert bad in r.json()["detail"]


def test_company_figures_at_zero_are_answered(env):
    """Control: zero is a measured size, under every threshold, and the scope 1+2 route
    cannot fire on a run with no Scope 1 or 2 lines, so the country cannot decide it."""
    client, hdr = env
    r = client.get("/reports/sbti_v2", headers=hdr,
                   params={"turnover_eur": 0, "fte": 0, "balance_sheet_eur": 0})
    assert r.status_code == 200, r.text
    cat = r.json()["company_category"]
    assert cat["determinable"] is True and cat["category"] == "B", cat


def test_scope2_conformance_endpoint(env):
    client, hdr = env
    r = client.post("/sbti_v2/scope2_conformance", headers=hdr,
                    params={"target_types": "LCE_ALIGNMENT", "coverage_pct": 100,
                            "company_category": "B"})
    assert r.status_code == 200
    assert r.json()["conformant"] is True
    assert r.json()["dual_target_required"] is False


def test_scope2_endpoint_rejects_category_c(env):
    client, hdr = env
    r = client.post("/sbti_v2/scope2_conformance", headers=hdr,
                    params={"target_types": "LCE_ALIGNMENT", "company_category": "C"})
    assert r.status_code == 400
    assert "no Category C" in r.json()["detail"]


# --- The significance denominator over a scope the engine GUESSED --------------------
# `_scope3_by_category` buckets every line frozen as scope "3", and an activity category
# outside SCOPE_RULES is defaulted to Scope 3. So a run whose categories all miss that
# dict reports its WHOLE inventory as scope 3 category emissions: the 5% test and the
# C14.1 target boundary get a denominator built from emissions that are not Scope 3.

def test_sbti_v2_refuses_a_significance_denominator_it_guessed(db):
    """Reverting the gate in sbti_v2_report must fail this."""
    from tests.scope3_util import assumed_scope_run, ASSUMED_CATEGORIES
    from app.reports.sbti_v2 import sbti_v2_report, _scope3_by_category
    org, run = assumed_scope_run(db)

    # The distortion being refused, stated first so the test fails loudly if the
    # fixture ever stops producing it: the entire inventory is in one Scope 3 category.
    by_cat, _unassigned = _scope3_by_category(db, run)
    assert sum(by_cat.values()) > 0.0

    r = sbti_v2_report(db, run, turnover_eur=1e7, fte=50)
    sig = r["significance"]
    assert sig["determinable"] is False, \
        f"significance was determined over a guessed scope split: {sig}"
    # UNKNOWN, not measured-at-zero. The two must stay distinguishable: a declared run
    # with no value chain legitimately reports 0.0 here (pinned below).
    assert sig["denominator_tco2e"] is None
    assert sig["significant"] == []
    _b = sig.get("scope_declaration_blockers") or []
    assert _b, f"refused without naming the scope assumption: {sig}"
    for cat in ASSUMED_CATEGORIES:
        assert cat in _b[0], f"{cat} was assumed but is not named in the refusal"
    assert sig["assumed_scope3_by_category"], sig
    # The verdict derived from it must fall with it, not stand on its own.
    assert r["target_boundary"]["determinable"] is False
    assert r["target_boundary"]["conformant"] is False
    # Guard against testing the wrong gate: the fixture discharges the GHGP Scope 3
    # category gate on purpose, whose own remedy clears it while leaving Scope 2 at 0.0.
    assert not any("ghgp_category" in b for b in _b)


def test_sbti_v2_still_determines_significance_when_every_scope_is_known(db):
    """Negative control. A gate that refuses this refuses everything.

    NOT `declared_scope_run`: every line there is correctly Scope 1 or Scope 2, so
    categories 1-14 total zero and significance is already non-determinable for its own
    legitimate reason — which would make this control pass while proving nothing.
    """
    from tests.scope3_util import declared_scope_run_with_scope3
    from app.reports.sbti_v2 import sbti_v2_report
    org, run = declared_scope_run_with_scope3(db)
    r = sbti_v2_report(db, run, turnover_eur=1e7, fte=50)
    sig = r["significance"]
    assert sig["determinable"] is True, sig
    assert sig["denominator_tco2e"] > 0.0
    assert sig["significant"], "a real Scope 3 category vanished from the screen"
    assert "scope_declaration_blockers" not in sig
    assert r["scope_declaration"]["blockers"] == []
    # The derived verdict is produced too, not merely left non-refused, over a stated
    # boundary. With none supplied it is undeterminable, never "covers nothing".
    assert r["target_boundary"]["determinable"] is False
    assert r["target_boundary"]["covered_categories"] is None
    tb = sbti_v2_report(db, run, turnover_eur=1e7, fte=50,
                        covered_categories=[])["target_boundary"]
    assert tb["determinable"] is True
    assert tb["significant_categories"] == sig["significant"]
    assert tb["missing_categories"] == sig["significant"]


def test_sbti_v2_keeps_unknown_distinct_from_measured_at_zero(db):
    """A declared run with no value chain is a DIFFERENT fact from a guessed split.

    Both are non-determinable; only one is the scope gate's doing. Collapsing them would
    hide the remedy — screen the value chain vs declare the scope — behind one message.
    """
    from tests.scope3_util import declared_scope_run
    from app.reports.sbti_v2 import sbti_v2_report
    org, run = declared_scope_run(db)
    sig = sbti_v2_report(db, run, turnover_eur=1e7, fte=50)["significance"]
    assert sig["determinable"] is False
    # Measured at zero -> 0.0, and NOT attributed to the scope gate.
    assert sig["denominator_tco2e"] == 0.0
    assert "scope_declaration_blockers" not in sig
    assert "total zero" in sig["reason"]


def test_sbti_v2_company_category_refuses_only_where_it_reads_the_guessed_inventory(db):
    """The A.1 high-income test is the ONE place company_category reads the inventory.

    `_scope12_tco2e` sums scope IN ("1","2"); on a guessed split that is a sum over zero
    rows, so SQL SUM returns NULL and the "scope 1+2 >= 10,000 tCO2e" test cannot fire —
    a company that is Category A falls through to B, which is the exact exemption
    company_category's docstring says it refuses. Every OTHER corner must be untouched,
    or the gate is refusing answers the guess never reached.
    """
    from tests.scope3_util import assumed_scope_run, declared_scope_run_with_scope3
    from app.reports.sbti_v2 import sbti_v2_report

    seq = iter(range(100))

    def cat(maker, **kw):
        # A fresh org per corner: organisations.name is UNIQUE, and each corner needs its
        # own run anyway so one corner's lines cannot reach another's.
        org, run = maker(db, name=f"Corner{next(seq)}")
        return sbti_v2_report(db, run, **kw)["company_category"]

    small = dict(turnover_eur=1e7, fte=50)
    big = dict(turnover_eur=5e8, fte=50)          # Category A on turnover alone

    # The one cell that rests on the guess.
    c = cat(assumed_scope_run, high_income_country=True, **small)
    assert c["determinable"] is False and c["category"] is None, c
    assert c["scope_declaration_blockers"]

    # Category A already settled by turnover: reached before that branch, so unaffected.
    assert cat(assumed_scope_run, high_income_country=True, **big)["category"] == "A"
    # A DECLARED non-high-income country excludes the branch that reads the figure, so
    # the answer stands even though the split was guessed.
    assert cat(assumed_scope_run, high_income_country=False, **small)["category"] == "B"
    assert cat(assumed_scope_run, high_income_country=False, **big)["category"] == "A"
    # An UNDECLARED one does not exclude it: with the country unknown AND the Scope 1 + 2
    # figure assumed away, neither half of the A.1 emissions test is known.
    c = cat(assumed_scope_run, high_income_country=None, **small)
    assert c["determinable"] is False and c["category"] is None, c
    # ...but a Category A already settled by turnover is still reached first.
    assert cat(assumed_scope_run, high_income_country=None, **big)["category"] == "A"
    # A declared split answers in every corner.
    for hic in (True, False, None):
        assert cat(declared_scope_run_with_scope3, high_income_country=hic,
                   **small)["category"] == "B"
        assert cat(declared_scope_run_with_scope3, high_income_country=hic,
                   **big)["category"] == "A"


def test_sbti_v2_recalculation_does_not_fall_out_of_a_refusal(db):
    """C8.3 must not read "no recalculation is due" off a refused significance.

    `recalculation_triggers` runs its crossing test only when BOTH significance results
    are determinable, so without the scope gate here a refused `sig` yields zero triggers
    and the block stamps determinable: True / recalculation_required: False over it.
    """
    from tests.scope3_util import assumed_scope_run
    from app.reports.sbti_v2 import sbti_v2_report
    org, run = assumed_scope_run(db)
    r = sbti_v2_report(db, run, turnover_eur=1e7, fte=50, base_run=run)
    rec = r["recalculation"]
    assert rec is not None
    assert rec["determinable"] is False, \
        f"C8.3 answered over a guessed scope split: {rec}"
    assert rec["blockers"], rec
    assert any("ASSUMED" in b for b in rec["blockers"]), rec["blockers"]
    assert "recalculation_required" not in rec

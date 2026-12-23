"""An ISO 14068 neutrality claim covers a stated period, the whole footprint, and only
credits that can compensate it — and it never certifies what it did not test.

T9: the assessment ran over a run not scoped to any reporting period (a multi-year total
presented as the claim's) and its payload named no period at all.
T8: `iso14068_conformant_claim` came back True while "reductions before credits" — a
criterion the SPA said the report tests — was never evaluated, and credit vintages of
2099 and 1990 were accepted without a word though the module promised vintage warnings.
T10: the gross left out the PCAF financed emissions the same run evaluated, silently.
T16: `residual_tco2e` was set twice, so the 9-decimal residual a within-tolerance warning
describes was overwritten by a 6-decimal 0.0.

All through the real app over HTTP (tests/claims_util.py). Gas is 0.184 kgCO2e/kWh, so
10,000 kWh is 1.84 t.
"""
import pathlib
import re

import pytest

from tests.claims_util import (  # noqa: F401  (api, claims_template: fixtures)
    api, claims_template, GAS_KG_PER_KWH, WASTE_KG_PER_KG,
)

GROSS_T = 10_000 * GAS_KG_PER_KWH / 1000          # 1.84 t
FY25 = ("FY25", "2025-01-01", "2025-12-31")


def _scoped(api, name, rows=None):
    o = api.org(name)
    fy = o.period(*FY25)
    o.upload(rows or [("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    return o, o.run(fy)


# --- T9: the claim period ---------------------------------------------------------------

def test_a_neutrality_claim_over_an_unscoped_run_is_refused(api):
    """Two years of gas, no reporting period: the 3.68 t 'gross' is a two-year total."""
    o = api.org("Unscoped")
    o.upload([("2024-06-01", "gas", "", 10_000, "kWh", "GB"),
              ("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    run = o.run()
    o.retire_credit(run, 4.0, serial="PURO-U-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert o.get("/results/summary", run_id=run)["total_co2e"] == pytest.approx(
        2 * GROSS_T * 1000)
    assert n["neutral"] is None, "a neutrality verdict over a multi-year total"
    assert n["gross_tco2e"] is None, "a two-year total presented as the claim's gross"
    assert n.get("disclosure_ready") is False and n["claim_supportable"] is False
    assert any("NOT scoped to a reporting period" in b for b in n.get("blockers", [])), \
        n.get("blockers")
    assert n.get("claim_period", "absent") is None


def test_a_scoped_claim_states_its_period(api):
    o, run = _scoped(api, "Scoped")
    n = o.get("/reports/neutrality", run_id=run)
    p = n.get("claim_period") or {}
    assert (p.get("label"), p.get("start_date"), p.get("end_date")) == FY25
    assert p.get("days") == 365
    assert not any("reporting period" in b for b in n.get("blockers", ["absent"])), n


# --- T8: vintage -------------------------------------------------------------------------

@pytest.mark.parametrize("vintage,blocks,warns", [
    (2026, True, False),     # mitigation after the claim period cannot compensate it
    (2019, False, True),     # 6 years before the period starts: past the review window
    (2020, False, False),    # exactly 5 years before: inside it
    (2025, False, False),    # the control: the claim year itself
    (None, True, False),     # unknown: cannot be shown NOT to post-date the period
])
def test_credit_vintage_is_checked_against_the_claim_period(api, vintage, blocks, warns):
    o, run = _scoped(api, f"Vintage{vintage}")
    o.retire_credit(run, 2.0, vintage=vintage, serial=f"PURO-V-{vintage}")
    n = o.get("/reports/neutrality", run_id=run)
    vb = [b for b in n.get("blockers", []) if "vintage" in b]
    vw = [w for w in n["claim_warnings"] if "vintage" in w]
    assert bool(vb) is blocks, (vintage, vb)
    assert bool(vw) is warns, (vintage, vw)
    if blocks:
        assert n["claim_supportable"] is False and n["disclosure_ready"] is False
    crit = (n.get("iso14068_conformance") or {}).get("criteria", {}).get(
        "credit_vintage_within_claim_period", "absent")
    assert crit is (None if vintage is None else not blocks), crit


# --- T8: conformance never claims an untested criterion ---------------------------------

def test_conformance_is_not_determined_while_reduction_is_not_evaluated(api):
    """Removal credits, CCP-approved, retired against this run, vintage in the period,
    covering the whole residual: everything this assessment CAN test passes. It cannot
    test whether the organisation reduced first, so it may not say 'conformant'."""
    o, run = _scoped(api, "AllButReduction")
    o.retire_credit(run, 2.0, serial="PURO-C-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["neutral"] is True and n.get("disclosure_ready") is True, n.get("blockers")
    assert n["iso14068_conformant_claim"] is None, (
        "conformant while 'reductions before credits' was never evaluated")
    conf = n.get("iso14068_conformance") or {}
    assert conf.get("criteria", {}).get("reductions_before_credits", "absent") is None
    assert "reduc" in conf["reason"].lower()
    # Every criterion the assessment did evaluate passed.
    assert all(v is True for k, v in conf["criteria"].items()
               if k != "reductions_before_credits"), conf


def test_a_failed_criterion_still_answers_false(api):
    o, run = _scoped(api, "Avoidance")
    o.retire_credit(run, 2.0, ctype="avoidance", ccp=False, serial="VCS-A-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["iso14068_conformant_claim"] is False
    assert (n.get("iso14068_conformance") or {}).get("criteria", {}).get(
        "no_avoidance_credits", "absent") is False


def test_the_spa_blurb_does_not_claim_the_reduction_test():
    src = pathlib.Path("frontend/src/frameworks.ts").read_text()
    entry = src[src.index('key: "neutrality"'):]
    blurb = re.search(r'blurb:\s*"([^"]+)"', entry).group(1)
    assert "not" in blurb and "reduc" in blurb.lower(), blurb
    assert not blurb.startswith("Tests a neutrality claim: reduce first"), blurb


# --- T10: financed emissions ------------------------------------------------------------

def _position(o):
    """One business loan: 10m of a 100m denominator in an investee emitting 900 t Scope 1
    and 100 t Scope 2, so the attributed (financed) emissions are 0.1 x 1,000 = 100 t."""
    o.post("/finance/positions", investee_name="SteelCo", asset_class="business_loans",
           currency="GBP", outstanding_amount=10_000_000, attribution_denominator=100_000_000,
           investee_scope1_tco2e=900, investee_scope2_tco2e=100, as_of_date="2025-12-31")


def test_the_gross_includes_the_financed_emissions_the_run_evaluated(api):
    o = api.org("Bank")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    _position(o)
    run = o.run(fy)
    o.retire_credit(run, 2.0, serial="PURO-B-1")
    n = o.get("/reports/neutrality", run_id=run)
    financed_t = 10_000_000 / 100_000_000 * (900 + 100)          # 100 t
    assert n.get("financed_emissions_included_tco2e") == pytest.approx(financed_t)
    assert n["gross_tco2e"] == pytest.approx(GROSS_T + financed_t)  # 101.84 t
    assert n["neutral"] is False                                    # 2 t against 101.84 t
    assert "INCLUDED" in n.get("financed_emissions_basis", "")


def test_without_a_portfolio_the_basis_says_financed_was_not_evaluated(api):
    o, run = _scoped(api, "NoPortfolio")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["gross_tco2e"] == pytest.approx(GROSS_T)
    assert n.get("financed_emissions_included_tco2e", "absent") is None
    assert "not evaluated" in n.get("financed_emissions_basis", "")


def test_category_15_declared_twice_refuses_the_gross(api):
    """Cat 15 through BOTH an activity line and a PCAF portfolio: adding them double
    counts the investee, and leaving either out omits one declaration."""
    o = api.org("BankDoubleDeclared")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB"),
              ("2025-06-01", "waste", "landfill_msw", 1_000, "kg", "GB")])
    o.ghgp("waste", 15)
    _position(o)
    run = o.run(fy)
    n = o.get("/reports/neutrality", run_id=run)
    assert n["neutral"] is None
    assert any("Category 15" in b for b in n.get("blockers", [])), n.get("blockers")
    assert n.get("financed_emissions_included_tco2e", "absent") is None


# --- T16: one residual ------------------------------------------------------------------

def test_the_residual_shown_is_the_one_the_tolerance_warning_describes(api):
    o, run = _scoped(api, "WithinTolerance")
    o.retire_credit(run, GROSS_T - 1e-9, serial="PURO-T-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["neutral_within_tolerance_only"] is True
    assert any("WITHIN TOLERANCE" in w for w in n["claim_warnings"])
    # 1.84 - (1.84 - 1e-9) = 1e-9 t, which rounds to 0.0 at six decimals.
    assert n["residual_tco2e"] > 0, "the residual the warning describes was rounded away"
    assert n["residual_tco2e"] == pytest.approx(1e-9, rel=1e-3)

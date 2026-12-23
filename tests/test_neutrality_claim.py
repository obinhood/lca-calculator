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

All through the real app over HTTP (tests/claims_util.py). Gas is 0.18316 kgCO2e/kWh, so
10,000 kWh is 1.83 t.
"""
import pathlib
import re

import pytest

from tests.claims_util import (  # noqa: F401  (api, claims_template: fixtures)
    api, claims_template, ELEC_KG_PER_KWH, GAS_KG_PER_KWH, WASTE_KG_PER_KG,
)

GROSS_T = 10_000 * GAS_KG_PER_KWH / 1000          # 1.83 t
FY25 = ("FY25", "2025-01-01", "2025-12-31")


def _scoped(api, name, rows=None):
    o = api.org(name)
    fy = o.period(*FY25)
    o.upload(rows or [("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    return o, o.run(fy)


# --- T9: the claim period ---------------------------------------------------------------

def test_a_neutrality_claim_over_an_unscoped_run_is_refused(api):
    """Two years of gas, no reporting period: the 3.66 t 'gross' is a two-year total."""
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
    assert n["gross_tco2e"] == pytest.approx(GROSS_T + financed_t)  # 101.83 t
    assert n["neutral"] is False                                    # 2 t against 101.83 t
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
    # 1.8316 - (1.8316 - 1e-9) = 1e-9 t, which rounds to 0.0 at six decimals.
    assert n["residual_tco2e"] > 0, "the residual the warning describes was rounded away"
    assert n["residual_tco2e"] == pytest.approx(1e-9, rel=1e-3)


# --- Round 4 fix-up: credits stay with the period they were retired for -----------------

def test_credits_retired_for_a_period_count_toward_its_recomputation(api):
    """2.0 t retired against FY25 run #1. A late FY25 bill makes #1 STALE, which refuses
    the claim and says to recompute. The recomputation used to count NO credits — they
    were applied to #1, and a retired credit cannot be retired again (409) — so the
    printed remedy cost the preparer every credit retired for the period."""
    o = api.org("CreditsFollow")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    first = o.run(fy)
    o.retire_credit(first, 2.0, serial="PURO-F-1")
    o.upload([("2025-11-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    refused = o.get("/reports/neutrality", run_id=first)
    assert refused["neutral"] is None                                     # refused: stale
    # The printed remedy, made exactly as printed: the period, the GWP set, and where the
    # new run is passed.
    m = re.search(r"POST /calculate/run with reporting_period_id=(\d+) and gwp_set=(AR\d)\)"
                  r", then pass the new run as run_id", " ".join(refused["blockers"]))
    assert m and int(m.group(1)) == fy, refused["blockers"]
    second = o.post("/calculate/run", reporting_period_id=fy, gwp_set=m.group(2))["run"]["id"]
    n = o.get("/reports/neutrality", run_id=second)
    assert n["gross_tco2e"] == pytest.approx(2 * GROSS_T)                  # 3.66 t
    assert n["credits_applied_tco2e"] == pytest.approx(2.0), n["credits"]
    assert [c["applied_to_run_id"] for c in n["credits"]] == [first]
    assert n["residual_tco2e"] == pytest.approx(2 * GROSS_T - 2.0)        # 1.66 t
    assert n["neutral"] is False
    o.retire_credit(second, 2.0, serial="PURO-F-2")
    n = o.get("/reports/neutrality", run_id=second)
    assert n["credits_applied_tco2e"] == pytest.approx(4.0)
    assert n["residual_tco2e"] == pytest.approx(2 * GROSS_T - 4.0)        # -0.34 t
    assert n["neutral"] is True and n["disclosure_ready"] is True, n["blockers"]


def test_a_credit_retired_for_another_period_or_no_period_does_not_count(api):
    """The control: only a recomputation of the SAME reporting period shares its credits.
    A FY24 retirement compensates FY24, and an unscoped run states no period at all."""
    o = api.org("CreditsStay")
    fy24, fy25 = o.period("FY24", "2024-01-01", "2024-12-31"), o.period(*FY25)
    o.upload([("2024-06-01", "gas", "", 10_000, "kWh", "GB"),
              ("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    o.retire_credit(o.run(fy24), 2.0, vintage=2024, serial="PURO-S-24")
    unscoped = o.run()
    o.retire_credit(unscoped, 2.0, serial="PURO-S-U")
    n = o.get("/reports/neutrality", run_id=o.run(fy25))
    assert n["credits_applied_tco2e"] == 0.0 and n["credits"] == []
    assert n["neutral"] is False
    # The unscoped run's own claim is refused (no period), and it says where its credits
    # stand: they cannot follow to a period's claim.
    u = o.get("/reports/neutrality", run_id=unscoped)
    assert any("PURO-S-U" in w and "cannot count toward" in w
               for w in u["claim_warnings"]), u["claim_warnings"]


def test_esrs_e1_7_counts_the_credits_the_neutrality_claim_counts(api):
    """One FY25 with two current runs, AR6 with 1.0 t retired against it and AR5 with
    1.5 t. The claim over either run counted the period's 2.5 t while ESRS E1-7 counted
    1.0 and 1.5 by run id: two disclosures of one ledger disagreeing with no
    recomputation involved."""
    o = api.org("TwoGwpRunsOnePeriod")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB")])
    ar6 = o.post("/calculate/run", reporting_period_id=fy, gwp_set="AR6")["run"]["id"]
    ar5 = o.post("/calculate/run", reporting_period_id=fy, gwp_set="AR5")["run"]["id"]
    o.retire_credit(ar6, 1.0, serial="PURO-G-6")
    o.retire_credit(ar5, 1.5, serial="PURO-G-5")
    for run in (ar6, ar5):
        n = o.get("/reports/neutrality", run_id=run)
        e7 = o.get("/reports/esrs_e1", run_id=run, net_revenue_millions=10,
                   revenue_period_days=365)["e1_7_removals_and_credits"]
        assert n["credits_applied_tco2e"] == pytest.approx(2.5), n
        assert e7["credits_retired_total_tco2e"] == pytest.approx(2.5), (run, e7)
        assert e7["purchased_credits"]["credit_count"] == 2, e7


def test_a_missing_vintage_refusal_does_not_send_the_preparer_to_a_dead_end(api):
    """The refusal said a vintage is recorded 'when it is registered: POST /credits with
    vintage_year'. For a credit already registered and retired, that call cannot help:
    re-registering its serial is a conflict and re-retiring it is a conflict, and no route
    amends a credit. The refusal stands — an unknown vintage cannot pass the gate — but it
    must say there is no remedy in this API rather than print one."""
    o, run = _scoped(api, "NoVintageRemedy")
    cid = o.retire_credit(run, 2.0, vintage=None, serial="PURO-NV-1")
    again = o.c.post("/credits", headers=o.h, params=dict(
        registry="puro", quantity_tco2e=2.0, credit_type="removal", ccp_approved=True,
        serial_number="PURO-NV-1", vintage_year=2025))
    assert again.status_code == 409
    assert o.c.post(f"/credits/{cid}/retire", headers=o.h,
                    params={"run_id": run}).status_code == 409
    n = o.get("/reports/neutrality", run_id=run)
    b = next(x for x in n["blockers"] if "no vintage" in x)
    assert "no route" in b and "cannot be added after registration" in b, b
    assert n["claim_supportable"] is False


# --- Round 4 fix-up: the warnings say what the payload says ------------------------------

def test_the_not_neutral_warning_shows_the_residual_the_payload_states(api):
    """1e-7 t short of a 1.83 t gross is NOT neutral (the tolerance is 1.83e-9 t), and
    the key says 1e-07; the warning printed it at six decimals as '0.0 tCO2e residual'."""
    o, run = _scoped(api, "ShortBy1e7")
    o.retire_credit(run, GROSS_T - 1e-7, serial="PURO-R-1")
    n = o.get("/reports/neutrality", run_id=run)
    assert n["neutral"] is False
    assert n["residual_tco2e"] == pytest.approx(1e-7, rel=1e-3)
    w = next(x for x in n["claim_warnings"] if x.startswith("NOT neutral"))
    assert f"{n['residual_tco2e']} tCO2e" in w, w


@pytest.mark.parametrize("kwh", [0, 10_000], ids=["zero_bill", "control"])
def test_a_footprint_of_zero_quantity_records_carries_no_claim(api, kwh):
    """A period whose only record is a 0 kWh bill. Ingest keeps it and asks for it to be
    verified; the run computes it as a measured 0.0 — and a neutrality claim over that
    was 'neutral' and supportable with nothing measured to neutralise, as was a removals
    statement netting removals against it. The control is the same bill at 10,000 kWh."""
    o = api.org(f"ZeroQty{kwh}")
    fy = o.period(*FY25)
    up = o.upload([("2025-06-01", "electricity", "", kwh, "kWh", "GB")])
    run = o.run(fy)
    n = o.get("/reports/neutrality", run_id=run)
    rm = o.get("/reports/removals", run_id=run)
    if kwh:
        assert n["gross_tco2e"] == pytest.approx(10_000 * ELEC_KG_PER_KWH / 1000)    # 1.7 t
        assert n["disclosure_ready"] is True, n["blockers"]
        assert rm["disclosure_ready"] is True, rm["blockers"]
        return
    assert any("Zero quantities" in i for i in up["issues"]), up["issues"]
    assert n["gross_tco2e"] == 0.0, "a measured zero is still a figure"
    assert n["claim_supportable"] is False and n["disclosure_ready"] is False
    assert any("ZERO quantity" in b for b in n["blockers"]), n["blockers"]
    assert rm["disclosure_ready"] is False
    assert any("ZERO quantity" in b for b in rm["blockers"]), rm["blockers"]


def test_a_portfolio_beside_a_zero_bill_is_a_measured_footprint(api):
    """A bank whose only activity record is a 0 kWh office bill, beside the 100 t of PCAF
    financed emissions the same run evaluated. The claim's gross is 100 t, yet both the
    claim and the removals statement were refused as resting on 'nothing having been
    measured', because the zero gate read only the activity totals. The control is the
    zero_bill case above: the same bill with no portfolio is still refused."""
    o = api.org("ZeroBillBank")
    fy = o.period(*FY25)
    o.upload([("2025-06-01", "electricity", "", 0, "kWh", "GB")])
    _position(o)
    run = o.run(fy)
    n = o.get("/reports/neutrality", run_id=run)
    rm = o.get("/reports/removals", run_id=run)
    assert n["gross_tco2e"] == pytest.approx(100.0)
    assert not any("ZERO quantity" in b for b in n["blockers"]), n["blockers"]
    assert n["disclosure_ready"] is True and n["neutral"] is False, n["blockers"]
    assert not any("ZERO quantity" in b for b in rm["blockers"]), rm["blockers"]
    assert rm["disclosure_ready"] is True, rm["blockers"]


def test_the_spa_blurb_says_conformance_is_never_shown_as_met():
    """'Shows as not determined' was only half of it: a failed criterion shows false."""
    src = pathlib.Path("frontend/src/frameworks.ts").read_text()
    entry = src[src.index('key: "neutrality"'):]
    blurb = re.search(r'blurb:\s*"([^"]+)"', entry).group(1)
    assert "never shown as met" in blurb and "not conformant" in blurb, blurb

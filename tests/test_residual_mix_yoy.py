"""The residual-mix comparability gate compares PRICING METHOD per market, not year keys.

RPT-03 (round 4). Residual mix is published per (market, year), so two ANNUAL runs never
share a key. The gate took the union of the two runs' keys and called every key present
in only one of them "priced differently" — so the same market, priced at the same
published residual mix under the same policy in both years, was refused as a
methodology change on every year-on-year pair. A second-year ESRS E1 or SECR filer that
prices residual mix could never be ready: without comparative_run_id it was told a prior
period is on file and must be supplied, and with it the comparative was refused. And
because comparative.py refuses all-or-nothing, the Scope 1 and location-based
comparatives — which no residual mix can move — were withheld with it.

What IS a methodology change, and still refused: uncovered load in the same market
priced at the grid average in one year and at a residual mix in the other (the
verifier's control: compare only shared keys and this passes, because a year priced at
the grid has no residual key at all). And then only the MARKET-based figures are
withheld; everything else in the comparative is computed.

A year's published residual mix is that year's factor, exactly as a location-based grid
factor is: 0.30 one year and 0.35 the next is the grid's residual intensity changing, not
the method. That pair is comparable.

Catalogue values: electricity 0.169972 and gas 0.18316 kgCO2e/kWh (tests/claims_util.py).
"""
import pytest

from tests.claims_util import (  # noqa: F401  (api, claims_template: fixtures)
    api, claims_template, ELEC_KG_PER_KWH, GAS_KG_PER_KWH,
)

ELEC_KWH, GAS_KWH = 12_000, 5_000
MARKET_REASON = "market-based totals are not comparable"


def _filer(api, name):
    """A second-year filer: the same electricity and gas in FY24 and FY25, every Scope 3
    category screened, an operational-control boundary."""
    o = api.org(name)
    o.consolidation()
    rows = []
    for y in (2024, 2025):
        rows += [(f"{y}-03-01", "electricity", "", ELEC_KWH, "kWh", "GB"),
                 (f"{y}-03-01", "gas", "", GAS_KWH, "kWh", "GB")]
    o.upload(rows)
    p24 = o.period("FY24", "2024-01-01", "2024-12-31")
    p25 = o.period("FY25", "2025-01-01", "2025-12-31")
    o.screen(p24)
    o.screen(p25)
    return o, p24, p25


def _esrs(o, run, comparative):
    return o.get("/reports/esrs_e1", run_id=run, net_revenue_millions=10,
                 revenue_period_days=365, comparative_run_id=comparative)


def test_the_same_published_rate_in_both_years_is_comparable(api):
    api.residual_mix("GB", 2024, 0.35)
    api.residual_mix("GB", 2025, 0.35)
    o, p24, p25 = _filer(api, "SameRate")
    r24, r25 = o.run(p24), o.run(p25)
    e = _esrs(o, r25, r24)
    assert not any(MARKET_REASON in b for b in e["blockers"]), e["blockers"]
    comp = e["e1_6_comparative"]
    assert comp["status"] == "computed", comp
    market_t = ELEC_KWH * 0.35 / 1000                         # 4.2 t in both years
    f = comp["figures"]["scope2_market_based_tco2e"]
    assert (f["current"], f["prior"]) == (pytest.approx(market_t), pytest.approx(market_t))
    assert f["change"] == pytest.approx(0.0)
    # The remedy the payload prints for a second-year filer ("supply comparative_run_id")
    # is now ACCEPTED: the statement is ready.
    assert e["disclosure_ready"] is True, e["blockers"]


def test_a_new_years_published_rate_is_that_years_factor_not_a_method_change(api):
    api.residual_mix("GB", 2024, 0.30)
    api.residual_mix("GB", 2025, 0.35)
    o, p24, p25 = _filer(api, "NewRate")
    r24, r25 = o.run(p24), o.run(p25)
    e = _esrs(o, r25, r24)
    comp = e["e1_6_comparative"]
    assert comp["status"] == "computed", comp
    f = comp["figures"]["scope2_market_based_tco2e"]
    assert f["change"] == pytest.approx(ELEC_KWH * (0.35 - 0.30) / 1000)     # +0.6 t
    assert not any(MARKET_REASON in b for b in e["blockers"]), e["blockers"]


def test_grid_to_residual_is_still_refused_but_only_for_the_market_figures(api):
    """The negative control the verifier ran: FY24 computed before any residual mix was
    on file (its GB load priced at the grid average), FY25 after a rate was loaded."""
    o, p24, p25 = _filer(api, "GridToResidual")
    r24 = o.run(p24)
    api.residual_mix("GB", 2025, 0.35)
    r25 = o.run(p25)
    e = _esrs(o, r25, r24)
    refused = [b for b in e["blockers"] if MARKET_REASON in b]
    assert refused, f"a grid-to-residual change passed as comparable: {e['blockers']}"
    assert "GB" in refused[0]
    assert e["disclosure_ready"] is False
    comp = e["e1_6_comparative"]
    assert comp["status"] == "computed", comp
    figs = comp["figures"]
    for name in ("scope2_market_based_tco2e", "total_market_based_tco2e"):
        assert figs[name]["status"] == "cannot_determine", figs[name]
        assert figs[name]["change"] is None
        assert MARKET_REASON in figs[name]["reason"]
    # Residual mix cannot move these, and they are identical in both years.
    scope1_t = GAS_KWH * GAS_KG_PER_KWH / 1000                # 0.92 t
    loc_t = ELEC_KWH * ELEC_KG_PER_KWH / 1000                 # 2.04 t
    assert figs["scope1_tco2e"]["status"] == "computed"
    assert figs["scope1_tco2e"]["current"] == pytest.approx(scope1_t)
    assert figs["scope1_tco2e"]["change"] == pytest.approx(0.0)
    assert figs["scope2_location_based_tco2e"]["current"] == pytest.approx(loc_t)
    assert figs["scope2_location_based_tco2e"]["change"] == pytest.approx(0.0)
    assert figs["total_location_based_tco2e"]["status"] == "computed"


def test_a_company_bought_and_a_new_scope_2_price_are_each_said_of_what_they_bear_on(api):
    """Every change is withheld for the purchase, which nothing clears and which blocks
    nothing; the market figures for the price too, which does block."""
    o, p24, p25 = _filer(api, "BoughtAndRepriced")
    e = o.post("/entities", name="Bought", accounting_category="subsidiary",
               equity_share_pct=100, financial_control=True, joint_financial_control=False,
               operational_control=True, in_consolidated_accounting_group=True,
               effective_from="2025-01-01")["id"]
    o.upload([("2025-04-01", "gas", "", 1_000, "kWh", "GB")], "bought.csv")
    last = max(a["id"] for a in o.get("/activities")["items"])
    o.post("/activities/entity", entity_id=e, activity_ids=str(last))
    r24 = o.run(p24)
    api.residual_mix("GB", 2025, 0.35)
    body = _esrs(o, o.run(p25), r24)
    comp = body["e1_6_comparative"]
    assert (comp["status"], comp["reason_code"]) == ("computed", "ownership_changed")
    bought = "'Bought'] joined or left the organisational boundary"
    for name, f in comp["figures"].items():
        assert (f["change"], bought in f["reason"]) == (None, True), name
        assert (MARKET_REASON in f["reason"]) is ("market" in name), name
    for blockers in (body["blockers"], comp["blockers"]):
        assert not any(bought in b for b in blockers)
        assert any(MARKET_REASON in b for b in blockers)


def test_secr_withholds_only_its_market_based_comparative(api):
    o, p24, p25 = _filer(api, "SecrGridToResidual")
    r24 = o.run(p24)
    api.residual_mix("GB", 2025, 0.35)
    r25 = o.run(p25)
    s = o.get("/reports/secr", run_id=r25, intensity_denominator=10,
              intensity_denominator_unit="GBP m", intensity_denominator_period_days=365,
              comparative_run_id=r24)
    comp = s["prior_year_comparative"]
    assert comp["status"] == "computed", comp["reason"]
    figs = comp["figures"]
    assert figs["scope2_market_based_tco2e"]["status"] == "cannot_determine"
    headline = figs["scope1_and_2_location_tco2e"]
    assert headline["status"] == "computed", headline
    assert headline["current"] == pytest.approx(
        (GAS_KWH * GAS_KG_PER_KWH + ELEC_KWH * ELEC_KG_PER_KWH) / 1000)       # 2.96 t
    assert headline["change"] == pytest.approx(0.0)


def test_location_based_target_tests_do_not_ask_the_residual_mix_gate(api):
    """SBTi V2 C8.3 tests Scope 3 significance and SBTi v1 tracks location-based lines:
    a Scope 2 residual rate can move neither, so neither may be refused over one."""
    o, p24, p25 = _filer(api, "TargetsGridToResidual")
    r24 = o.run(p24)
    api.residual_mix("GB", 2025, 0.35)
    r25 = o.run(p25)
    rc = o.get("/reports/sbti_v2", run_id=r25, base_run_id=r24)["recalculation"]
    assert not any(MARKET_REASON in b for b in rc.get("blockers", [])), rc
    assert rc["determinable"] is True, rc
    tid = o.target(r24, 2024)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=r25, current_year=2025)
    assert not any(MARKET_REASON in b for b in r["blockers"]), r["blockers"]
    loc_t = (GAS_KWH * GAS_KG_PER_KWH + ELEC_KWH * ELEC_KG_PER_KWH) / 1000      # 2.96 t
    assert r["trajectory"]["actual_tco2e"] == pytest.approx(loc_t), r["blockers"]


def test_load_with_no_market_cannot_be_paired_with_a_residual_priced_market(api):
    """Uncovered load with no market (no geo) is priced at the grid; it cannot be told
    apart from load in a market the other run priced at a residual mix, so the gate
    fails closed rather than pairing nothing and passing."""
    from app.models import CalculationRun, RunResidualMixStatement
    from app.services.residual_mix import (
        MARKET_UNKNOWN, RESIDUAL_MIX_VERSION, residual_mix_comparable)
    api.residual_mix("GB", 2024, 0.35)
    api.residual_mix("GB", 2025, 0.35)
    o, p24, p25 = _filer(api, "UnknownMarket")
    r24, r25 = o.run(p24), o.run(p25)
    s = api.Session()
    try:
        base, cur = s.get(CalculationRun, r24), s.get(CalculationRun, r25)
        assert residual_mix_comparable(s, base, cur) is None          # the control
        s.add(RunResidualMixStatement(
            run_id=r25, market_key=MARKET_UNKNOWN, year_key=2025, status="market_unknown",
            kwh_priced_at_grid=1_000.0, residual_mix_version=RESIDUAL_MIX_VERSION,
            frozen_at="2025-12-31T00:00:00+00:00"))
        s.commit()
        why = residual_mix_comparable(s, base, cur)
        assert why is not None and "no market" in why, why
    finally:
        s.close()


def test_the_withheld_figures_are_exactly_the_ones_a_pricing_change_moves(api):
    """Measured, not named. ESRS and SECR each declare which comparative figures are
    market-based; this holds the declaration to what a residual-mix pricing change
    actually MOVES. The same FY25 data computed twice — before and after a GB 2025 rate
    is on file — differs only in how uncovered load was priced, so the figures that
    differ between the two runs are exactly the ones the gate may withhold, and every
    other figure must still be differenced."""
    from app.models import CalculationRun
    from app.reports.esrs_e1 import _e1_comparative_figures
    from app.reports.secr import _secr_comparative_figures
    o, p24, p25 = _filer(api, "MeasuredMarketFigures")
    r24 = o.run(p24)
    grid25 = o.run(p25)
    api.residual_mix("GB", 2025, 0.35)
    resid25 = o.run(p25)
    s = api.Session()
    try:
        a, b = s.get(CalculationRun, grid25), s.get(CalculationRun, resid25)
        moved = {}
        for name, extract in (("esrs", _e1_comparative_figures),
                              ("secr", _secr_comparative_figures)):
            fa, fb = extract(s, a), extract(s, b)
            moved[name] = {k for k in fa if fa[k] != fb[k]}
            assert moved[name], f"{name}: the control moved nothing"   # control on the control
    finally:
        s.close()
    e = _esrs(o, resid25, r24)["e1_6_comparative"]
    secr = o.get("/reports/secr", run_id=resid25, intensity_denominator=10,
                 intensity_denominator_unit="GBP m", intensity_denominator_period_days=365,
                 comparative_run_id=r24)["prior_year_comparative"]
    for name, block in (("esrs", e), ("secr", secr)):
        figs = block.get("figures") or {}
        withheld = {k for k, f in figs.items() if f["status"] == "cannot_determine"}
        assert withheld == moved[name], (name, withheld, moved[name])
        assert figs and all(f["status"] == "computed" for k, f in figs.items()
                            if k not in moved[name]), (name, figs)


# --- Round 4 fix-up: the subtractions outside the comparative builder ------------------

def _grid_to_residual(api, name, *, residual_in_fy25):
    """FY24 computed before any residual mix is on file. With `residual_in_fy25`, a GB
    2025 rate is loaded before FY25 is computed (the methodology change); without it,
    both years price uncovered load at the grid (the control)."""
    o, p24, p25 = _filer(api, name)
    r24 = o.run(p24)
    if residual_in_fy25:
        api.residual_mix("GB", 2025, 0.35)
    return o, r24, o.run(p25)


@pytest.mark.parametrize("change", [True, False], ids=["grid_to_residual", "control"])
def test_gri_305_5_withholds_only_its_market_based_reduction(api, change):
    o, r24, r25 = _grid_to_residual(api, f"Gri305Residual{change}", residual_in_fy25=change)
    g = o.get("/reports/gri", run_id=r25, base_run_id=r24, intensity_denominator=1,
              intensity_denominator_period_days=365)
    red = g["gri_305_5_reductions"]
    # Identical data both years: the location-based reduction is 0.0 either way, and no
    # residual mix can move it, so the disclosure is not refused over one.
    assert red["reduction_location_based_tco2e"] == pytest.approx(0.0)
    assert not any(MARKET_REASON in b for b in g["blockers"]), g["blockers"]
    assert g["disclosure_ready"] is True, g["blockers"]
    if change:
        assert red["reduction_market_based_tco2e"] is None
        assert red["market_based_status"] == "cannot_determine"
        assert MARKET_REASON in red["market_based_reason"]
    else:
        assert red["reduction_market_based_tco2e"] == pytest.approx(0.0)
        assert red.get("market_based_reason") is None


@pytest.mark.parametrize("change", [True, False], ids=["grid_to_residual", "control"])
def test_iso_14064_2_withholds_only_its_market_based_reduction(api, change):
    o, r24, r25 = _grid_to_residual(api, f"IsoResidual{change}", residual_in_fy25=change)
    r = o.c.post("/reports/iso_14064_2", headers=o.h,
                 params={"baseline_run_id": r24, "project_run_id": r25, "leakage_tco2e": 0},
                 json={"baseline_justification": "The plant as it ran before the project "
                                                 "began, on the same metered sites."})
    assert r.status_code == 200, r.text
    j = r.json()
    q = j["quantification_tco2e"]
    assert not any(MARKET_REASON in b for b in j["blockers"]), j["blockers"]
    assert j["disclosure_ready"] is True, j["blockers"]
    assert q["gross_reduction_location_based"] == pytest.approx(0.0)
    assert q["net_reduction_location_based"] == pytest.approx(0.0)
    if change:
        assert (q["gross_reduction_market_based"], q["net_reduction_market_based"],
                q["is_reduction_market_based"]) == (None, None, None)
        assert q["market_based_status"] == "cannot_determine"
        assert MARKET_REASON in q["market_based_reason"]
    else:
        assert q.get("market_based_reason") is None
        assert q["gross_reduction_market_based"] == pytest.approx(0.0)
        assert q["is_reduction_market_based"] is False                  # 0.0 is no fall


def test_the_ecovadis_trend_is_not_refused_over_a_residual_mix_change(api):
    """The trend subtracts total_co2e, the location-based total: measured equal in both
    years although the market-based totals differ."""
    o, r24, r25 = _grid_to_residual(api, "EcoTrendResidual", residual_in_fy25=True)
    a = o.get("/results/summary", run_id=r24)
    b = o.get("/results/summary", run_id=r25)
    assert a["total_co2e"] == pytest.approx(b["total_co2e"])
    assert a["total_co2e_market"] != pytest.approx(b["total_co2e_market"])
    r = o.get("/reports/ecovadis", run_id=r25, baseline_run_id=r24)
    assert not any(b.startswith("trend_vs_baseline") for b in r["blockers"]), r["blockers"]
    assert r["trend_vs_baseline"]["change_tco2e"] == pytest.approx(0.0)

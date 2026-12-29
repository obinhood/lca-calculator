"""A difference between two runs is made only over two runs that still describe their data.

Round 4 fix-up. `cross_run_gates` asked each run only the FROZEN questions (partial,
empty), so a base or prior run the product itself flags STALE — a late bill for its period
uploaded after it was computed — went on being subtracted: GRI 305-5, the ESRS E1-6 and
SECR comparatives and the EcoVadis trend all published a 0.0 change where the base year's
data now shows a fall of 1.83 t, while SBTi refused the very same base. A run whose data
changed after it froze is a different fact from a run that is complete, and the remedy is
one call: recompute it.

That remedy has to be one the API accepts. The refusals printed "Recompute the run (POST
/calculate/run)", and that call — with no reporting period and the default GWP set —
computes a run no gate will ever accept as the recomputation: an unscoped run, or one
under another GWP vintage. Each refusal now names the period and the GWP set, and once a
sound recomputation exists, the request parameter that selects it. These tests FOLLOW the
printed remedy literally and check that it clears the refusal.

And the list of runs offered as a comparative is held to the same gate as the builder: a
stale or empty prior run was offered and then refused, and a prior period whose only run
was partial disappeared from the list and with it the requirement to compare at all.

Catalogue values (tests/claims_util.py): gas 0.18316, electricity 0.169972 kgCO2e/kWh.
"""
import csv
import io
import re

import pytest

from tests.claims_util import (  # noqa: F401  (api, claims_template: fixtures)
    api, claims_template, ELEC_KG_PER_KWH, GAS_KG_PER_KWH,
)

GAS_T = 10_000 * GAS_KG_PER_KWH / 1000              # 1.83 t per 10,000 kWh
ELEC_T = 10_000 * ELEC_KG_PER_KWH / 1000            # 1.70 t per 10,000 kWh
FY24 = ("FY24", "2024-01-01", "2024-12-31")
FY25 = ("FY25", "2025-01-01", "2025-12-31")
FY26 = ("FY26", "2026-01-01", "2026-12-31")
# The recompute call every currency refusal prints, read back so the test can make it.
RECOMPUTE = re.compile(r"POST /calculate/run with reporting_period_id=(\d+) and "
                       r"gwp_set=(AR\d)")


def _year(y, gas_kwh=10_000):
    return [(f"{y}-06-01", "gas", "", gas_kwh, "kWh", "GB"),
            (f"{y}-06-01", "electricity", "", 10_000, "kWh", "GB")]


def _two_years(api, name, *, late_bill):
    """FY25 and FY26 with identical consumption. With `late_bill`, a second FY25 gas bill
    (10,000 kWh) arrives AFTER the FY25 run froze: the run says 3.53 t, FY25's data now
    says 5.36 t, and FY26 is 3.53 t — a true fall of 1.83 t that the stale run reads as 0."""
    o = api.org(name)
    o.consolidation()
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload(_year(2025), "fy25.csv")
    o.upload(_year(2026), "fy26.csv")
    o.screen(fy25)
    o.screen(fy26)
    base = o.run(fy25)
    if late_bill:
        o.upload([("2025-09-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    cur = o.run(fy26)
    assert o.get("/results/summary", run_id=base)["coverage"]["stale"] is late_bill
    return o, fy25, base, cur


def _follow(o, blocker, gwp="AR6", period=None):
    """Make the recompute call the refusal printed, exactly as printed."""
    m = RECOMPUTE.search(blocker)
    assert m, f"no recompute call a client could make: {blocker}"
    if period is not None:
        assert (int(m.group(1)), m.group(2)) == (period, gwp), blocker
    return o.post("/calculate/run", reporting_period_id=int(m.group(1)),
                  gwp_set=m.group(2))["run"]["id"]


def _gri(o, cur, base):
    return o.get("/reports/gri", run_id=cur, base_run_id=base, intensity_denominator=1,
                 intensity_denominator_period_days=365)


def _esrs(o, cur, comparative=None):
    params = dict(run_id=cur, net_revenue_millions=10, revenue_period_days=365)
    if comparative is not None:
        params["comparative_run_id"] = comparative
    return o.get("/reports/esrs_e1", **params)


def _secr(o, cur, comparative):
    return o.get("/reports/secr", run_id=cur, intensity_denominator=10,
                 intensity_denominator_unit="GBP m", intensity_denominator_period_days=365,
                 comparative_run_id=comparative)


# --- GRI 305-5 ---------------------------------------------------------------------------

@pytest.mark.parametrize("late_bill", [True, False], ids=["stale_base", "control"])
def test_gri_305_5_refuses_a_stale_base_and_its_remedy_clears_it(api, late_bill):
    o, fy25, base, cur = _two_years(api, f"GriStale{late_bill}", late_bill=late_bill)
    g = _gri(o, cur, base)
    stale = [b for b in g["blockers"] if b.startswith("305-5") and "base run is STALE" in b]
    if not late_bill:
        assert g["disclosure_ready"] is True, g["blockers"]
        assert g["gri_305_5_reductions"]["reduction_location_based_tco2e"] == \
            pytest.approx(0.0)                                   # 3.53 - 3.53
        return
    assert g["disclosure_ready"] is False
    assert stale, f"a reduction against a base the product flags stale: {g['blockers']}"
    fresh = _follow(o, stale[0], period=fy25)
    # Once the recomputation exists, the refusal names it and the parameter to pass.
    named = [b for b in _gri(o, cur, base)["blockers"] if "base run is STALE" in b]
    assert named and f"base_run_id={fresh}" in named[0], named
    g = _gri(o, cur, fresh)
    assert g["disclosure_ready"] is True, g["blockers"]
    # FY25 as its data now stands: 20,000 kWh gas + 10,000 kWh electricity = 5.36 t;
    # FY26 3.53 t. The reduction is 1.83 t, not the 0.0 the stale base reported.
    assert g["gri_305_5_reductions"]["reduction_location_based_tco2e"] == \
        pytest.approx((2 * GAS_T + ELEC_T) - (GAS_T + ELEC_T))


# --- The prior-period comparatives --------------------------------------------------------

@pytest.mark.parametrize("late_bill", [True, False], ids=["stale_prior", "control"])
def test_esrs_e1_6_refuses_a_stale_prior_run(api, late_bill):
    o, fy25, prior, cur = _two_years(api, f"EsrsStale{late_bill}", late_bill=late_bill)
    e = _esrs(o, cur, prior)
    comp = e["e1_6_comparative"]
    if not late_bill:
        assert comp["status"] == "computed", comp
        assert comp["figures"]["scope1_tco2e"]["change"] == pytest.approx(0.0)
        return
    assert comp["status"] == "cannot_determine", (
        f"a year-on-year change against a prior run the product flags stale: {comp}")
    stale = [b for b in e["blockers"] if "comparative run is STALE" in b]
    assert stale, e["blockers"]
    fresh = _follow(o, stale[0], period=fy25)
    named = [b for b in _esrs(o, cur, prior)["blockers"] if "comparative run is STALE" in b]
    assert named and f"comparative_run_id={fresh}" in named[0], named
    comp = _esrs(o, cur, fresh)["e1_6_comparative"]
    assert comp["status"] == "computed", comp
    # Scope 1: FY26 1.83 t against FY25's 3.66 t as its data now stands.
    assert comp["figures"]["scope1_tco2e"]["change"] == pytest.approx(GAS_T - 2 * GAS_T)


def test_secr_refuses_a_stale_prior_run(api):
    o, fy25, prior, cur = _two_years(api, "SecrStale", late_bill=True)
    comp = _secr(o, cur, prior)["prior_year_comparative"]
    assert comp["status"] == "cannot_determine", comp
    fresh = _follow(o, next(b for b in comp["blockers"] if "STALE" in b), period=fy25)
    comp = _secr(o, cur, fresh)["prior_year_comparative"]
    head = comp["figures"]["scope1_and_2_location_tco2e"]
    assert head["change"] == pytest.approx((GAS_T + ELEC_T) - (2 * GAS_T + ELEC_T))


def test_ecovadis_refuses_a_trend_against_a_stale_baseline(api):
    o, fy25, base, cur = _two_years(api, "EcoStale", late_bill=True)
    r = o.get("/reports/ecovadis", run_id=cur, baseline_run_id=base)
    assert any(b.startswith("trend_vs_baseline") and "baseline run is STALE" in b
               for b in r["blockers"]), r["blockers"]


# --- The reporting run's own currency, asked once ----------------------------------------

_BLOCKERS = {
    "gri": lambda o, cur, base: _gri(o, cur, base)["blockers"],
    "esrs_e1": lambda o, cur, base: _esrs(o, cur, base)["blockers"],
    "secr": lambda o, cur, base: _secr(o, cur, base)["blockers"],
    "ecovadis": lambda o, cur, base: o.get("/reports/ecovadis", run_id=cur,
                                           baseline_run_id=base)["blockers"],
    # Reports over one run. The first four wrote their own "recompute first", ETS and ESOS
    # "run is STALE — recompute"; TCFD and CSDDD repeat what IFRS S2 refuses.
    **{key: (lambda o, cur, base, _path=path, _extra=extra: o.get(
        f"/reports/{_path}", run_id=cur, **_extra)["blockers"])
       for key, path, extra in [
           ("cdp", "cdp", {}), ("issb_s2", "issb_s2", {}), ("sb253", "sb253", {}),
           ("scope3_inventory", "scope3_inventory", {}),
           ("ets_mrv", "ets_mrv", {"scheme": "UK ETS"}), ("esos", "esos", {})]},
    "tcfd": lambda o, cur, base: o.get("/reports/tcfd", run_id=cur)[
        "metrics_and_targets_b_quantitative_blockers"],
    "csddd": lambda o, cur, base: o.get("/reports/csddd", run_id=cur)[
        "article_22_carbon_inputs"]["ghg_inventory"]["blockers"],
}


@pytest.mark.parametrize("report", sorted(_BLOCKERS))
def test_a_stale_reporting_run_is_refused_once_with_a_call_that_clears_it(api, report):
    """A second FY26 gas bill after the FY26 run froze; the FY25 base is sound. Each
    report refused its own run with 'recompute first', naming no call, and the pair's
    gate refused the same staleness a second time with a different remedy."""
    o = api.org(f"StaleReporting{report}")
    o.consolidation()
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload(_year(2025), "fy25.csv")
    o.upload(_year(2026), "fy26.csv")
    o.screen(fy25)
    o.screen(fy26)
    base, cur = o.run(fy25), o.run(fy26)
    o.upload([("2026-09-01", "gas", "", 10_000, "kWh", "GB")], "late26.csv")
    stale = [b for b in _BLOCKERS[report](o, cur, base) if "STALE" in b]
    assert len(stale) == 1, stale
    assert "then pass the new run as run_id" in stale[0], stale
    fresh = _follow(o, stale[0], period=fy26)
    named = [b for b in _BLOCKERS[report](o, cur, base) if "STALE" in b]
    assert len(named) == 1 and f"pass run_id={fresh}" in named[0], named
    assert not [b for b in _BLOCKERS[report](o, fresh, base) if "STALE" in b]


def test_the_summary_of_a_stale_run_names_the_call_that_replaces_it(api):
    """Every report, the dashboard and the text report print `coverage.warning`. It ended
    "re-run /calculate/run": made as printed, that call computes an UNSCOPED run over both
    years, which is no recomputation of FY26 and leaves the warning where it was."""
    o = api.org("StaleSummary")
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload(_year(2025), "fy25.csv")
    o.upload(_year(2026), "fy26.csv")
    cur = o.run(fy26)
    o.upload([("2026-09-01", "gas", "", 10_000, "kWh", "GB")], "late26.csv")

    def said(run):
        return o.get("/results/summary", run_id=run)["coverage"]["warning"]
    assert "now 3 activities vs 2 at run time" in said(cur)
    assert "then pass the new run as run_id" in said(cur), said(cur)
    fresh = _follow(o, said(cur), period=fy26)
    assert f"pass run_id={fresh}" in said(cur), said(cur)
    assert said(fresh) is None
    text = o.c.get("/reports/summary.txt", headers=o.h, params={"run_id": cur}).text
    assert f"pass run_id={fresh}" in text, text


@pytest.mark.parametrize("late_bill", [True, False], ids=["stale_base", "control"])
def test_the_checklist_does_not_pass_a_report_its_renderer_refuses(api, late_bill):
    """GET /reports/gri refused a reduction over a stale base, and GET /compliance/gri with
    the same parameters said 'All required data fields are present and every threshold
    is met', with nothing about the refusal: the checklist read the payload's fields and
    never its own verdict."""
    o, fy25, base, cur = _two_years(api, f"Checklist{late_bill}", late_bill=late_bill)
    params = dict(run_id=cur, base_run_id=base, intensity_denominator=1,
                  intensity_denominator_period_days=365)
    g = o.get("/reports/gri", **params)
    assert g["disclosure_ready"] is (not late_bill), g["blockers"]
    chk = o.get("/compliance/gri", **params)
    assert chk.get("report_ready") is g["disclosure_ready"], chk
    assert chk.get("report_blockers") == g["blockers"], chk
    assert chk["data_complete"] is (not late_bill), chk["verdict"]
    assert ("not ready" in chk["verdict"]) is late_bill, chk["verdict"]


# --- What is offered as a comparative ----------------------------------------------------

def test_a_stale_prior_run_is_not_offered_but_its_recomputation_is(api):
    o, fy25, prior, cur = _two_years(api, "CandidateStale", late_bill=True)
    comp = _esrs(o, cur)["e1_6_comparative"]
    assert comp["reason_code"] == "no_prior_run_requested", comp
    offered = [c["run_id"] for c in comp["prior_periods_on_file"]]
    assert prior not in offered, "a run the builder refuses, offered as the remedy"
    # The requirement does not vanish with the candidate: FY25 is on file and is named.
    need = [b for b in comp["blockers"] if "STALE" in b]
    assert need, comp["blockers"]
    fresh = _follow(o, need[0], period=fy25)
    comp = _esrs(o, cur)["e1_6_comparative"]
    assert [c["run_id"] for c in comp["prior_periods_on_file"]] == [fresh]
    assert _esrs(o, cur, fresh)["e1_6_comparative"]["status"] == "computed"


@pytest.mark.parametrize("fy25", ["sound", "stale", "partial"])
def test_the_comparative_is_the_immediately_preceding_period(api, fy25):
    """FY24 sound, FY25 sound, stale (a late bill) or partial (electricity in 'kg'), FY26
    reported. FY24 was offered beside or instead of FY25 ('1 completed run(s)', with
    nothing about FY25), and FY24 supplied as the comparative computed as the prior year:
    a two-year change published as year on year."""
    o = api.org(f"Adjacent{fy25}")
    o.consolidation()
    fy24, p25, fy26 = o.period(*FY24), o.period(*FY25), o.period(*FY26)
    o.upload(_year(2024) + _year(2026), "fy24_fy26.csv")
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB"),
              ("2025-06-01", "electricity", "", 10_000,
               "kg" if fy25 == "partial" else "kWh", "GB")], "fy25.csv")
    r24, r25, r26 = o.run(fy24), o.run(p25), o.run(fy26)
    if fy25 == "stale":
        o.upload([("2025-09-01", "gas", "", 10_000, "kWh", "GB")], "late.csv")
    comp = _esrs(o, r26)["e1_6_comparative"]
    assert comp["reason_code"] == "no_prior_run_requested", comp
    offered = [c["run_id"] for c in comp["prior_periods_on_file"]]
    assert offered == ([r25] if fy25 == "sound" else []), offered
    said = comp["reason"] + " ".join(comp["blockers"])
    assert f"#{r25}" in said and "FY25" in said and f"#{r24}" not in said, said
    for got in (_esrs(o, r26, r24)["e1_6_comparative"],
                _secr(o, r26, r24)["prior_year_comparative"]):
        assert got["reason_code"] == "not_a_prior_period", got
        assert got["figures"] is None
        assert any("'FY25'" in b and f"#{r25}" in b for b in got["blockers"]), got
    if fy25 == "sound":
        assert _esrs(o, r26, r25)["e1_6_comparative"]["status"] == "computed"


@pytest.mark.parametrize("key", ["esrs_e1", "secr"])
def test_the_export_builds_the_report_the_route_builds(api, key):
    """/export built ESRS E1 and SECR without comparative_run_id or the denominator's
    period, so a second-year filer's export said 'no comparative_run_id was supplied'
    whatever the request carried, and could never be ready."""
    o, fy25, prior, cur = _two_years(api, f"Export{key}", late_bill=False)
    params = (dict(run_id=cur, net_revenue_millions=10, revenue_period_days=365)
              if key == "esrs_e1" else
              dict(run_id=cur, intensity_denominator=10, intensity_denominator_unit="GBP m",
                   intensity_denominator_period_days=365))
    params["comparative_run_id"] = prior
    block = "e1_6_comparative" if key == "esrs_e1" else "prior_year_comparative"
    report = o.get(f"/reports/{key}", **params)
    assert report[block]["status"] == "computed", report[block]
    r = o.c.get(f"/export/{key}", headers=o.h, params={**params, "format": "csv"})
    assert r.status_code == 200, r.text
    rows = list(csv.reader(io.StringIO(r.text)))[1:]
    assert [v for s, _, v in rows if s.startswith("blockers[")] == report["blockers"]
    assert (block, "status", "computed") in [tuple(x) for x in rows]


def test_an_empty_prior_run_is_not_a_prior_period_on_file(api):
    """A FY24 period computed with no data at all: there is no prior inventory to compare
    with. It was offered as the comparative and then refused (ZERO activities)."""
    o = api.org("EmptyPrior")
    fy24, fy25 = o.period(*FY24), o.period(*FY25)
    empty = o.run(fy24)
    o.upload(_year(2025))
    cur = o.run(fy25)
    comp = _esrs(o, cur)["e1_6_comparative"]
    assert empty not in [c["run_id"] for c in comp["prior_periods_on_file"]], comp
    assert comp["reason_code"] == "no_prior_period_on_file", comp
    assert comp["blockers"] == []


def test_a_prior_period_whose_only_run_is_partial_still_requires_a_comparative(api):
    """FY24's only run excluded its electricity (a 'kg' unit). The candidate filter
    dropped it, and with it the statement that a prior period is on file: SECR and ESRS
    went ready with no comparative at all. The control is the same FY24 computed whole."""
    for unit, partial in (("kg", True), ("kWh", False)):
        o = api.org(f"PartialPrior{unit}")
        fy24, fy25 = o.period(*FY24), o.period(*FY25)
        o.upload([("2024-06-01", "gas", "", 10_000, "kWh", "GB"),
                  ("2024-06-01", "electricity", "", 10_000, unit, "GB")], "fy24.csv")
        o.upload(_year(2025), "fy25.csv")
        r24, r25 = o.run(fy24), o.run(fy25)
        comp = _esrs(o, r25)["e1_6_comparative"]
        assert comp["reason_code"] == "no_prior_run_requested", (unit, comp)
        need = " ".join(comp["blockers"])
        assert f"#{r24}" in need, (unit, comp["blockers"])
        assert ("PARTIAL" in need) is partial, (unit, comp["blockers"])
        offered = [c["run_id"] for c in comp["prior_periods_on_file"]]
        assert offered == ([] if partial else [r24]), (unit, offered)


# --- The SBTi remedies, followed ----------------------------------------------------------

def _corrected_base(api, name, gwp):
    """A Jan 2025 gas bill that really covers December 2024, re-dated after the FY25 base
    run (tests/test_base_year_stale.py): the base run says 3.66 t of Scope 1, the data
    now 1.83 t. No recomputation of FY25 is on file yet."""
    o = api.org(name)
    fy25, fy26 = o.period(*FY25), o.period(*FY26)
    o.upload([("2025-06-01", "gas", "", 10_000, "kWh", "GB")], "fy25.csv")
    o.upload([("2025-01-05", "gas", "", 10_000, "kWh", "GB")], "jan_bill.csv")
    o.upload([("2026-06-01", "gas", "", 10_000, "kWh", "GB")], "fy26.csv")
    stale = o.post("/calculate/run", reporting_period_id=fy25, gwp_set=gwp)["run"]["id"]
    cur = o.post("/calculate/run", reporting_period_id=fy26, gwp_set=gwp)["run"]["id"]
    o.post("/activities/coverage_window", coverage_start="2024-12-01",
           coverage_end="2024-12-31", source_file="jan_bill.csv")
    return o, fy25, stale, cur


@pytest.mark.parametrize("gwp", ["AR6", "AR5"])
def test_the_printed_c83_remedy_is_a_call_that_clears_it(api, gwp):
    """V2 said "Recompute the run (POST /calculate/run)". Made literally, that computes
    an UNSCOPED AR6 run, which is no recomputation of the base period, so the refusal
    repeated; under an AR5 base even the period alone left it in place."""
    o, fy25, stale, cur = _corrected_base(api, f"C83Remedy{gwp}", gwp)
    rc = o.get("/reports/sbti_v2", run_id=cur, base_run_id=stale)["recalculation"]
    assert rc["determinable"] is False, rc
    fresh = _follow(o, next(b for b in rc["blockers"] if "STALE" in b), gwp, fy25)
    rc = o.get("/reports/sbti_v2", run_id=cur, base_run_id=stale)["recalculation"]
    assert rc["determinable"] is True, rc["blockers"]
    assert rc["base_year_recomputation"]["run_id"] == fresh
    sv = [(t["scope"], t["variation_pct"]) for t in rc["triggers"]
          if t["trigger"] == "scope_variation"]
    assert sv == [("1", pytest.approx(-50.0))], rc["triggers"]   # 3.66 t -> 1.83 t


@pytest.mark.parametrize("gwp", ["AR6", "AR5"])
def test_the_printed_rebase_remedy_names_the_gwp_set_of_the_base(api, gwp):
    o, fy25, stale, cur = _corrected_base(api, f"RebaseRemedy{gwp}", gwp)
    tid = o.target(stale, 2025)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    fresh = _follow(o, next(b for b in r["blockers"] if "STALE" in b), gwp, fy25)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert any(f"base_run_id={fresh}" in b for b in r["blockers"]), r["blockers"]


@pytest.mark.parametrize("which", ["base", "current"])
def test_the_sbti_trajectory_refuses_a_stale_run_once_in_its_own_terms(api, which):
    """The trajectory asks each run's currency where its remedy is known: the base year's
    in `base_year_recalculation` (re-base the target), the current run's beside it (pass
    a recomputation as current_run_id). Asked a second time through `cross_run_gates`,
    the same staleness was refused twice, with two different remedies."""
    if which == "base":
        o, fy, run, cur = _corrected_base(api, "TrajStaleBase", "AR6")
        tid = o.target(run, 2025)
    else:
        o, _, base, cur = _two_years(api, "TrajStaleCurrent", late_bill=False)
        o.upload([("2026-09-01", "gas", "", 10_000, "kWh", "GB")], "late26.csv")
        tid = o.target(base, 2025)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    stale = [b for b in r["blockers"] if "STALE" in b]
    assert len(stale) == 1, stale
    assert ("POST /targets" if which == "base" else "current_run_id") in stale[0], stale


def test_iso_14064_2_keeps_a_frozen_scenario_frozen(api):
    """The exception, on the record: a 14064-2 baseline is a counterfactual fixed when it
    was quantified, so a baseline run that no longer matches today's activities is noted,
    not refused — the one subtraction that asks only the frozen questions."""
    o, fy25, base, cur = _two_years(api, "IsoFrozen", late_bill=True)
    r = o.c.post("/reports/iso_14064_2", headers=o.h,
                 params={"baseline_run_id": base, "project_run_id": cur,
                         "leakage_tco2e": 0},
                 json={"baseline_justification": "The pre-project boiler plant, run as "
                                                 "it ran before the retrofit."})
    assert r.status_code == 200, r.text
    j = r.json()
    assert not any("STALE" in b or "fingerprint" in b for b in j["blockers"]), j["blockers"]
    assert (j["project"]["scenario_notes"] or {}).get("baseline"), j["project"]


# --- The pedigree gate is asked only where an interval is published -----------------------

@pytest.mark.parametrize("legacy", [True, False], ids=["superseded_pedigree", "control"])
def test_targets_are_not_refused_over_a_pedigree_compilation_change(api, legacy):
    """A base run frozen before the pedigree correction (no `pedigree_method`, as every
    run before it carries) has the same emissions and a wider uncertainty band. The SBTi
    trajectory and the C8.3 test publish no band, so the compilation cannot move them —
    and SBTi refused the trajectory over it once it asked cross_run_gates."""
    from app.models import CalculationRun
    from app.services.comparability import cross_run_gates
    o, fy25, base, cur = _two_years(api, f"Pedigree{legacy}", late_bill=False)
    s = api.Session()
    try:
        if legacy:
            s.get(CalculationRun, base).pedigree_method = None
            s.commit()
        a, b = s.get(CalculationRun, base), s.get(CalculationRun, cur)
        # The cause is real: the pair's pedigree gate fires exactly when it was varied.
        assert any("pedigree" in r for r in cross_run_gates(
            s, a, b, label_a="base", label_b="current", quantity="q",
            measures="m")) is legacy
    finally:
        s.close()
    tid = o.target(base, 2025)
    r = o.get("/reports/sbti", target_id=tid, current_run_id=cur, current_year=2026)
    assert r["ok"] is True, r["blockers"]
    assert r["trajectory"]["actual_tco2e"] == pytest.approx(GAS_T + ELEC_T)    # 3.53 t
    rc = o.get("/reports/sbti_v2", run_id=cur, base_run_id=base)["recalculation"]
    assert rc["determinable"] is True, rc["blockers"]

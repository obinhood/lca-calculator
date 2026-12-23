"""A report never computes a figure that is not finite and shows it, or fails on it.

- An intensity denominator of 5e-324 passes each route's "finite and > 0" check, yet
  0.0125 t over it is inf: GET /reports/secr, gri, cdp, ecovadis, esrs_e1 and sfdr_pai
  answered 500 and their CSV exports printed 'inf'. The report now answers 400 naming
  the input, on /reports, /export and /compliance alike.
- A CBAM goods line of 1e308 t overflows its embedded emissions: /reports/cbam answered
  500 and the export printed 'embedded_total_t,inf'. The line is now unresolvable with
  the reason, as a line with no factor already was, and the declaration is not ready.
- 3.5953862697246315e307 outstanding makes the PCAF data-quality weighting overflow:
  /reports/pcaf answered 500. The score is now the weighted mean it is; a financed figure
  that is itself not finite is null, and the report says why.
"""
import pytest

from tests.finite_util import (  # noqa: F401  (fixtures)
    activity, body, detail, factor, fenv, finite_migrated, legacy_position, period)
from tests.test_run_figures_finite import _diesel_run, _inf_tokens

# 5 L of diesel at 2.5 kg/L: 12.5 kg, 0.0125 t, a numerator no finite denominator
# should be able to overflow but a subnormal one does (0.0125 / 5e-324 is inf).
RATIOS = {
    "secr": ("intensity_denominator", {"intensity_denominator_unit": "employees"}),
    "gri": ("intensity_denominator", {"intensity_denominator_unit": "employees",
                                      "intensity_denominator_period_days": 365}),
    "cdp": ("intensity_denominator", {"intensity_denominator_unit": "employees"}),
    "ecovadis": ("intensity_denominator", {"denominator_unit": "employees"}),
    "esrs_e1": ("net_revenue_millions", {}),
    "sfdr_pai": ("portfolio_value_millions", {}),
}


@pytest.fixture
def run_and_position(fenv):
    pid, f = period(fenv), factor(fenv, value=2.5)
    activity(fenv, f, 5.0)
    held = fenv.c.post("/finance/positions", headers=fenv.hdr, params={
        "investee_name": "Investee", "asset_class": "listed_equity", "currency": "EUR",
        "outstanding_amount": 50, "attribution_denominator": 100,
        "investee_scope1_tco2e": 100, "as_of_date": "2025-06-30"})
    assert held.status_code == 200, held.text
    assert fenv.c.post("/calculate/run", headers=fenv.hdr,
                       params={"reporting_period_id": pid}).status_code == 200
    return fenv


@pytest.mark.parametrize("key", sorted(RATIOS))
def test_a_denominator_that_overflows_its_ratio_is_a_400_naming_it(run_and_position, key):
    e = run_and_position
    name, extra = RATIOS[key]
    q = {name: 5e-324, **extra}
    said = {where: e.c.get(f"/{where}/{key}", headers=e.hdr,
                           params={**q, **({"format": "csv"} if where == "export" else {})})
            for where in ("reports", "export", "compliance")}
    assert {w: (r.status_code, name in detail(r)) for w, r in said.items()} == {
        w: (400, True) for w in said}, {w: r.text[:200] for w, r in said.items()}


@pytest.mark.parametrize("key", sorted(RATIOS))
def test_a_denominator_that_does_not_overflow_still_divides(run_and_position, key):
    """The control: 2 is an ordinary denominator, served and exported without inf."""
    e = run_and_position
    name, extra = RATIOS[key]
    r = e.c.get(f"/reports/{key}", headers=e.hdr, params={name: 2, **extra})
    assert r.status_code == 200, r.text[:300]
    assert "non_finite_figures" not in body(r)
    out = e.c.get(f"/export/{key}", headers=e.hdr, params={name: 2, **extra, "format": "csv"})
    assert out.status_code == 200 and _inf_tokens(out.text) == [], out.text[:300]
    if key == "secr":                                   # 0.0125 t / 2 employees
        assert body(r)["intensity_ratio"]["tco2e_scope1_and_2_location"] == 0.00625
    if key == "sfdr_pai":                               # 50 t financed / EUR 2m invested
        assert body(r)["pai_2_carbon_footprint"]["tco2e_per_eur_million_invested"] == 25.0


@pytest.mark.parametrize("key", sorted(set(RATIOS) - {"sfdr_pai"}))
def test_a_ratio_over_a_stored_inf_run_is_null_and_blames_the_run_not_the_input(
        fenv, monkeypatch, key):
    """Over the run the unguarded engine committed for 1e308 L, the numerator is the
    run's inf, not the denominator's fault: 200, the intensity null with the reason, and no
    sentence that prints inf. (sfdr_pai divides financed emissions, not the run.)"""
    rid = _diesel_run(fenv, monkeypatch, 1e308)
    name, extra = RATIOS[key]
    r = fenv.c.get(f"/reports/{key}", headers=fenv.hdr,
                   params={"run_id": rid, name: 2, **extra})
    assert r.status_code == 200, r.text[:300]
    rep = r.json()
    assert rep["non_finite_figures"]["reason"] in rep["blockers"]
    assert _inf_tokens(r.text) == [], key


def _cbam(e, tonnes):
    """A line on verified actual values, 2.0 t direct and 0.5 t indirect per tonne."""
    r = e.c.post("/cbam/goods", headers=e.hdr, params={
        "cn_code": "72081000", "quantity_tonnes": tonnes, "origin_country": "CN",
        "import_date": "2026-03-01", "actual_direct_t_per_t": 2.0,
        "actual_indirect_t_per_t": 0.5, "actual_verified": True})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_a_cbam_line_whose_embedded_emissions_overflow_is_unresolvable_with_the_reason(fenv):
    big, ok = _cbam(fenv, 1e308), _cbam(fenv, 10)       # 2e308 t direct; 20 + 5 t
    r = fenv.c.get("/reports/cbam", headers=fenv.hdr, params={"year": 2026})
    assert r.status_code == 200, r.text[:300]
    rep = body(r)
    assert rep["declaration_ready"] is False
    unresolved = [x for x in rep["line_errors"] if x.get("good_id") == big]
    assert unresolved and "not a finite number" in unresolved[0]["error"], rep["line_errors"]
    assert [(x["good_id"], x["embedded_total_t"]) for x in rep["lines"]] == [(ok, 25.0)]
    assert _inf_tokens(r.text) == []
    out = fenv.c.get("/export/cbam", headers=fenv.hdr, params={"year": 2026, "format": "csv"})
    assert out.status_code == 200 and _inf_tokens(out.text) == []


def test_the_cbam_blocker_names_why_its_lines_are_unresolvable(fenv):
    """It said "(no emissions basis or unparseable import date)" for a line whose basis
    is there and whose date parses, and whose embedded emissions overflow. The control
    varies the cause: CN 99999999 has no default value and the line no verified actuals."""
    _cbam(fenv, 1e308)
    rep = body(fenv.c.get("/reports/cbam", headers=fenv.hdr, params={"year": 2026}))
    said = [b for b in rep["blockers"] if "unresolvable" in b]
    assert said == ["1 goods line(s) unresolvable (embedded emissions that are not a "
                    "finite number): each line's reason is in line_errors"], rep["blockers"]
    r = fenv.c.post("/cbam/goods", headers=fenv.hdr, params={
        "cn_code": "99999999", "quantity_tonnes": 10, "origin_country": "CN",
        "import_date": "2026-03-01"})
    assert r.status_code == 200, r.text
    rep = body(fenv.c.get("/reports/cbam", headers=fenv.hdr, params={"year": 2026}))
    said = [b for b in rep["blockers"] if "unresolvable" in b]
    assert said == ["2 goods line(s) unresolvable (embedded emissions that are not a "
                    "finite number; no emissions basis): each line's reason is in "
                    "line_errors"], rep["blockers"]


def _position(e, outstanding, denominator):
    """At 100 t of Scope 1 and data-quality score 5. Each figure below finances more kg
    than a float holds, so POST /finance/positions now refuses it: the position is one
    stored before it did, which the report must still read."""
    legacy_position(e, outstanding, denominator, as_of=None)


def test_a_pcaf_score_whose_weighting_overflows_is_still_the_weighted_mean(fenv):
    """3.5953862697246315e307 outstanding over 100, at 100 t, finances a finite
    3.595386269724632e307 t (the division rounds up); weighting it by its score of 5
    overflowed (past 1.797e308) and /reports/pcaf answered 500. One position's weighted
    mean is its own score."""
    _position(fenv, 3.5953862697246315e307, 100)
    financed = 3.5953862697246315e307 / 100 * 100
    assert financed == 3.595386269724632e307 and financed * 5 == float("inf")
    r = fenv.c.get("/reports/pcaf", headers=fenv.hdr)
    assert r.status_code == 200, r.text[:300]
    rep = r.json()
    assert rep["weighted_data_quality_score"] == 5.0 and "non_finite_figures" not in rep
    assert rep["financed_emissions_tco2e"]["total"] == financed


def test_a_pcaf_figure_that_overflows_is_null_and_the_report_says_why(fenv):
    """1e308 outstanding over 1, at 100 t, finances 1e310 t: not a finite number. The
    report answers 200 with it null and the reason a blocker; no export prints inf."""
    _position(fenv, 1e308, 1)
    rep = fenv.c.get("/reports/pcaf", headers=fenv.hdr)
    assert rep.status_code == 200, rep.text[:300]
    assert _inf_tokens(rep.text) == []
    lost = body(rep)["non_finite_figures"]
    assert "financed_emissions_tco2e.total" in lost["paths"]
    assert lost["reason"] in body(rep)["blockers"]
    out = fenv.c.get("/export/pcaf", headers=fenv.hdr, params={"format": "csv"})
    assert out.status_code == 200
    assert "non_finite_figures" in out.text and _inf_tokens(out.text) == []

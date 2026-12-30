"""A sentence that says a figure is over or under a threshold prints the two so that it is true.

Measured on 1301a317: "an absolute reduction of 90% is below 90%" of a target of 89.6%,
"4.20%/yr linear is below the 4.2%/yr floor" of one of 4.198% a year, and "Scope 3 is 40.00% of
Scope 1+2+3 in the base run, under C4's 40%" of 39.998%. Each verdict was right, and each sentence
denied it. The figure is printed to as many places as it takes.

What the evidence pack hashes of a filed run keeps the words it was filed in.
"""
import json

import pytest

from app.models import ActivityRecord, CalculationRun, MarketInstrument
from app.reports.summary import summary
from app.services import finite
from app.services.calc import compute_co2e
from app.services.evidence_pack import build_evidence_pack
from app.services.ghgp import scope3_completeness
from app.services.hourly_bounds import intensity_refusal
from app.services.residual_mix import scope2_residual_mix_completeness
from app.services.run_coverage import coverage_blocker, coverage_share
from app.services.run_electricity import ElectricityRead
from app.services.sbti import assess_ambition
from app.services.sbti_v2 import scope2_target_conformance
from app.services.series_screen import enrolment
from tests.report_gates_util import IMMATERIAL, api, seeded  # noqa: F401  (fixtures)
from tests.screening_env import (  # noqa: F401  (fixtures)
    client, migrated, org, run as run_of, screen, statement, upload)
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_residual_mix import _elec, _org, _rate
from tests.test_temporal_basis import _cat11_run


def said(criterion, *a, **kw):
    [c] = [c for c in assess_ambition(*a, **kw)["criteria"] if c["id"] == criterion]
    return c["met"], c["reason"]


# --- targets --------------------------------------------------------------------------------

@pytest.mark.parametrize("pct, met, says", [
    (0.896, False, "an absolute reduction of 89.6% is below 90%."),
    (0.8996, False, "an absolute reduction of 89.96% is below 90%."),
    (0.89, False, "an absolute reduction of 89% is below 90%."),
    (0.90, True, "an absolute reduction of 90% is at or above 90%."),
    (0.904, True, "an absolute reduction of 90% is at or above 90%.")])
def test_a_long_term_target_just_short_of_ninety_per_cent(pct, met, says):
    got, reason = said("ambition", pct, 2020, 2050, "1.5C", target_type="long_term")
    assert got is met and says in reason, reason


@pytest.mark.parametrize("pct, scopes, criterion, met, says", [
    # Over ten years: 41.98% is 4.198% a year, 24.98% is 2.498%.
    (0.4198, "1+2", "ambition", False, "4.198%/yr linear is below the 4.2%/yr floor"),
    (0.2498, "3", "ambition", False, "2.498%/yr linear is below the 2.5%/yr floor"),
    (0.4198, "1+2", "declared_ambition", False, "4.198%/yr linear is below the 4.2%/yr floor"),
    (0.2498, None, "ambition", False,
     "2.498%/yr is under every floor that could apply; the loosest is 2.5%/yr"),
    (0.4198, None, "ambition", None,
     "4.198%/yr is between the Scope 3 floor (2.5%/yr) and the Scope 1 and 2 floor (4.2%/yr)"),
    (0.42, "1+2", "ambition", True, "4.20%/yr linear is at or above the 4.2%/yr floor"),
    (0.30, "1+2", "ambition", False, "3.00%/yr linear is below the 4.2%/yr floor"),
    (0.30, None, "ambition", None, "3.00%/yr is between the Scope 3 floor")])
def test_a_rate_just_short_of_its_floor(pct, scopes, criterion, met, says):
    got, reason = said(criterion, pct, 2025, 2035, "1.5C", scope_coverage=scopes)
    assert got is met and says in reason, reason


@pytest.mark.parametrize("scope3, open_screen, says", [
    (39_998.0, [], "Scope 3 is 39.998% of Scope 1+2+3 in the base run, under C4's 40%"),
    (39_998.0, ["category 1 is not screened"],
     "Scope 3 measures 39.998% of Scope 1+2+3, under C4's 40%"),
    (30_000.0, [], "Scope 3 is 30.00% of Scope 1+2+3 in the base run, under C4's 40%")])
def test_a_scope_3_share_just_under_the_trigger(scope3, open_screen, says):
    met, reason = said("scope3_coverage", 0.42, 2025, 2035, "1.5C", scope_coverage="1+2",
                       scope3_evidence={"scope12_kg": 100_000.0 - scope3, "scope3_kg": scope3,
                                        "scope_split_blockers": [],
                                        "screen_blockers": open_screen})
    assert met is (None if open_screen else True) and says in reason, reason


@pytest.mark.parametrize("growth, says", [
    (0.204, "growth of 20.4% (above 20%)"), (0.35, "growth of 35% (above 20%)")])
def test_growth_just_above_twenty_per_cent(growth, says):
    r = scope2_target_conformance(["LCE_ALIGNMENT"], company_cat="A", coverage_pct=100.0,
                                  projected_electricity_growth=growth)
    assert any(says in p for p in r["problems"]), r["problems"]


# --- inputs and shares ----------------------------------------------------------------------

def test_an_intensity_just_over_its_ceiling():
    assert "at most 10 kg CO2e/kWh: 10.0000001 is more than" in intensity_refusal(
        "x", 10.0000001)
    assert "at most 10 kg CO2e/kWh: 250 is more than" in intensity_refusal("x", 250.0)


@pytest.mark.parametrize("covered, says", [
    (5.0003, "cover 5.0003 kWh of an electricity total of 5.0000 kWh"),
    (6.0, "cover 6.000 kWh of an electricity total of 5.000 kWh")])
def test_certificates_for_a_little_more_than_the_total(monkeypatch, covered, says):
    # Which call computes the run again is asked of a run in tests/test_recompute_names_its_call.py.
    monkeypatch.setattr(ElectricityRead, "_again", lambda self: "Compute it again")
    share, why = ElectricityRead(None, None, renewable_kwh=covered).share_pct(5.0)
    assert share is None and says in why, why


# --- what a pack hashes ---------------------------------------------------------------------

def filed_and_served(pack, section, filed, served):
    """The hashed section has the words the run was filed in, and only those."""
    text = json.dumps(pack["sections"][section], ensure_ascii=False)
    assert filed in text and served not in text


def test_an_estimate_just_over_the_threshold_it_is_excluded_under(live):  # noqa: F811
    """103,734 kWh x 0.18316 = 18.99991944 t. With the estimate of 0.9999959 t the screened
    inventory is 19.99991534 t, and 5% of it is 0.99999577 t."""
    o = live.org("Estimate")
    o.consolidate()
    o.upload([("2025-06-15", "gas", "", "site", 103734, "kWh", "GB")])
    p = o.period()
    o.screen(p, not_material=())
    o.ok(o.post("/scope3/declarations", {"justification": IMMATERIAL}, reporting_period_id=p,
                category=3, status="not_material", screening_estimate_tco2e=0.9999959,
                materiality_threshold_pct=5.0,
                criteria_json=json.dumps({k: {"met": False, "note": "screened immaterial"}
                                          for k in ("size", "influence", "risk", "stakeholders",
                                                    "outsourcing", "sector_guidance", "other")})))
    run = o.run(p)
    now = ("estimate of 0.9999959 tCO2e, which EXCEEDS its own stated threshold of 5% = "
           "0.9999958 tCO2e")
    was = "estimate of 0.999996 tCO2e, which EXCEEDS its own stated threshold of 5% = 0.999996"
    blockers = o.report("gri", run_id=run)["blockers"]
    assert len([b for b in blockers if now in b]) == 1 and not [b for b in blockers if was in b]
    pack = o.ok(o.get("/assurance/evidence_pack", run_id=run))
    filed_and_served(pack, "7_completeness_controls", was, now)
    assert "scope3_blockers_since" not in pack["current_state"]


@pytest.mark.parametrize("kg, years", [(5998.0, "5.998"), (4000.0, "4.00")])
def test_a_lifetime_just_short_of_half_the_declared(db, kg, years):
    """100 units at 10 kg a year: 5,998 kg is 5.998 years, of 12 declared."""
    _, _, run = _cat11_run(db, kg, temporal_basis="sold_units_full_lifetime",
                           basis_units_sold=100.0, basis_lifetime_years=12.0,
                           basis_per_unit_annual_co2e_kg=10.0)
    text = "implies a lifetime of {} years against the 12 years declared — an UNDERSTATEMENT"
    [now] = [b for b in scope3_completeness(db, run)["blockers"] if "UNDERSTATEMENT" in b]
    [was] = [b for b in scope3_completeness(db, run, as_computed=True)["blockers"]
             if "UNDERSTATEMENT" in b]
    assert text.format(years) in now, now
    assert text.format(f"{kg / 1000:.2f}") in was, was


def test_a_misstatement_just_over_materiality(client, migrated):  # noqa: F811
    """An invoice of 1,000 kWh entered twice beside 17,999.9 kWh, at 0.2 kg: 200 kg too much,
    and 5% of 19,999.9 kWh is 199.999 kg."""
    hdr, _ = org(client, "Materiality to the gram")
    upload(client, hdr, [("2025-03-15", "electricity", "Site B", 17999.9),
                         ("2025-06-15", "electricity", "INV-1", 1000),
                         ("2025-06-15", "electricity", "INV-1", 1000)])
    screen(client, hdr)
    run = run_of(client, hdr)["run"]["id"]
    now = ("misstatement of 200.000 kgCO2e exceeds the 5.0% materiality threshold "
           "(199.999 kgCO2e)")
    was = "misstatement of 200.0 kgCO2e exceeds the 5.0% materiality threshold (200.0 kgCO2e)"
    blockers = statement(client, hdr, run)["blockers"]
    [b] = [b for b in blockers if "misstatement of" in b]
    assert now in b and "POST /activities" in b, b
    pack = client.get("/assurance/evidence_pack", headers=hdr, params={"run_id": run}).json()
    filed_and_served(pack, "11_screening_register", was, now)
    assert [r for r in pack["current_state"]["remedies"] if was in r["says"] and r["remedy"]]


@pytest.mark.parametrize("own, now, was", [
    (None, "the applied residual mix 0.000097 is BELOW the grid average 0.000100 kgCO2e/kWh",
     "the applied residual mix 0.00010 is BELOW the grid average 0.00010 kgCO2e/kWh"),
    (0.000097, "your own residual rate 0.000097 is BELOW the published residual mix 0.000100",
     "your own residual rate 0.00010 is BELOW the published residual mix 0.00010")])
def test_a_residual_rate_just_below_what_it_is_held_against(db, own, now, was):
    """A grid of 0.1 g a kWh, and a rate 3% under it: past the 2% allowed."""
    o = _org(db)
    _elec(db, o.id, kwh=1000.0, rate=0.0001 if own is None else 0.00009)
    if own is not None:
        db.add(MarketInstrument(organisation_id=o.id, instrument_type="residual_mix",
                                kg_co2e_per_kwh=own, coverage_kwh=None, market="DE",
                                rate_source="Supplier letter", gwp_set="AR6",
                                start_date="2025-01-01", end_date="2025-12-31"))
        db.commit()
    _rate(db, "DE", 2025, 0.000097 if own is None else 0.0001)
    run = compute_co2e(db, o.id)
    [b] = scope2_residual_mix_completeness(db, run)["blockers"]
    assert now in b, b
    scope2 = summary(db, organisation_id=o.id, run_id=run.id)["scope2"]
    assert scope2["residual_mix"]["blockers"] == [b]
    filed_and_served(build_evidence_pack(db, run), "9_methodology", was, now)


# --- the rule -------------------------------------------------------------------------------

@pytest.mark.parametrize("a, b, places, kind, said", [
    (89.6, 90.0, 0, "f", ("89.6", "90.0")), (89.0, 90.0, 0, "f", ("89", "90")),
    (90.0, 90.0, 0, "f", ("90", "90")), (0.1, 0.1 + 2 ** -56, 1, "g", None),
    (1e-30, 2e-30, 1, "f", ("0." + "0" * 17,) * 2), (float("inf"), 10.0, 1, "f", ("inf", "10.0"))])
def test_two_figures_are_printed_apart(a, b, places, kind, said):
    got = finite.apart(a, b, places, kind)
    assert got == said if said else got[0] != got[1]


def test_a_percentage_beside_one_it_is_not():
    assert finite.percent(89.6, 0, beside=90) == "89.6%"
    assert finite.percent(89.6, 0) == finite.percent(89.6, 0, beside=None) == "90%"
    assert finite.percent(0.003, 2, beside=2.5) == "under 0.01%"


# --- the share of the activity records a run counted ----------------------------------------

@pytest.mark.parametrize("counted, of, pct", [
    (19_999, 20_000, 99.995), (99_999, 100_000, 99.999), (999_999, 1_000_000, 99.9999),
    (19_998, 20_000, 99.99), (2, 3, 66.67), (1, 2, 50.0), (0, 2, 0.0),
    (20_000, 20_000, 100.0), (1, 1, 100.0)])
def test_a_run_that_left_a_row_out_does_not_cover_all_of_them(counted, of, pct):
    """19,999 of 20,000 was published as 100.0%, and the gate judged what was published."""
    cov = coverage_share(counted, of)
    assert cov == {"coverage_pct": pct}
    blocked = coverage_blocker(cov)
    assert (blocked is None) is (counted == of)
    assert blocked is None or blocked.startswith(f"coverage is {pct}% (count-based)")


@pytest.mark.parametrize("part, whole, pct", [
    (999_980.0, 1_000_000.0, 99.998), (1.0, 3.0, 33.33), (0.0, 5.0, 0.0), (5.0, 5.0, 100.0),
    # 0.1 + 0.2 kWh of 0.3, and 0.3 of 0.1 + 0.2: all of it, to the last bits of a float.
    (0.1 + 0.2, 0.3, 100.0), (0.3, 0.1 + 0.2, 100.0)])
def test_a_share_is_a_hundred_of_all_of_it_only(part, whole, pct):
    assert finite.share_pct(part, whole) == pct


def test_certificates_for_all_but_a_little_are_not_the_whole(api):  # noqa: F811
    """20 kWh of 1,000,000 under no certificate: ESRS E1-5 stated a renewable share of 100.0%,
    and the screening of 19,999 of 20,000 rows an enrolment of 100.0%."""
    assert ElectricityRead(None, None, renewable_kwh=999_980.0).share_pct(1_000_000.0) == (99.998, None)
    org = api.org("Enrolled")
    with api.Session() as db:
        db.add_all(ActivityRecord(organisation_id=org.id, date="2025-06-15", quantity=1.0,
                                  category="gas", unit="kWh", series_key="m" if n else None)
                   for n in range(20_000))
        db.commit()
        assert enrolment(db, org.id)["enrolled_pct"] == 99.995


def test_no_report_checklist_or_pack_says_all_of_the_rows_are_in(api):  # noqa: F811
    """The run of two rows, one priced, with the counts of a run of 20,000 that left one out."""
    org = api.org("Big")
    org.consolidate()
    org.upload([("2025-02-15", "electricity", "", "b", 1000, "kWh", "GB"),
                ("2025-02-16", "unobtainium", "", "c", 5, "kg", "GB")])
    run = org.run(org.period())

    def pack():
        return org.ok(org.get("/assurance/evidence_pack", run_id=run))

    before = pack()["pack"]
    with api.Session() as db:
        r = db.get(CalculationRun, run)
        r.total_activities, r.mapped = 20_000, 19_999
        db.commit()
    gri = org.report("gri", run_id=run)
    assert "99.995%" in gri["methodology"], gri["methodology"]
    assert any(b.startswith("coverage is 99.995%") for b in gri["blockers"]), gri["blockers"]
    [share] = [t for t in org.ok(org.get("/compliance/gri", run_id=run))["thresholds"]
               if t["metric"] == "Activity-data coverage"]
    assert (share["actual"], share["status"]) == (99.995, "short")
    after = pack()
    assert after["sections"]["7_completeness_controls"]["coverage_pct"] == 99.995
    # Only a pack that said 100.0 changes, so only it is stamped again.
    assert (before["pack_version"], after["pack"]["pack_version"]) == ("evp-v13", "evp-v19")

"""Scope 2 electricity is recognised by what prices it, and DESNZ's names carry their scope.

* CC-08, the scope half. DESNZ publishes its factors under Level-1 names ('Fuels',
  'UK electricity', 'Refrigerant & other'). SCOPE_RULES knew none of them, so an upload
  in DESNZ's own vocabulary defaulted every line to Scope 3.
* CC-05. The market-based method treated only the literal category 'electricity' as
  electricity. 'UK electricity', a line bound to a grid electricity factor, and 'grid'
  took no instrument and no residual mix, and the market figure repeated the location
  figure. An instrument that would have covered such a line surfaced nowhere: the
  declared-volume statement counted only instruments offered to recognised electricity.

Every run goes through POST /calculate/run on the real app; each case has a control that
differs in the cause alone.
"""
import json

import pytest

from app.models import CalculationRun, ResidualMixRate
from tests.resolver_util import live, migrated  # noqa: F401  (fixtures)

# DESNZ 2024, as the sample file publishes them (kg CO2e per unit, AR5).
GAS = 0.18256 + 0.00030 + 0.00007     # natural gas per kWh: CO2 + CH4 + N2O = 0.18293
POWER = 0.20705                       # UK electricity generated, per kWh
# DESNZ's R410A row is stored as 1 kg of the blend (half HFC-32, half HFC-125 by mass), so
# the run applies AR5's GWP-100 to it: 0.5 x 677 + 0.5 x 3170 = 1923.5 (published: 1924).
R410A = 0.5 * 677 + 0.5 * 3170


def _bind(live, hdr, description, factor_id):
    live.post(hdr, f"/mappings/{live.row(description)['id']}/override", factor_id=factor_id)


def _declare(live, hdr, description, scope):
    live.post(hdr, "/activities/scope", scope=scope,
              activity_ids=str(live.row(description)["id"]))


def _rec(live, hdr, kwh, year, gwp_set="AR6"):
    return live.post(hdr, "/market_instruments", instrument_type="rec", kg_co2e_per_kwh=0.0,
                     coverage_kwh=kwh, market="GB", gwp_set=gwp_set,
                     start_date=f"{year}-01-01", end_date=f"{year}-12-31")["id"]


# --- CC-08: DESNZ's Level-1 names carry the scope DESNZ publishes them under ---------------

def test_desnz_level1_names_carry_their_published_scope(live):
    hdr, _ = live.org("Desnz scopes")
    ids = live.desnz()
    paper = live.factor("stationery", 0.9, unit="kg", year=2024, gwp_set="AR5")
    live.upload(hdr, "2024-06-01,Fuels,Gaseous fuels / Natural gas,gas bill,10000,kWh,GB",
                "2024-06-01,UK electricity,Electricity generated,power bill,10000,kWh,GB",
                "2024-06-01,Refrigerant & other,Refrigerants / R410A,top-up,1,kg,GB",
                # CONTROL, the cause varied: a category DESNZ does not publish.
                "2024-06-01,Stationery,,paper,100,kg,GB")
    # Bound by hand, so this test reads the scope rule alone, whatever the resolver does.
    for desc, key in (("gas bill", ("Fuels", "Gaseous fuels / Natural gas")),
                      ("power bill", ("UK electricity", "Electricity generated")),
                      ("top-up", ("Refrigerant & other", "Refrigerants / R410A"))):
        _bind(live, hdr, desc, ids[key])
    _bind(live, hdr, "paper", paper)
    run = live.run(hdr, gwp_set="AR5")
    got = {r["scope"]: r["co2e"] for r in run["by_scope"]}
    assert sorted(got) == ["1", "2", "3"], got
    assert got == pytest.approx({"1": 10000 * GAS + 1 * R410A, "2": 10000 * POWER,
                                 "3": 100 * 0.9}), got
    # Only the category DESNZ does not publish is still called a guess.
    assert run["scope_assumptions"]["assumed_scope3_by_category"] == {"stationery": 1}


# --- CC-05: electricity is recognised by its name or by the factor that prices it --------

def test_electricity_under_another_name_takes_its_certificate(live):
    ids = live.desnz()
    power = ids[("UK electricity", "Electricity generated")]
    for org, line in (("Desnz power", "UK electricity,Electricity generated"),
                      # Recognised by the bound factor: the category says nothing.
                      ("Site power", "site power,")):
        hdr, _ = live.org(org)
        live.upload(hdr, f"2024-06-01,{line},{org} bill,10000,kWh,GB")
        _bind(live, hdr, f"{org} bill", power)
        _declare(live, hdr, f"{org} bill", "2")      # the scope is not what is tested here
        _rec(live, hdr, 10000, 2024, gwp_set="AR5")
        s2 = live.run(hdr, gwp_set="AR5")["scope2"]
        # 10,000 kWh, every kWh covered by a zero-rated REC: 0.0 on the market basis.
        assert (s2["location_based"], s2["market_based"]) == pytest.approx(
            (10000 * POWER, 0.0)), (org, s2)
        assert s2["kwh_contractual"] == 10000.0, org
        assert s2["declared_volume"]["blockers"] == [], org


def test_grid_electricity_is_priced_at_the_residual_mix(live):
    """The verifier's case: 'grid' is in the resolver's own geo-sensitive list."""
    live.add(ResidualMixRate(market="GB", year=2025, kg_co2e_per_kwh=0.45, gwp_set="AR6",
                             status="published", gas_basis="co2e",
                             publisher="AIB_RESIDUAL_MIX"))
    grid = live.factor("grid", 0.21)
    heat = live.factor("heat", 0.21)
    totals = {}
    for org, cat, fid in (("Grid", "grid", grid), ("Heat", "heat", heat)):
        hdr, _ = live.org(org)
        live.upload(hdr, f"2025-06-01,{cat},,{org} line,5000,kWh,GB")
        _bind(live, hdr, f"{org} line", fid)
        _declare(live, hdr, f"{org} line", "2")
        totals[org] = live.run(hdr)["scope2"]
    # Uncovered electricity takes the residual mix: 5000 x 0.45, against 5000 x 0.21.
    assert (totals["Grid"]["location_based"], totals["Grid"]["market_based"]) == \
        pytest.approx((5000 * 0.21, 5000 * 0.45))
    # CONTROL, the cause varied: heat is not electricity, and keeps the location figure.
    assert totals["Heat"]["market_based"] == pytest.approx(5000 * 0.21)


# --- CC-05: an instrument no recognised load could use is a blocker, not a silence -------

def _as_frozen_before_the_carrier_check(live, run_id):
    """The run's statement as a run frozen before the carrier check stored it."""
    with live.Session() as db:
        run = db.get(CalculationRun, run_id)
        cov = json.loads(run.scope2_coverage_statement)
        cov.pop("unidentified_carrier", None)
        run.scope2_coverage_statement = json.dumps(cov)
        db.commit()


def _coverage_check(live, hdr, run_id):
    """The assurance readiness check on declared contractual volume, for one run."""
    r = live.client.get("/reports/assurance_readiness", headers=hdr,
                        params={"run_id": run_id})
    assert r.status_code == 200, r.text
    return {c["check"]: c for c in r.json()["checks"]}["scope2_declared_coverage_within_load"]


def test_an_instrument_left_unused_by_an_unidentified_carrier_blocks_the_market_figure(live):
    energy = live.factor("purchased_energy", 0.2)
    electricity = live.factor("electricity", 0.2)
    heat = live.factor("heat", 0.2)
    hdr, _ = live.org("Energy")
    live.upload(hdr, "2025-06-01,purchased_energy,,energy bill,10000,kWh,GB")
    _bind(live, hdr, "energy bill", energy)
    _declare(live, hdr, "energy bill", "2")
    rec = _rec(live, hdr, 10000, 2025)
    body = live.run(hdr)
    s2, first = body["scope2"], body["run"]["id"]
    bill = live.row("energy bill")["id"]
    # Nothing says this load is electricity, so no instrument was applied to it...
    assert s2["market_based"] == pytest.approx(10000 * 0.2)
    # ...and the certificate that would have covered it is reported, not absorbed.
    blockers = s2["declared_volume"]["blockers"]
    assert len(blockers) == 1, blockers
    blocker = blockers[0]
    assert f"instrument(s) [{rec}]" in blocker and f"line(s) [{bill}]" in blocker, blocker
    assert f"/mappings/{bill}/override" in blocker, blocker
    # Assurance readiness is not looser than the renderers' gate.
    check = _coverage_check(live, hdr, first)
    assert (check["pass"], check["detail"]) == (False, blocker), check
    # The verdict is the run's own, frozen with it, and none is made at render time: the
    # same run as one frozen before the check stored it renders as such a run always
    # did, so the content_hash of a filed run's evidence pack cannot move.
    _as_frozen_before_the_carrier_check(live, first)
    r = live.client.get("/results/summary", headers=hdr, params={"run_id": first})
    assert r.status_code == 200, r.text
    block = r.json()["scope2"]["declared_volume"]
    assert (block["blockers"], block["warnings"]) == ([], []), block
    assert _coverage_check(live, hdr, first)["pass"] is True
    # The printed remedy is one the API accepts, and it clears the blocker.
    _bind(live, hdr, "energy bill", electricity)
    body = live.run(hdr)
    s2 = body["scope2"]
    assert s2["market_based"] == 0.0 and s2["declared_volume"]["blockers"] == []
    assert _coverage_check(live, hdr, body["run"]["id"])["pass"] is True

    # CONTROL, the cause varied: a line known to be heat leaves the same certificate
    # unused for a reason the engine can state, so nothing blocks.
    hdr, _ = live.org("Heat")
    live.upload(hdr, "2025-06-01,heat,,heat bill,10000,kWh,GB")
    _bind(live, hdr, "heat bill", heat)
    _rec(live, hdr, 10000, 2025)
    body = live.run(hdr)
    s2 = body["scope2"]
    assert s2["market_based"] == pytest.approx(10000 * 0.2)
    assert s2["declared_volume"]["blockers"] == []
    assert _coverage_check(live, hdr, body["run"]["id"])["pass"] is True

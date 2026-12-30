"""A biogenic pool the run cannot state: every statement of coverage says so, the way out
the product prints is one its API takes, and the loader names a figure it could not place.

Found by the verifier of CC-07:
  * the remedy printed beside a pool that is not determined said "load the factor's
    biogenic CO2 and recompute". A load never rewrites a factor, and a line keeps the
    factor it is bound to, so followed literally it left the pool not determined;
  * the uncertainty statement read that pool as 0 and dropped it, claiming the interval
    covers the full inventory: evidence-pack section 8 said so beside section 1 stating
    the pool is not determined, both under one content hash;
  * a DESNZ 'Outside of scopes' figure with no in-scope partner was dropped without a word:
    exit 0, "skipped 0".

The cases load through scripts.load_factors and drive the real API over one SQLite file
built by the application's engine factory (the fixture and helpers of
tests/test_biogenic_loading.py). The figures are worked by hand beside each assertion.
"""
import pytest

from tests.test_biogenic_loading import (DESNZ, GENERIC, _bind, _factors, _load, _run)
from tests.test_factor_load_vintage import _org, env  # noqa: F401  (the shared fixture)

ISO = ("ISO 14067 biogenic CO2 is reported separately and is never netted into the total "
       "this interval describes.")


def _summary(env, hdr, run_id):
    r = env[0].get("/results/summary", headers=hdr, params={"run_id": run_id})
    assert r.status_code == 200, r.text
    return r.json()


# --- the remedy, followed literally --------------------------------------------------------

def test_following_the_printed_remedy_determines_the_pool(env):
    assert _load(env, "generic", GENERIC + "biomass,wood pellets,tonne,50,GB,2024,AR6,\n",
                 version="1") in (None, 0)
    [(old, *_o)] = _factors(env)
    hdr = _org(env, "PelletCo")
    aid = _bind(env, hdr, "pellet boiler", old, category="biomass",
                subcategory="wood pellets", qty=10, unit="tonne")
    s = _summary(env, hdr, _run(env, hdr)["run"]["id"])
    assert s["biogenic_co2e_separate"] is None
    reason = s["biogenic_co2e_separate_reason"]
    assert "as a new version of it" in reason
    assert "POST /mappings/{activity_id}/override?factor_id=<new factor id>" in reason
    assert f"bind each of activities {aid} to the new factor" in reason
    assert reason.endswith("then pass the new run as run_id.")

    # 1. Load the figure as a new version, which supersedes the old factor.
    assert _load(env, "generic", GENERIC + "biomass,wood pellets,tonne,50,GB,2024,AR6,1500\n",
                 version="2") in (None, 0)
    [(new, *_n)] = _factors(env, kg_co2_biogenic=1500.0)
    # Recomputed without step 2, the line still prices the factor it is bound to, so the
    # pool is still unknown: the step the old remedy left out.
    assert _summary(env, hdr, _run(env, hdr)["run"]["id"])["biogenic_co2e_separate"] is None
    # 2. Bind the line to the new factor; 3. recompute.
    r = env[0].post(f"/mappings/{aid}/override", headers=hdr, params={"factor_id": new})
    assert r.status_code == 200, r.text
    run = _run(env, hdr)
    s = _summary(env, hdr, run["run"]["id"])
    # 10 t x 1,500 kg CO2/t = 15,000 kg, reported beside the scopes and never in them:
    # the total is still 10 t x 50 kg CO2e/t = 500 kg.
    assert s["biogenic_co2e_separate"] == pytest.approx(10 * 1500.0)
    assert s.get("biogenic_co2e_separate_reason") is None
    assert run["total_co2e"] == pytest.approx(10 * 50.0)


def test_the_product_assessment_remedy_is_one_the_api_takes(env):
    """An LCA item cannot be rebound, edited or deleted: its remedy is a new assessment."""
    client = env[0]
    body = "biomass,wood pellets,kg,0.05,GB,2024,AR6,{}\n"
    assert _load(env, "generic", GENERIC + body.format(""), version="1") in (None, 0)
    [(old, *_o)] = _factors(env)
    hdr = _org(env, "PelletMaker")

    def assessment(factor_id):
        r = client.post("/lca/assessments", headers=hdr,
                        params={"name": f"pellets on {factor_id}", "standard": "en_15804",
                                "functional_unit": "1 t", "functional_unit_quantity": 1.0})
        assert r.status_code == 200, r.text
        a = r.json()["id"]
        r = client.post(f"/lca/assessments/{a}/items", headers=hdr,
                        params={"stage": "A1-A3", "quantity": 1000, "unit": "kg",
                                "factor_id": factor_id})
        assert r.status_code == 200, r.text
        got = client.get(f"/reports/lca/{a}", headers=hdr)
        assert got.status_code == 200, got.text
        return got.json()

    first = assessment(old)
    assert first["biogenic_co2_kg_separate"] is None
    reason = first["biogenic_co2_kg_separate_reason"]
    assert "add the items to a new assessment on the new factor" in reason
    assert "POST /lca/assessments/{assessment_id}/items?factor_id=<new factor id>" in reason
    assert "/mappings/" not in reason and "/calculate/run" not in reason

    assert _load(env, "generic", GENERIC + body.format("1.7"), version="2") in (None, 0)
    [(new, *_n)] = _factors(env, kg_co2_biogenic=1.7)
    second = assessment(new)
    # 1,000 kg x 1.7 kg CO2/kg = 1,700 kg.
    assert second["biogenic_co2_kg_separate"] == pytest.approx(1000 * 1.7)
    assert "biogenic_co2_kg_separate_reason" not in second


# --- the uncertainty statement's coverage --------------------------------------------------

def _pellets_and_chips(env, chips_figure):
    """10 t of pellets (1,700 kg CO2/t loaded) and 5 t of chips (``chips_figure``)."""
    rows = ("biomass,wood pellets,tonne,50,GB,2024,AR6,1700\n"
            f"biomass,wood chips,tonne,40,GB,2024,AR6,{chips_figure}\n")
    assert _load(env, "generic", GENERIC + rows) in (None, 0)
    ids = {sub: i for (i, _c, sub, _b) in _factors(env)}
    hdr = _org(env, "BoilerCo")
    _bind(env, hdr, "pellet boiler", ids["wood pellets"], category="biomass",
          subcategory="wood pellets", qty=10, unit="tonne")
    _bind(env, hdr, "chip boiler", ids["wood chips"], category="biomass",
          subcategory="wood chips", qty=5, unit="tonne")
    return hdr, _run(env, hdr)["run"]["id"]


def _coverages(env, hdr, run_id):
    """{reader: coverage} for every statement that carries the interval's coverage."""
    out = {}
    for method in ("location", "market"):
        r = env[0].get(f"/runs/{run_id}/uncertainty", headers=hdr,
                       params={"method": method, "iterations": 1000})
        assert r.status_code == 200, r.text
        out[method] = r.json()["coverage"]
    r = env[0].get("/assurance/evidence_pack", headers=hdr,
                   params={"run_id": run_id, "uncertainty_iterations": 1000})
    assert r.status_code == 200, r.text
    pack = r.json()
    out["pack section 8"] = pack["sections"]["8_data_quality_and_uncertainty"][
        "monte_carlo"]["coverage"]
    return out, pack["sections"]["1_inventory_statement"]


def test_the_uncertainty_statement_lists_a_pool_it_cannot_state(env):
    hdr, run_id = _pellets_and_chips(env, "")
    coverages, s1 = _coverages(env, hdr, run_id)
    # Section 1 states the pool is not determined: the chips' figure is unknown.
    assert s1["biogenic_co2e_kg_reported_separately"] is None
    assert "factor" in s1["biogenic_co2e_reason"]
    for reader, cov in coverages.items():
        # 10 t x 1,700 = 17,000 kg is known, the chips' share is not, so neither is the
        # pool: it is listed with no amount, beside the reason section 1 gives. A report ends
        # that with the calls to make now.
        [pool] = [p for p in cov["excluded_pools"] if p["pool"] == "biogenic_co2"]
        why = pool.pop("co2e_kg_reason")
        assert pool == {"pool": "biogenic_co2", "co2e_kg": None, "reason": ISO}, reader
        assert (why == s1["biogenic_co2e_reason"]) == ("pack" in reader), reader
        assert why.split(", so bind")[0] == s1["biogenic_co2e_reason"].split(", so bind")[0]
        assert cov["covers_full_inventory"] is False, reader
        assert cov["note"] == "The interval describes ONLY the propagated amount above.", reader


def test_a_determined_pool_is_described_as_it_always_was(env):
    """The control: chips loaded with 1,500 kg CO2/t, so the pool is stated."""
    hdr, run_id = _pellets_and_chips(env, "1500")
    coverages, s1 = _coverages(env, hdr, run_id)
    # 10 t x 1,700 + 5 t x 1,500 = 24,500 kg.
    assert s1["biogenic_co2e_kg_reported_separately"] == pytest.approx(24500.0)
    for reader, cov in coverages.items():
        assert [p for p in cov["excluded_pools"] if p["pool"] == "biogenic_co2"] == [
            {"pool": "biogenic_co2", "co2e_kg": 24500.0, "reason": ISO}], reader
        assert cov["covers_full_inventory"] is False, reader


def test_a_run_stored_before_the_pool_existed_is_described_as_it_always_was(env):
    """A run computed before the pool could be not determined stored NULL and froze no
    reasons: its coverage, and so its pack's hash, must not move."""
    from app.models import CalculationRun

    assert _load(env, "generic", GENERIC + "electricity,,kWh,0.2,GB,2024,AR6,\n") in (None, 0)
    hdr = _org(env, "OldRunCo")
    _bind(env, hdr, "grid", _factors(env)[0][0], category="electricity", subcategory="",
          qty=1000, unit="kWh")
    run_id = _run(env, hdr)["run"]["id"]
    s = env[1]()
    try:
        s.get(CalculationRun, run_id).total_biogenic_co2e = None
        s.commit()
    finally:
        s.close()
    coverages, _s1 = _coverages(env, hdr, run_id)
    for reader, cov in coverages.items():
        assert cov["excluded_pools"] == [], reader
        assert cov["covers_full_inventory"] is True, reader


# --- a DESNZ figure the loader could not place ---------------------------------------------

def test_an_outside_of_scopes_figure_with_no_in_scope_partner_is_named_as_skipped(env, capsys):
    orphan = "Outside of Scopes,Outside of scopes,Biomass,Wood pellets,,,tonnes,kg CO2e,1650.00\n"
    assert _load(env, "defra", DESNZ + orphan) in (None, 0)
    out = capsys.readouterr().out.splitlines()
    assert "(skipped 1, superseded 0 prior)" in out[-1]
    assert out[:-1] == [
        "skipped: 'Outside of scopes' Biomass / Wood pellets (tonne): biogenic CO2 1650.0 kg "
        "per tonne was not loaded: no in-scope factor of the same fuel and unit prices "
        "burning it, so no factor carries it"]
    # The chips' figure still lands on the chips' Scope 1 row; the pellets' lands nowhere.
    assert sorted(b for (*_r, b) in _factors(env) if b is not None) == [1500.0]
    assert _factors(env, value=1650.0) == []


def test_a_second_different_figure_for_one_fuel_is_named_as_skipped(env, capsys):
    again = ("Outside of Scopes,Outside of scopes - biomass,Biomass,Wood chips,,,tonnes,"
             "kg CO2e,1480.00\n")
    assert _load(env, "defra", DESNZ + again) in (None, 0)
    out = capsys.readouterr().out.splitlines()
    assert "(skipped 1, superseded 0 prior)" in out[-1]
    assert out[:-1] == [
        "skipped: 'Outside of scopes' Biomass / Wood chips (tonne): biogenic CO2 1480.0 kg "
        "per tonne was not loaded: another 'Outside of scopes' row of the same fuel and unit "
        "publishes 1500.0, which is used"]
    # The same figure published twice is one figure, placed once: nothing is skipped.
    same = again.replace("1480.00", "1500.00")
    assert _load(env, "defra", DESNZ + same, version="2024.1") in (None, 0)
    assert "(skipped 0," in capsys.readouterr().out.splitlines()[-1]

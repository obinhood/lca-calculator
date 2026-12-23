"""The biogenic CO2 pool is NOT DETERMINED, never 0.0, where a factor of biogenic origin
carries no figure, and every reader of the pool carries the null and its reason.

CC-07: every reader rendered `total_biogenic_co2e or 0.0`, so a run that burned a biomass
fuel nobody loaded a biogenic figure for reported that it released no biogenic CO2. The rule
is services/biogenic, called by calc, the product LCA and every renderer.

The corporate cases drive the real API over one SQLite file built by the application's
engine factory (the fixture and helpers of tests/test_biogenic_loading.py); the
consolidation and comparative cases run compute_co2e and the renderer on the shared
in-memory database. The figures are worked by hand beside each assertion.
"""
import csv
import io

import pytest

from app.models import (ActivityRecord, EmissionFactor, LcaAssessment, LcaItem,
                        Organisation, ReportingEntity)
from app.reports.esrs_e1 import esrs_e1_report
from app.services.calc import compute_co2e
from tests.test_biogenic_loading import (GENERIC, _bind, _factors, _load, _readings, _run)
from tests.test_factor_load_vintage import _org, env  # noqa: F401  (the shared fixture)
from tests.test_prior_period_comparative import two_years  # noqa: F401  (FY24 + FY25 runs)


def test_a_biogenic_fuel_with_no_figure_leaves_the_pool_not_determined(env):
    body = (GENERIC + "biomass,wood pellets,tonne,50,GB,2024,AR6,\n"
            "electricity,,kWh,0.2,GB,2024,AR6,\n")
    assert _load(env, "generic", body) != 2
    pellets = _factors(env, category="biomass")[0][0]
    grid = _factors(env, category="electricity")[0][0]
    hdr = _org(env, "UnknownPelletCo")
    aid = _bind(env, hdr, "pellet boiler", pellets, category="biomass",
                subcategory="wood pellets", qty=10, unit="tonne")
    _bind(env, hdr, "grid", grid, category="electricity", subcategory="", qty=1000, unit="kWh")
    s = _run(env, hdr)
    # The totals are unaffected: 10 t x 50 + 1,000 kWh x 0.2 = 700 kg.
    assert s["total_co2e"] == pytest.approx(10 * 50.0 + 1000 * 0.2)
    readings, lin = _readings(env, hdr, s["run"]["id"])
    for route, values_reasons in readings.items():
        values, reasons = values_reasons
        # Burning 10 t of pellets released biogenic CO2 nobody loaded a figure for: the
        # pool is unknown, and 0.0 would state that they released none.
        assert values and all(v is None for v in values), (route, values)
        assert reasons and all("not determined" in r and f"factor {pellets}" in r
                               for r in reasons), (route, reasons)
    [line] = [li for li in lin["line_items"]
              if li["activity"]["id"] == aid and li["method"] == "location"]
    assert line["detail"]["biogenic_co2e"] is None
    assert "biogenic origin" in line["detail"]["biogenic_co2e_reason"]
    # The filed document is the renderer's payload: C6.7 exports blank, beside its reason.
    r = env[0].get("/export/cdp", headers=hdr, params={"run_id": s["run"]["id"]})
    assert r.status_code == 200, r.text
    rows = list(csv.reader(io.StringIO(r.text)))
    assert [v for _s, f, v in rows if f == "C6.7_biogenic_co2_tco2"] == [""]
    [why] = [v for _s, f, v in rows if f == "C6.7_biogenic_co2_reason"]
    assert f"factor {pellets}" in why


def test_a_run_with_no_biogenic_fuel_still_states_a_zero_pool(env):
    assert _load(env, "generic", GENERIC + "electricity,,kWh,0.2,GB,2024,AR6,\n") != 2
    hdr = _org(env, "GridOnlyCo")
    _bind(env, hdr, "grid", _factors(env)[0][0], category="electricity", subcategory="",
          qty=1000, unit="kWh")
    readings, _lin = _readings(env, hdr, _run(env, hdr)["run"]["id"])
    for route, (values, reasons) in readings.items():
        assert values and all(v == 0.0 for v in values), (route, values)
        assert reasons == [], (route, reasons)


def _pellet_factor(db, biogenic=None, category="biomass", subcategory="wood pellets",
                   unit="tonne", boundary=None):
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024, category=category,
                       subcategory=subcategory, unit=unit, gwp_set="AR6", value=50.0,
                       kg_co2_biogenic=biogenic, lca_boundary=boundary)
    db.add(f); db.commit(); db.refresh(f)
    return f


def test_a_line_weighted_out_of_the_consolidation_adds_exactly_zero(db):
    org = Organisation(name="Group", consolidation_approach="equity_share",
                       consolidation_approach_reason="Equity share reflects our interest.")
    db.add(org); db.commit(); db.refresh(org)

    def _entity(name, pct):
        e = ReportingEntity(organisation_id=org.id, name=name, equity_share_pct=pct,
                            accounting_category="joint_venture_incorporated",
                            in_consolidated_accounting_group=False,
                            equity_share_basis=f"{pct}% of the ordinary shares.")
        db.add(e); db.commit(); db.refresh(e)
        return e

    f = _pellet_factor(db)
    a = ActivityRecord(organisation_id=org.id, date="2025-06-01", category="biomass",
                       subcategory="wood pellets", description="", quantity=10, unit="tonne",
                       geo="GB", factor_id=f.id, entity_id=_entity("Leased", 0.0).id)
    db.add(a); db.commit()
    # A 0% equity share weights the line to 0 x (an unknown figure) = exactly 0 kg, so the
    # consolidated pool is determined...
    assert compute_co2e(db, org.id).total_biogenic_co2e == 0.0
    a.entity_id = _entity("JV", 40.0).id
    db.commit()
    # ...and at 40% it is 0.4 x an unknown, which is unknown.
    assert compute_co2e(db, org.id).total_biogenic_co2e is None


def test_a_product_assessment_carries_the_unknown_into_every_lca_report(env):
    client, Session = env[0], env[1]
    hdr = _org(env, "PelletMaker")
    s = Session()
    try:
        org = s.query(Organisation).filter(Organisation.name == "PelletMaker").one()
        unknown = _pellet_factor(s, unit="kg")
        known = _pellet_factor(s, biogenic=1.7, unit="kg", subcategory="wood pellets (known)")
        ids = {}
        for name, f, share in (("unknown", unknown, 1.0), ("known", known, 1.0),
                               ("allocated away", unknown, 0.0)):
            a = LcaAssessment(organisation_id=org.id, name=name, standard="en_15804",
                              functional_unit="1 t", functional_unit_quantity=1.0,
                              gwp_set="AR6")
            s.add(a); s.commit(); s.refresh(a)
            s.add(LcaItem(assessment_id=a.id, stage="A1-A3", quantity=1000, unit="kg",
                          factor_id=f.id, allocation_factor=share))
            s.commit()
            ids[name] = a.id
        unknown_id = unknown.id
    finally:
        s.close()
    for route in ("/reports/lca/{}", "/reports/epd/{}", "/reports/pef/{}", "/reports/rics/{}"):
        got = client.get(route.format(ids["unknown"]), headers=hdr).json()
        assert got["biogenic_co2_kg_separate"] is None, route
        assert f"factor {unknown_id}" in got.get("biogenic_co2_kg_separate_reason", ""), route
        # 1,000 kg x 1.7 kg CO2/kg = 1,700 kg where the figure was loaded.
        got = client.get(route.format(ids["known"]), headers=hdr).json()
        assert got["biogenic_co2_kg_separate"] == pytest.approx(1000 * 1.7), route
        assert "biogenic_co2_kg_separate_reason" not in got, route
        # Allocated 0 to this product, the unknown figure adds 0 x unknown = exactly 0 kg.
        got = client.get(route.format(ids["allocated away"]), headers=hdr).json()
        assert got["biogenic_co2_kg_separate"] == 0.0, route
        assert "biogenic_co2_kg_separate_reason" not in got, route


def test_the_esrs_comparative_states_no_movement_for_an_undetermined_pool(db, two_years):
    org, _p24, p25, r24, _r25 = two_years
    # FY25 adds a biomethane (green gas) boiler: Scope 1 by the "gas" rule, of biogenic
    # origin by its factor's labels, and with no biogenic figure loaded.
    f = _pellet_factor(db, category="gas", subcategory="biomethane", unit="kWh")
    db.add(ActivityRecord(organisation_id=org.id, date="2025-06-15", category="gas",
                          subcategory="biomethane", description="", quantity=10_000,
                          unit="kWh", geo="GB", factor_id=f.id))
    db.commit()
    r25 = compute_co2e(db, org.id, reporting_period_id=p25.id)
    assert r25.total_biogenic_co2e is None
    c = esrs_e1_report(db, org.id, run_id=r25.id, net_revenue_millions=10.0,
                       revenue_period_days=365, comparative_run_id=r24.id)["e1_6_comparative"]
    assert c["status"] == "computed", c.get("blockers")
    bio = c["figures"]["biogenic_co2_separate_tco2e"]
    # FY24 burned no biogenic fuel (a stated 0.0); FY25's pool is unknown, so there is no
    # movement to publish, not a fall to zero or a rise from it.
    assert bio["prior"] == 0.0 and bio["current"] is None
    assert bio["change"] is None and bio["status"] == "cannot_determine"

"""The shipped demo catalogue prices combustion methane at the NON-FOSSIL GWP.

CC-10: every combustion row of app/ef_catalog/defra_2024_demo.csv (and the grid row)
carried ch4_origin=fossil, so its CH4 was weighted at 29.8 (AR6) / 30 (AR5). The GHG
Protocol's "IPCC Global Warming Potential Values" v2.0 (Aug 2024), p.1: the fossil value
is for fossil fugitive sources and industrial processes; all other methane, combustion of
fossil fuels included, takes the non-fossil value — 27.0 (AR6) / 28 (AR5). That is the
rule services/gwp.py already states; the "biogenic" ch4_origin token selects that value.

The catalogue is seeded the way the container seeds it (scripts.init_db.seed_factors),
then priced through the API.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base, _make_engine
from app.models import EmissionFactor
from app.services.gwp import gas_masses_for_factor
from scripts.init_db import seed_factors


@pytest.fixture
def env(tmp_path):
    engine = _make_engine(f"sqlite:///{tmp_path / 'demo.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    s = Session()
    try:
        seed_factors(s)        # raises if a per-gas breakdown stops recomposing its value
    finally:
        s.close()

    def override():
        d = Session()
        try:
            yield d
        finally:
            d.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield TestClient(main_mod.app), Session
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()


def test_no_shipped_combustion_or_grid_row_uses_the_fossil_methane_key(env):
    s = env[1]()
    try:
        rows = [f for f in s.query(EmissionFactor)
                if f.kg_ch4 is not None and f.lca_boundary in ("combustion", "generation")]
        keys = {(f.category, f.subcategory): sorted(k for k in gas_masses_for_factor(f)
                                                    if k.startswith("CH4"))
                for f in rows}
    finally:
        s.close()
    # gas, diesel, two flights, train, car (combustion) and grid electricity (generation)
    assert len(keys) == 7
    assert set(map(tuple, keys.values())) == {("CH4_biogenic",)}, keys


@pytest.mark.parametrize("gwp_set, ch4, n2o", [("AR6", 27.0, 273.0), ("AR5", 28.0, 265.0)])
def test_a_gas_and_diesel_inventory_prices_combustion_ch4_at_the_non_fossil_value(
        env, gwp_set, ch4, n2o):
    client, _ = env
    key = client.post("/organisations", params={"name": "BoilerCo"}).json()["api_key"]
    hdr = {"X-API-Key": key}
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           "2024-06-01,gas,,boiler,100000,kWh,GB\n"
           "2024-06-01,diesel,,generator,1000,L,GB\n")
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": ("fuel.csv", csv.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    assert r.json()["mapping"]["auto"] == 2, r.json()
    run = client.post("/calculate/run", headers=hdr, params={"gwp_set": gwp_set})
    assert run.status_code == 200, run.text
    # Per-gas masses from the catalogue (kg gas per unit):
    #   gas    per kWh: CO2 0.17233, CH4 0.0003, N2O 0.00001
    #   diesel per L:   CO2 2.61842, CH4 0.0001, N2O 0.0002
    gas = 100000 * (0.17233 + 0.0003 * ch4 + 0.00001 * n2o)
    diesel = 1000 * (2.61842 + 0.0001 * ch4 + 0.0002 * n2o)
    # AR6: 18,316.0 + 2,675.72 = 20,991.72 kg (at the fossil 29.8 it was 18,400 + 2,676).
    # AR5: 18,338.0 + 2,674.22 = 21,012.22 kg (at the fossil 30 it was 18,398 + 2,674.42).
    assert run.json()["total_co2e"] == pytest.approx(gas + diesel)

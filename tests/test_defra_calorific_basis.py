"""A DESNZ energy factor carries its calorific-value basis, and a plain kWh line can only
ever be priced with the GROSS-CV figure.

CC-03: the DEFRA/DESNZ adapter relabelled "kWh (Net CV)" as plain "kWh" and left
"kWh (Gross CV)" unconvertible, so a UK gas bill in kWh — gross-CV, like the Government
factors meant for it (services/bill_extraction.gas_volume_to_kwh) — could be priced only
with the net-CV figure, about 10% high, and nothing on the factor said so.

The plain unit is the gross basis, which is what UK bills and DESNZ's own guidance use.
A net-CV factor keeps its basis IN its unit ("kWh_net_CV"), which no plain energy unit
converts to: such a line is excluded with a reason, never priced at the net figure.
"""
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import scripts.load_factors as LF
from app import main as main_mod
from app.database import Base, _make_engine
from app.ef_catalog.loaders.defra import parse_defra_flat_csv
from app.models import ActivityRecord, EmissionFactor
from app.services.resolver import propose_mapping
from app.services.units import UnitConversionError, are_compatible, convert

# The published DESNZ flat-file layout and UOM labels. The figures are illustrative: the
# gross row is the repository sample's natural gas (0.18293), the net row gross x 1.1078.
FLAT = """Scope,Level 1,Level 2,Level 3,Level 4,Column Text,UOM,GHG/Unit,GHG Conversion Factor 2024
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Gross CV),kg CO2e,0.18293
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Gross CV),kg CO2e of CO2 per unit,0.18256
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Gross CV),kg CO2e of CH4 per unit,0.00030
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Gross CV),kg CO2e of N2O per unit,0.00007
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Net CV),kg CO2e,0.20265
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Net CV),kg CO2e of CO2 per unit,0.20224
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Net CV),kg CO2e of CH4 per unit,0.00033
Scope 1,Fuels,Gaseous fuels,Natural gas,,,kWh (Net CV),kg CO2e of N2O per unit,0.00008
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _make_engine(f"sqlite:///{tmp_path / 'cv.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(LF, "SessionLocal", Session)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    path = tmp_path / "desnz_2024_flat.csv"
    path.write_text(FLAT)
    monkeypatch.setattr(sys, "argv", ["load_factors", "--source", "defra", "--file",
                                      str(path), "--version", "2024"])
    assert LF.main() in (None, 0)
    try:
        client = TestClient(main_mod.app)
        r = client.post("/organisations", params={"name": "GasCo"})
        assert r.status_code == 200, r.text
        yield client, Session, {"X-API-Key": r.json()["api_key"]}
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        engine.dispose()


def _factors(Session):
    s = Session()
    try:
        return {f.value: f.unit for f in s.query(EmissionFactor)}, {
            f.unit: f.id for f in s.query(EmissionFactor)}
    finally:
        s.close()


def _gas_line_after_binding(env, factor_id, unit="kWh", category="Fuels"):
    """Upload a 10,000 <unit> gas bill, bind it to `factor_id` by hand, run under AR5
    (the set DESNZ publishes in), and return (the gas line's co2e or None, exclusions)."""
    client, Session, hdr = env
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           f"2024-03-01,{category},Gaseous fuels / Natural gas,gas bill,10000,{unit},GB\n")
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": ("gas.csv", csv.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    s = Session()
    try:
        gas_id = s.query(ActivityRecord).filter(ActivityRecord.description == "gas bill").one().id
    finally:
        s.close()
    assert client.post(f"/mappings/{gas_id}/override", headers=hdr,
                       params={"factor_id": factor_id}).status_code == 200
    run = client.post("/calculate/run", headers=hdr, params={"gwp_set": "AR5"})
    assert run.status_code == 200, run.text
    body = run.json()
    lineage = client.get(f"/runs/{body['run']['id']}/lineage", headers=hdr).json()
    lines = [li for li in lineage["line_items"]
             if li["activity"]["id"] == gas_id and li["method"] == "location"]
    return (lines[0]["co2e"] if lines else None), body["exclusions"]


def test_the_gross_cv_row_loads_under_the_plain_unit_and_prices_a_gas_bill(env):
    by_value, by_unit = _factors(env[1])
    assert by_value[0.18293] == "kWh"
    co2e, exclusions = _gas_line_after_binding(env, by_unit["kWh"])
    # 10,000 kWh x 0.18293 kg CO2e/kWh (gross CV) = 1,829.3 kg. The per-gas lines
    # recompose exactly under AR5: 0.18256 + 0.00030 + 0.00007 = 0.18293.
    assert co2e == pytest.approx(10000 * 0.18293)
    assert exclusions == []


def test_the_net_cv_row_records_its_basis_and_never_prices_a_plain_kwh_line(env):
    by_value, by_unit = _factors(env[1])
    assert by_value[0.20265] == "kWh_net_CV"
    assert not are_compatible("kWh", "kWh_net_CV")
    # Bound by hand, the plain-kWh line is EXCLUDED with its reason — not priced at
    # 10,000 x 0.20265 = 2,026.5 kg (10.8% above the gross figure).
    co2e, exclusions = _gas_line_after_binding(env, by_unit["kWh_net_CV"])
    assert co2e is None
    assert any("kWh_net_CV" in str(x) for x in exclusions), exclusions
    # The reason names the two bases and the ways out, not pint's UndefinedUnitError.
    assert any("NET calorific-value basis" in str(x) and "GROSS one" in str(x)
               for x in exclusions), exclusions


def test_a_line_declared_net_cv_is_priced_with_the_net_row(env):
    _, by_unit = _factors(env[1])
    assert "kWh_net_CV" in by_unit, by_unit
    co2e, exclusions = _gas_line_after_binding(env, by_unit["kWh_net_CV"], unit="kWh_net_CV")
    # 10,000 kWh (net CV) x 0.20265 = 2,026.5 kg: the net figure, on a net quantity.
    assert co2e == pytest.approx(10000 * 0.20265)
    assert exclusions == []


def test_the_resolver_proposes_only_the_gross_row_for_a_plain_kwh_line(env):
    s = env[1]()
    try:
        hit = propose_mapping(s, "Fuels", "Gaseous fuels / Natural gas", None, "GB",
                              gwp_set="AR5", unit="kWh")
    finally:
        s.close()
    assert hit is not None
    assert (hit[0].unit, hit[0].value) == ("kWh", 0.18293)


@pytest.mark.parametrize("uom, unit", [
    ("kWh (Gross CV)", "kWh"), ("kWh (Net CV)", "kWh_net_CV"),
    ("GJ (Gross CV)", "GJ"), ("GJ (Net CV)", "GJ_net_CV"),
    ("MWh (net cv)", "MWh_net_CV"), ("kWh (NCV)", "kWh_net_CV"), ("kWh (GCV)", "kWh"),
    ("kWh", "kWh"), ("litres", "L"),
])
def test_every_cv_qualified_uom_is_mapped_by_its_basis(uom, unit):
    flat = ("Scope,Level 1,Level 2,Level 3,Level 4,Column Text,UOM,GHG/Unit,"
            "GHG Conversion Factor 2024\n"
            f"Scope 1,Fuels,Liquid fuels,Gas oil,,,{uom},kg CO2e,0.25\n")
    (row,) = parse_defra_flat_csv(flat.encode())
    assert row.unit == unit


@pytest.mark.parametrize("a, b", [("kWh", "kWh_net_CV"), ("kWh_net_CV", "kWh"),
                                  ("MWh", "GJ_net_CV"), (" kwh ", "kWh_net_CV")])
def test_a_refusal_between_calorific_bases_names_them_and_the_ways_out(a, b):
    with pytest.raises(UnitConversionError) as refused:
        convert(1.0, a, b)
    why = str(refused.value)
    assert "one is on a NET calorific-value basis (_net_CV) and the other on a GROSS one" in why
    assert "bind the fuel's factor on the quantity's basis" in why
    assert "record a net-CV quantity in '<unit>_net_CV'" in why


@pytest.mark.parametrize("a, b", [("tonne", "kWh_net_CV"), ("kWh_net_CV", "MWh_net_CV"),
                                  ("kWh", "kg")])
def test_a_refusal_that_is_not_about_the_basis_is_not_called_one(a, b):
    with pytest.raises(UnitConversionError) as refused:
        convert(1.0, a, b)
    assert "calorific" not in str(refused.value)


# --- the energy figure beside a net-CV line ------------------------------------------------

def _energy_after_binding(env, factor_unit, unit, category):
    """One 10,000 <unit> gas line in <category>, bound by hand to the <factor_unit> row and
    run; then (its co2e, SECR's energy_use_kwh, the ESOS report)."""
    client, Session, hdr = env
    _, by_unit = _factors(Session)
    co2e, exclusions = _gas_line_after_binding(env, by_unit[factor_unit], unit=unit,
                                               category=category)
    assert exclusions == []
    secr = client.get("/reports/secr", headers=hdr)
    esos = client.get("/reports/esos", headers=hdr)
    assert secr.status_code == 200 and esos.status_code == 200, (secr.text, esos.text)
    return co2e, secr.json()["energy_use_kwh"], esos.json()


@pytest.mark.parametrize("category, why", [
    ("gas", "NET calorific-value basis"),                     # the reason it has no kWh here
    ("Fuels", "energy-denominated activities outside the reported carriers (fuels)")])
def test_a_priced_net_cv_line_is_never_certified_into_the_gross_energy_figure(env, category,
                                                                             why):
    """SECR and ESOS state energy on the GROSS basis, the plain kWh of UK bills. A line
    recorded in kWh_net_CV and priced with the net factor cannot be added to that without
    the fuel's gross:net ratio, which nothing here holds: it was dropped from the kWh total
    while the figure still said complete (as a reported carrier, 'gas', with a note; as an
    unreported one, 'Fuels', with no word at all, since no list knew the unit for energy)."""
    co2e, energy, esos = _energy_after_binding(env, "kWh_net_CV", "kWh_net_CV", category)
    # Priced: 10,000 kWh (net CV) x 0.20265 kg/kWh = 2,026.5 kg, inside Scope 1.
    assert co2e == pytest.approx(10000 * 0.20265)
    # Its energy is in no carrier of the kWh total, so the total is not the whole: refused.
    assert energy["total_kwh"] == 0.0
    assert energy["complete"] is False, energy
    stored = category.lower()       # the upload stores a category lowercased
    assert energy.get("carriers_omitted") == {stored: 1}, energy
    assert any(why in n for n in energy["notes"]), energy["notes"]
    assert esos["report_ready"] is False and esos["carriers_omitted"] == [stored], esos


def test_a_gross_line_of_a_reported_carrier_is_counted_and_certified(env):
    """The control, varying only the line's basis: 10,000 kWh of gas on the gross row is
    10,000 kWh of energy use, and nothing is left out."""
    co2e, energy, esos = _energy_after_binding(env, "kWh", "kWh", "gas")
    # 10,000 kWh x 0.18293 kg/kWh (gross CV) = 1,829.3 kg.
    assert co2e == pytest.approx(10000 * 0.18293)
    assert energy["gas"] == pytest.approx(10000.0) and energy["total_kwh"] == pytest.approx(10000.0)
    assert energy["complete"] is True and "carriers_omitted" not in energy, energy
    assert esos["report_ready"] is True and esos["carriers_omitted"] == [], esos

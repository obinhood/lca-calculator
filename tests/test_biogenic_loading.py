"""Both operator loaders carry biogenic CO2 from the factor file to every report.

CC-07: FactorRow had no biogenic field, so neither operator loader could store one. The
generic loader dropped a kg_co2_biogenic column without a word, and the DESNZ adapter loaded
each 'Outside of scopes' row as a factor of its own, which a line could be bound to and
priced INTO the scopes. A wood-chip boiler's run then reported a biogenic pool of 0.0 in
every renderer, beside a Scope 1 figure that excludes that CO2 by construction.

Every case loads through scripts.load_factors as an operator runs it, against one SQLite
file built by the application's engine factory, then drives the real API: an upload, a
binding by hand, POST /calculate/run and the report routes. The figures are worked by hand
beside each assertion.
"""
import sys

import pytest

import scripts.load_factors as LF
from app.ef_catalog.loaders.defra import parse_defra_flat_csv
from app.models import ActivityRecord, EmissionFactor
from tests.test_factor_load_vintage import _org, env  # noqa: F401  (the shared fixture)

GENERIC = "category,subcategory,unit,value,geography,year,gwp_set,kg_co2_biogenic\n"

# DESNZ publishes a biomass fuel twice: a Scope 1 row (CH4 and N2O only; its CO2 line is
# 0.00 because that CO2 is biogenic) and an 'Outside of scopes' row carrying the biogenic
# CO2 itself. Illustrative figures: 40 kg CO2e/t in scope (CH4 10 + N2O 30, AR5) and
# 1,500 kg CO2/t outside the scopes. The WTT row shares the fuel's labels; its figure is the
# upstream supply chain, and the CO2 released when the chips burn is not part of it.
DESNZ = (
    "Scope,Level 1,Level 2,Level 3,Level 4,Column Text,UOM,GHG/Unit,GHG Conversion Factor 2024\n"
    "Scope 1,Bioenergy,Biomass,Wood chips,,,tonnes,kg CO2e,40.00\n"
    "Scope 1,Bioenergy,Biomass,Wood chips,,,tonnes,kg CO2e of CO2 per unit,0.00\n"
    "Scope 1,Bioenergy,Biomass,Wood chips,,,tonnes,kg CO2e of CH4 per unit,10.00\n"
    "Scope 1,Bioenergy,Biomass,Wood chips,,,tonnes,kg CO2e of N2O per unit,30.00\n"
    "Scope 3,WTT- bioenergy,Biomass,Wood chips,,,tonnes,kg CO2e,20.00\n"
    "Outside of Scopes,Outside of scopes,Biomass,Wood chips,,,tonnes,kg CO2e,1500.00\n")


def _load(env, source, body, version="2024"):
    """scripts.load_factors, exactly as an operator runs it; its exit code (2 = refused)."""
    _c, _S, tmp, monkeypatch = env
    path = tmp / f"load_{len(list(tmp.iterdir()))}.csv"
    path.write_text(body)
    monkeypatch.setattr(sys, "argv", ["load_factors", "--source", source, "--file",
                                      str(path), "--version", version])
    return LF.main()


def _factors(env, **where):
    s = env[1]()
    try:
        q = s.query(EmissionFactor)
        for k, v in where.items():
            q = q.filter(getattr(EmissionFactor, k) == v)
        return [(f.id, f.category, f.subcategory, f.kg_co2_biogenic) for f in q]
    finally:
        s.close()


def _bind(env, hdr, tag, factor_id, *, category, subcategory, qty, unit):
    """Upload one line and bind it to ``factor_id`` by hand."""
    client, Session = env[0], env[1]
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           f"2025-03-01,{category},{subcategory},{tag},{qty},{unit},GB\n")
    r = client.post("/activities/upload_csv", headers=hdr,
                    files={"file": (f"{tag}.csv", csv.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    s = Session()
    try:
        aid = s.query(ActivityRecord).filter(ActivityRecord.description == tag).one().id
    finally:
        s.close()
    r = client.post(f"/mappings/{aid}/override", headers=hdr, params={"factor_id": factor_id})
    assert r.status_code == 200, r.text
    return aid


def _run(env, hdr, gwp_set="AR6"):
    r = env[0].post("/calculate/run", headers=hdr, params={"gwp_set": gwp_set})
    assert r.status_code == 200, r.text
    return r.json()


def _found(payload, key):
    """Every value stored under ``key`` anywhere in a nested payload."""
    out = []
    if isinstance(payload, dict):
        for k, v in payload.items():
            if k == key:
                out.append(v)
            out.extend(_found(v, key))
    elif isinstance(payload, list):
        for v in payload:
            out.extend(_found(v, key))
    return out


# (route, the pool's key, the key its reason travels under, kg or tonnes)
READERS = [
    ("/results/summary", "biogenic_co2e_separate", "biogenic_co2e_separate_reason", 1.0),
    ("/reports/cdp", "C6.7_biogenic_co2_tco2", "C6.7_biogenic_co2_reason", 1000.0),
    ("/reports/gri", "biogenic_co2_tco2_all_scopes", "biogenic_co2_tco2_all_scopes_reason",
     1000.0),
    ("/reports/esrs_e1", "biogenic_co2_separate", "biogenic_co2_separate_reason", 1000.0),
    ("/reports/issb_s2", "biogenic_co2_separate", "biogenic_co2_separate_reason", 1000.0),
    ("/reports/sb253", "biogenic_co2_separate", "biogenic_co2_separate_reason", 1000.0),
    ("/reports/secr", "biogenic_co2_separate", "biogenic_co2_separate_reason", 1000.0),
    ("/assurance/evidence_pack", "biogenic_co2e_kg_reported_separately",
     "biogenic_co2e_reason", 1.0),
]


def _readings(env, hdr, run_id):
    """{route: (values under the pool's key, values under its reason key)} for one run."""
    out = {}
    for route, key, reason_key, _div in READERS:
        r = env[0].get(route, headers=hdr, params={"run_id": run_id})
        assert r.status_code == 200, (route, r.text)
        out[route] = (_found(r.json(), key), _found(r.json(), reason_key))
    lin = env[0].get(f"/runs/{run_id}/lineage", headers=hdr).json()
    out["lineage"] = ([lin["run"]["total_biogenic_co2e"]],
                      _found(lin["run"], "total_biogenic_co2e_reason"))
    return out, lin


def test_a_generic_biogenic_column_reaches_the_pool_and_every_report(env):
    assert _load(env, "generic", GENERIC + "biomass,wood pellets,tonne,50,GB,2024,AR6,1700\n") != 2
    [(fid, _c, _s, bio)] = _factors(env)
    assert bio == pytest.approx(1700.0)
    hdr = _org(env, "PelletCo")
    _bind(env, hdr, "pellet boiler", fid, category="biomass", subcategory="wood pellets",
          qty=10, unit="tonne")
    s = _run(env, hdr)
    # 10 t x 50 kg CO2e/t in the scopes = 500 kg; the CO2 of burning them is biogenic and
    # reported beside it: 10 t x 1,700 kg CO2/t = 17,000 kg = 17.0 t, never netted in.
    assert s["total_co2e"] == pytest.approx(10 * 50.0)
    readings, _lin = _readings(env, hdr, s["run"]["id"])
    for route, key, reason_key, div in READERS + [("lineage", "", "", 1.0)]:
        values, reasons = readings[route]
        assert values and all(v == pytest.approx(10 * 1700.0 / div) for v in values), route
        assert reasons == [], (route, reasons)


def test_the_desnz_outside_of_scopes_row_is_its_fuel_s_biogenic_figure(env):
    assert _load(env, "defra", DESNZ) != 2
    rows = _factors(env)
    # The 'Outside of scopes' row is a figure OF the Scope 1 fuel, never a factor a line
    # can be priced with: bound to one, its 1,500 kg would land inside the scopes.
    assert not [r for r in rows if r[1].lower().startswith("outside")], rows
    [(s1, _, _, s1_bio)] = [r for r in rows if r[1] == "Bioenergy"]
    [(wtt, _, _, wtt_bio)] = [r for r in rows if r[1] == "WTT- bioenergy"]
    assert s1_bio == pytest.approx(1500.0)
    assert wtt_bio is None

    hdr = _org(env, "ChipCo")
    _bind(env, hdr, "chip boiler", s1, category="bioenergy", subcategory="biomass / wood chips",
          qty=20, unit="tonne")
    _bind(env, hdr, "chip supply", wtt, category="wtt- bioenergy",
          subcategory="biomass / wood chips", qty=20, unit="tonne")
    s = _run(env, hdr, gwp_set="AR5")          # the set DESNZ publishes in
    # In the scopes: 20 t x 40 (CH4 10 + N2O 30) = 800 kg, plus the upstream supply
    # 20 t x 20 = 400 kg, so 1,200 kg. Outside them: 20 t x 1,500 = 30,000 kg = 30.0 t of
    # biogenic CO2 from the burn. The WTT line releases none of it, so it neither adds to
    # the pool nor leaves it undetermined.
    assert s["total_co2e"] == pytest.approx(20 * 40.0 + 20 * 20.0)
    readings, _lin = _readings(env, hdr, s["run"]["id"])
    for route, key, reason_key, div in READERS + [("lineage", "", "", 1.0)]:
        values, reasons = readings[route]
        assert values and all(v == pytest.approx(20 * 1500.0 / div) for v in values), route
        assert reasons == [], (route, reasons)


def test_each_outside_of_scopes_figure_lands_on_its_own_calorific_basis():
    flat = (DESNZ.splitlines()[0] + "\n"
            "Scope 1,Bioenergy,Biomass,Wood pellets,,,kWh (Net CV),kg CO2e,0.01100\n"
            "Scope 1,Bioenergy,Biomass,Wood pellets,,,kWh (Gross CV),kg CO2e,0.01000\n"
            "Outside of Scopes,Outside of scopes,Biomass,Wood pellets,,,kWh (Net CV),"
            "kg CO2e,0.35000\n"
            "Outside of Scopes,Outside of scopes,Biomass,Wood pellets,,,kWh (Gross CV),"
            "kg CO2e,0.32000\n")
    by_unit = {r.unit: getattr(r, "kg_co2_biogenic", None) for r in parse_defra_flat_csv(
        flat.encode())}
    # Net 0.35 on the net-CV row and gross 0.32 on the gross row: a figure crossing bases
    # would misstate the pool by the ~10% the two bases differ by.
    assert by_unit == {"kWh_net_CV": pytest.approx(0.35), "kWh": pytest.approx(0.32)}


@pytest.mark.parametrize("body", [
    # A misspelt column: its figures would be lost.
    "category,subcategory,unit,value,kg_co2_biogenics\nbiomass,wood pellets,tonne,50,1700\n",
    # A column the loader has never read.
    "category,subcategory,unit,value,biogenic_co2\nbiomass,wood pellets,tonne,50,1700\n",
    # A figure under a column with no name.
    "category,subcategory,unit,value,\nbiomass,wood pellets,tonne,50,1700\n",
    # A figure beyond the last column of the header.
    "category,subcategory,unit,value\nbiomass,wood pellets,tonne,50,1700\n",
    # The same column twice: one of the two would be dropped.
    "category,subcategory,unit,value,value\nbiomass,wood pellets,tonne,50,1700\n",
    # The same gas twice (the prefix is read in any case): one mass would be dropped.
    "category,unit,value,gas:SF6,GAS:SF6\nswitchgear,kg,24300,1.0,2.0\n",
    # A per-gas column that names no gas: its mass has nowhere to go.
    "category,unit,value,gas:\nswitchgear,kg,24300,1.0\n",
], ids=["misspelt", "unknown", "unnamed", "beyond-header", "duplicate", "gas-twice",
        "gas-unnamed"])
def test_a_column_the_generic_loader_does_not_read_is_refused(env, body, capsys):
    rc = _load(env, "generic", body)
    assert _factors(env) == []          # nothing written...
    assert rc == 2, rc                  # ...and the operator is told why
    assert "Refusing to load" in capsys.readouterr().err


def test_a_file_of_known_columns_still_loads(env):
    body = ("category,subcategory,unit,value,gwp_set,kg_co2_biogenic,gas:SF6\n"
            "switchgear,SF6 leakage,kg,24300,AR6,,1.0\n")
    assert _load(env, "generic", body) != 2
    assert len(_factors(env, category="switchgear")) == 1


@pytest.mark.parametrize("figure", ["-5", "nan", "inf"])
def test_an_unusable_biogenic_figure_skips_the_row(env, figure, capsys):
    body = GENERIC + f"biomass,wood pellets,tonne,50,GB,2024,AR6,{figure}\n"
    assert _load(env, "generic", body) != 2
    assert "skipped 1" in capsys.readouterr().out
    assert _factors(env) == []

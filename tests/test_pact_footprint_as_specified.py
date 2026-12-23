"""A received PACT footprint becomes a factor as Tech Specs v3.0.3 says, clause by clause.

Each test drives the real app (TestClient) over a SQLite file the migrations built: import
the footprint, materialise it, upload a purchase, bind it, run, and read what the run and
its reports say. Every expected figure is worked by hand beside its assertion, and each
case sits next to a control that differs from it only in the cause under test.

  * Gross, never netted (section 4.7.2). pcfExcludingBiogenicUptake INCLUDES land
    management and technological removals (each <= 0) and land-management biogenic CO2.
    The factor adds the declared removals back and carries that biogenic CO2 in its own
    pool, so a supplier's removal never cuts the buyer's gross total.
  * The vintage year is the year of the last instant INSIDE the reference period:
    referencePeriodEnd is "the end (exclusive)".
  * ipccCharacterizationFactors is a set. Two vintages declare a blended figure, which no
    single GWP set describes, in whatever order they are listed.
  * 'megabit second' is a data quantity times a time.

Validity (sections 4.6.1, 7.3) is pinned in tests/test_pact_validity_as_specified.py, and
the declared dqi ratings and primary share in tests/test_pact_declared_quality.py, both
over the fixtures and the journey defined here.
"""
import math
import shutil
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import SessionLocal, _make_engine
from app.models import ActivityRecord, CalculationRun, EmissionFactor, RemovalRecord
from app.services.units import are_compatible, convert
from tests.test_pact_materialise_race import _alembic

CSV_HEAD = "date,category,subcategory,description,quantity,unit,geo"


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    path = tmp_path_factory.mktemp("pact_as_specified") / "head.db"
    _alembic(path, "upgrade", "head")
    return path


@pytest.fixture
def env(tmp_path, migrated):
    """The real app over a copy of the migrated database, behind the app's engine factory."""
    path = tmp_path / "app.db"
    shutil.copy(migrated, path)
    engine = _make_engine(f"sqlite:///{path}",
                          connect_args={"check_same_thread": False, "timeout": 60})
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})

    def get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = get_db
    try:
        yield SimpleNamespace(client=TestClient(main_mod.app), Session=Session)
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


# --- the journey --------------------------------------------------------------------------

def _doc(pcf=None, drop=(), **top):
    """A conforming v3.0.3 footprint: 1 kilogram, calendar 2024, 2.0 kgCO2e of which 1.9
    fossil, AR6, best dqi, half primary data, Germany. `drop` removes pcf keys."""
    d = {
        "id": str(uuid.uuid4()), "specVersion": "3.0.3", "created": "2025-02-01T10:00:00Z",
        "status": "Active", "companyName": "Acme Chemicals GmbH",
        "companyIds": ["urn:pact:company:customcode:buyer-assigned:acme"],
        "productDescription": "Polypropylene homopolymer",
        "productIds": ["urn:pact:product:customcode:buyer-assigned:PP-1234"],
        "productNameCompany": "AcmePP 1234",
        "pcf": {
            "declaredUnitOfMeasurement": "kilogram", "declaredUnitAmount": "1",
            "productMassPerDeclaredUnit": "1",
            "referencePeriodStart": "2024-01-01T00:00:00Z",
            "referencePeriodEnd": "2025-01-01T00:00:00Z",
            "pcfExcludingBiogenicUptake": "2.0", "pcfIncludingBiogenicUptake": "2.0",
            "fossilCarbonContent": "0.5", "fossilGhgEmissions": "1.9",
            "packagingEmissionsIncluded": False, "exemptedEmissionsPercent": "1.0",
            "ipccCharacterizationFactors": ["AR6"], "crossSectoralStandards": ["ISO14067"],
            "primaryDataShare": "50", "geographyCountry": "DE",
            "dqi": {"technologicalDQR": "1", "geographicalDQR": "1", "temporalDQR": "1"},
        },
    }
    d["pcf"].update(pcf or {})
    for k in drop:
        d["pcf"].pop(k)
    d.update(top)
    return d


def _org(env):
    r = env.client.post("/organisations", params={"name": f"Buyer {uuid.uuid4().hex[:6]}"})
    assert r.status_code == 200, r.text
    return {"X-API-Key": r.json()["api_key"]}


def _org_id(env, hdr):
    return env.client.get("/me", headers=hdr).json()["organisation"]["id"]


def _import(env, hdr, doc):
    r = env.client.post("/pact/footprints/import", headers=hdr, json=doc)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _materialise(env, hdr, fp, **params):
    return env.client.post(f"/pact/footprints/{fp}/materialise", headers=hdr,
                           params={"category": "polymer", **params})


def _factor(env, hdr, doc, **params):
    """Import and materialise: the materialise answer."""
    r = _materialise(env, hdr, _import(env, hdr, doc), **params)
    assert r.status_code == 200, r.text
    return r.json()


def _upload(env, hdr, *rows, head=CSV_HEAD):
    """rows of (date, category, subcategory, description, quantity, unit, geo[, ...])."""
    with env.Session() as s:
        before = set(s.scalars(s.query(ActivityRecord.id).statement))
    body = head + "\n" + "".join(",".join(str(v) for v in r) + "\n" for r in rows)
    r = env.client.post("/activities/upload_csv", headers=hdr,
                        files={"file": ("acts.csv", body.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    with env.Session() as s:
        return sorted(set(s.scalars(s.query(ActivityRecord.id).statement)) - before)


def _purchase(env, hdr, date="2025-06-15", quantity=100, unit="kg", sub="", geo="DE"):
    return _upload(env, hdr, (date, "polymer", sub, "purchased polymer", quantity, unit,
                              geo))[0]


def _bind(env, hdr, fid, *aids):
    return env.client.post(f"/pact/factors/{fid}/bind", headers=hdr,
                           params={"activity_ids": ",".join(str(a) for a in aids)})


def _run(env, hdr):
    r = env.client.post("/calculate/run", headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


def _lines(env, hdr, run_id):
    """{activity id: (co2e, frozen detail)} for the run's location lines."""
    body = env.client.get(f"/runs/{run_id}/lineage", headers=hdr).json()
    return {li["activity"]["id"]: (li["co2e"], li["detail"])
            for li in body["line_items"] if li["method"] == "location"}


def _activity(env, aid):
    with env.Session() as s:
        a = s.get(ActivityRecord, aid)
        return {"factor_id": a.factor_id, "status": a.mapping_status,
                "basis": a.mapping_basis, "suggested": a.suggested_factor_id}


def _priced(env, hdr, doc, quantity=100, unit="kg"):
    """One purchase bound to the footprint's factor and run: (answer, run, line)."""
    aid = _purchase(env, hdr, quantity=quantity, unit=unit)
    m = _factor(env, hdr, doc)
    b = _bind(env, hdr, m["factor_id"], aid)
    assert b.status_code == 200, b.text
    run = _run(env, hdr)
    return m, run, _lines(env, hdr, run["run"]["id"])[aid]


def _walk(obj, key):
    """Every value under `key` anywhere in a JSON payload."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            yield from _walk(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)


def _sigma(*uncertainty_factors):
    """ecoinvent: sigma = 0.5 * sqrt(sum (ln U)^2), over the five pedigree factors and Ub."""
    return round(0.5 * math.sqrt(sum(math.log(u) ** 2 for u in uncertainty_factors)), 4)


# --- pact-numbers-01: gross, never netted ---------------------------------------------------

@pytest.mark.parametrize("pcf,gross,added_back", [
    # fossil 10, a land removal of -4 netted into the figure: 6 - (-4) = 10 gross.
    ({"fossilGhgEmissions": "10", "landManagementBiogenicCO2Removals": "-4",
      "pcfExcludingBiogenicUptake": "6", "pcfIncludingBiogenicUptake": "6"},
     10.0, {"landManagementBiogenicCO2Removals": "-4"}),
    # fossil 8, a technological removal of -3: 5 - (-3) = 8.
    ({"fossilGhgEmissions": "8", "technologicalCO2Removals": "-3",
      "pcfExcludingBiogenicUptake": "5", "pcfIncludingBiogenicUptake": "5"},
     8.0, {"technologicalCO2Removals": "-3"}),
    # both: 6 - (-2) - (-1) = 9.
    ({"fossilGhgEmissions": "9", "landManagementBiogenicCO2Removals": "-2",
      "technologicalCO2Removals": "-1", "pcfExcludingBiogenicUptake": "6",
      "pcfIncludingBiogenicUptake": "6"},
     9.0, {"landManagementBiogenicCO2Removals": "-2", "technologicalCO2Removals": "-1"}),
    # CONTROL, the same gross with no removal: 10.
    ({"fossilGhgEmissions": "10", "pcfExcludingBiogenicUptake": "10",
      "pcfIncludingBiogenicUptake": "10"}, 10.0, {}),
], ids=["land_removal", "technological_removal", "both", "control_no_removal"])
def test_a_declared_removal_is_added_back_and_never_nets_the_total(env, pcf, gross,
                                                                   added_back):
    hdr = _org(env)
    m, run, (co2e, detail) = _priced(env, hdr, _doc(pcf))
    assert m["factor"]["value"] == pytest.approx(gross)
    assert run["total_co2e"] == pytest.approx(100 * gross)       # 100 kg at the gross
    assert co2e == pytest.approx(100 * gross)
    assert detail["factor_value"] == pytest.approx(gross)
    derivation = m.get("derivation") or {}
    assert derivation.get("removals_added_back") == added_back, m
    # Disclosed, not booked: the supplier's removals are not the buyer's.
    with env.Session() as s:
        assert s.query(func.count(RemovalRecord.id)).scalar() == 0
        assert s.get(CalculationRun, run["run"]["id"]).total_removals_co2e is None


def test_the_shown_derivation_reproduces_the_factor(env):
    """(6 - (-4)) / 2 = 5 per kilogram for a footprint quoted per 2 kilograms."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc({"declaredUnitAmount": "2", "productMassPerDeclaredUnit": "2",
                                "fossilGhgEmissions": "10",
                                "landManagementBiogenicCO2Removals": "-4",
                                "pcfExcludingBiogenicUptake": "6",
                                "pcfIncludingBiogenicUptake": "6"}))
    derivation = m.get("derivation") or {}
    assert derivation.get("value_arithmetic") == "(6 - (-4)) / 2 = 5", m
    assert m["factor"]["value"] == pytest.approx(5.0)


@pytest.mark.parametrize("fossil,refused", [
    ("10", True), ("8", True), ("1E+1", True), ("7", False), ("6", False)],
    ids=["fossil_above_the_figure", "two_units_above_it", "above_it_written_1E+1",
         "control_one_unit_above_it", "control_fossil_inside_it"])
def test_a_figure_netting_a_removal_it_does_not_declare_is_refused(env, fossil, refused):
    """PARTIAL NETTING. pcfExcludingBiogenicUptake 6 cannot hold fossil emissions of 10
    unless something negative was netted into it; nothing is declared to add back, and the
    sign-only gate passed it as a factor of 6. Written to the unit, each figure is within
    0.5 of its unrounded value: 6 can trail the fossil emissions by 0.5 + 0.5 = 1, so 7 is
    rounding and 8 is netting. 1E+1 is 10, to the unit, however it is spelt."""
    hdr = _org(env)
    fp = _import(env, hdr, _doc({"fossilGhgEmissions": fossil,
                                 "pcfExcludingBiogenicUptake": "6",
                                 "pcfIncludingBiogenicUptake": "6"}))
    preview = env.client.get(f"/pact/footprints/{fp}/materialisation", headers=hdr).json()
    assert preview["can_materialise"] is not refused, preview
    r = _materialise(env, hdr, fp)
    if not refused:
        assert r.status_code == 200 and r.json()["factor"]["value"] == pytest.approx(6.0)
        return
    assert r.status_code == 422, r.text
    assert any("fossilGhgEmissions" in p for p in r.json()["problems"]), r.json()
    with env.Session() as s:
        assert s.query(func.count(EmissionFactor.id)).filter(
            EmissionFactor.source == "PACT").scalar() == 0


def test_a_net_negative_figure_is_priced_at_its_gross(env):
    """fossil 3 netted by a removal of -4 to -1: the gross is -1 - (-4) = 3."""
    hdr = _org(env)
    fp = _import(env, hdr, _doc({"fossilGhgEmissions": "3",
                                 "landManagementBiogenicCO2Removals": "-4",
                                 "pcfExcludingBiogenicUptake": "-1",
                                 "pcfIncludingBiogenicUptake": "-1"}))
    r = _materialise(env, hdr, fp)
    assert r.status_code == 200, r.text
    assert r.json()["factor"]["value"] == pytest.approx(3.0)


@pytest.mark.parametrize("field,value", [("landManagementBiogenicCO2Removals", "4"),
                                         ("technologicalCO2Removals", "1"),
                                         ("landManagementBiogenicCO2Emissions", "-1")])
def test_a_component_with_the_wrong_sign_never_becomes_a_factor(env, field, value):
    """A removal is <= 0 and an emission >= 0 (4.7.2). Read with the wrong sign, adding it
    back would subtract it. Refused by the import or by the materialisation, either way."""
    hdr = _org(env)
    imp = env.client.post("/pact/footprints/import", headers=hdr,
                          json=_doc({"fossilGhgEmissions": "1", field: value,
                                     "pcfExcludingBiogenicUptake": "6",
                                     "pcfIncludingBiogenicUptake": "6"}))
    if imp.status_code != 200:
        assert imp.status_code in (400, 422), imp.text
        return
    r = _materialise(env, hdr, imp.json()["id"])
    assert r.status_code == 422, r.text
    assert any(field in p for p in r.json()["problems"]), r.json()


@pytest.mark.parametrize("biogenic", ["3", None], ids=["biogenic_3", "control_fossil_10"])
def test_land_management_biogenic_co2_goes_to_the_separate_pool(env, biogenic):
    """The same 10 kgCO2e per kilogram, 3 of it land-management biogenic CO2: 100 kg prices
    7 x 100 = 700 in the total and 3 x 100 = 300 kg in the biogenic pool, which ESRS E1
    reports as 0.3 t."""
    hdr = _org(env)
    pcf = ({"fossilGhgEmissions": "7", "landManagementBiogenicCO2Emissions": biogenic}
           if biogenic else {"fossilGhgEmissions": "10"})
    pcf.update(pcfExcludingBiogenicUptake="10", pcfIncludingBiogenicUptake="10")
    m, run, (co2e, detail) = _priced(env, hdr, _doc(pcf))
    fossil, pool = (7.0, 3.0) if biogenic else (10.0, None)
    assert m["factor"]["value"] == pytest.approx(fossil)
    assert m["factor"].get("kg_co2_biogenic") == (pytest.approx(pool) if pool else None)
    assert run["total_co2e"] == pytest.approx(100 * fossil)
    frozen = env.client.get(f"/runs/{run['run']['id']}/lineage", headers=hdr).json()["run"]
    assert frozen["total_biogenic_co2e"] == pytest.approx(100 * (pool or 0.0))
    assert detail.get("biogenic_co2e") == (pytest.approx(100 * pool) if pool else None)
    esrs = env.client.get("/reports/esrs_e1", headers=hdr,
                          params={"run_id": run["run"]["id"]}).json()
    reported = list(_walk(esrs, "biogenic_co2_separate"))
    assert reported and all(t == pytest.approx(0.1 * (pool or 0.0)) for t in reported), reported


# --- pact-numbers-03: the vintage year -------------------------------------------------------

@pytest.mark.parametrize("end,year", [
    ("2025-01-01T00:00:00Z", 2024),          # the spec's exclusive form of calendar 2024
    ("2024-12-31T23:59:59Z", 2024),          # the same year, written inclusively
    ("2025-01-01T00:00:00.000Z", 2024),
    ("2025-01-01T00:00:00+01:00", 2024),     # midnight local: the supplier's 2024
    ("2024-07-01T00:00:00Z", 2024),          # CONTROL: a mid-year end was always right
    ("2025-01-01T00:00:00.5Z", 2025),        # CONTROL: half a second of 2025 is inside
])
def test_the_vintage_is_the_year_of_the_last_instant_inside_the_period(env, end, year):
    hdr = _org(env)
    fp = _import(env, hdr, _doc({"referencePeriodEnd": end}))
    preview = env.client.get(f"/pact/footprints/{fp}/materialisation", headers=hdr).json()
    assert (preview.get("factor_preview") or {}).get("year") == year, preview
    r = _materialise(env, hdr, fp)
    assert r.status_code == 200 and r.json()["factor"]["year"] == year, r.text


def test_the_two_spellings_of_one_period_score_one_temporal_tier(env):
    """Calendar 2024 against a purchase dated 2026-06-15: two years apart, temporal 2,
    overall (1 + 2 + 2 + 1 + 1) / 5 = 1.4, whichever way the period's end is written."""
    seen = []
    for end in ("2025-01-01T00:00:00Z", "2024-12-31T23:59:59Z"):
        hdr = _org(env)
        aid = _purchase(env, hdr, date="2026-06-15")
        m = _factor(env, hdr, _doc({"referencePeriodEnd": end}))
        assert _bind(env, hdr, m["factor_id"], aid).status_code == 200
        run = _run(env, hdr)
        _, detail = _lines(env, hdr, run["run"]["id"])[aid]
        dq = detail["data_quality"]
        seen.append((detail["factor_provenance"]["year"], dq["indicators"]["temporal"],
                     dq["overall"], dq["sigma_log"]))
    # sigma = 0.5 x sqrt(ln(1.02)^2 + ln(1.03)^2 + ln(1.05)^2): completeness 2, temporal 2, Ub.
    assert seen[0] == (2024, 2, 1.4, _sigma(1.00, 1.02, 1.03, 1.00, 1.00, 1.05)), seen
    assert seen[0] == seen[1], seen


# --- pact-numbers-04: one GWP vintage ---------------------------------------------------------

@pytest.mark.parametrize("vintages", [["AR5", "AR6"], ["AR6", "AR5"], ["AR4", "AR6"],
                                      ["AR5", "AR4"]])
def test_a_blend_of_vintages_is_refused_whatever_the_order(env, vintages):
    hdr = _org(env)
    fp = _import(env, hdr, _doc({"ipccCharacterizationFactors": vintages}))
    preview = env.client.get(f"/pact/footprints/{fp}/materialisation", headers=hdr).json()
    assert preview["can_materialise"] is False, preview
    r = _materialise(env, hdr, fp)
    assert r.status_code == 422, r.text
    blend = [p for p in r.json()["problems"] if "GWP set" in p]
    assert blend and all(v in blend[0] for v in vintages), r.json()
    assert "blend" in blend[0].lower(), blend


@pytest.mark.parametrize("vintages,gwp_set", [(["AR5"], "AR5"), (["AR6"], "AR6")])
def test_control_one_vintage_is_its_gwp_set(env, vintages, gwp_set):
    hdr = _org(env)
    assert _factor(env, hdr, _doc({"ipccCharacterizationFactors": vintages})
                   )["factor"]["gwp_set"] == gwp_set


# --- pact-numbers-11: megabit second -------------------------------------------------------------

def test_the_converter_reads_bits_as_information():
    # 1 Gbit*s = 1000 Mbit*s; a byte is 8 bits; 1 kbit*hour = 1000 bit x 3600 s = 3.6 Mbit*s;
    # unprefixed too, which pint derived from the old bit: 1 byte*hour = 8 x 3600 bit*s.
    for data, in_mbit_s in (("Gbit*s", 1000.0), ("GB*s", 8000.0), ("kbit*hour", 3.6),
                            ("bit*s", 1e-6), ("byte*hour", 0.0288)):
        assert are_compatible(data, "Mbit*s"), data
        assert convert(1, data, "Mbit*s") == pytest.approx(in_mbit_s)
    for not_data in ("hour", "s", "m**2*s", "Mb*s"):
        assert not are_compatible(not_data, "Mbit*s"), not_data
    # A bare name is read from the cache pint built from the old, dimensionless bit unless
    # that cache is rebuilt: a byte is 8e-6 Mbit, a baud one bit a second.
    for bare, other, ratio in (("byte", "Mbit", 8e-6), ("bit", "byte", 0.125),
                               ("baud", "bit/s", 1.0)):
        assert are_compatible(bare, other), bare
        assert convert(1, bare, other) == pytest.approx(ratio)


def test_a_megabit_second_footprint_prices_data_and_refuses_area(env):
    """2000 kgCO2e per 1000 megabit seconds is 2 per Mbit*s; 1 Gbit*s is 1000 Mbit*s."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc({"declaredUnitOfMeasurement": "megabit second",
                                "declaredUnitAmount": "1000",
                                "productMassPerDeclaredUnit": "1",
                                "fossilGhgEmissions": "2000",
                                "pcfExcludingBiogenicUptake": "2000",
                                "pcfIncludingBiogenicUptake": "2000"}))
    assert m["factor"]["unit"] == "Mbit*s", m["factor"]
    ids = dict(zip(("Gbit*s", "megabit*second", "m**2*s", "hour"), _upload(env, hdr, *[
        ("2025-06-15", "polymer", "", f"transfer {u}", 1, u, "DE")
        for u in ("Gbit*s", "megabit*second", "m**2*s", "hour")])))
    for unit, aid in ids.items():
        r = _bind(env, hdr, m["factor_id"], aid)
        assert r.status_code == (200 if "bit" in unit else 400), (unit, r.text)
    run = _run(env, hdr)
    lines = _lines(env, hdr, run["run"]["id"])
    assert lines[ids["Gbit*s"]][0] == pytest.approx(2000.0)
    assert lines[ids["megabit*second"]][0] == pytest.approx(2.0)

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
  * Validity (sections 4.6.1, 7.3): validityPeriodEnd, or referencePeriodEnd plus 3 years.
    A footprint prices nothing dated after it: not bound, approved, overridden or run.
  * The supplier's own dqi ratings (1 best, 5 worst) bound the line's pedigree, an absent
    one scores 5, and the primary-data share counts a footprint at its primaryDataShare.
  * 'megabit second' is a data quantity times a time.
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


@pytest.mark.parametrize("fossil,refused", [("10", True), ("6", False)],
                         ids=["fossil_above_the_figure", "control_fossil_inside_it"])
def test_a_figure_netting_a_removal_it_does_not_declare_is_refused(env, fossil, refused):
    """PARTIAL NETTING. pcfExcludingBiogenicUptake 6 cannot hold fossil emissions of 10
    unless something negative was netted into it; nothing is declared to add back, and the
    sign-only gate passed it as a factor of 6."""
    hdr = _org(env)
    fp = _import(env, hdr, _doc({"fossilGhgEmissions": fossil,
                                 "pcfExcludingBiogenicUptake": "6",
                                 "pcfIncludingBiogenicUptake": "6"}))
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


# --- pact-numbers-05: validity -----------------------------------------------------------------

EXPIRED_EXPLICIT = {"validityPeriodStart": "2025-01-01T00:00:00Z",
                    "validityPeriodEnd": "2026-01-01T00:00:00Z"}
VALID_EXPLICIT = {"validityPeriodStart": "2026-01-01T00:00:00Z",
                  "validityPeriodEnd": "2027-12-31T00:00:00Z"}


def _expired_default():
    """No validity period, referencePeriodEnd 2021-01-01: valid until 2024-01-01 (7.3)."""
    return _doc({"referencePeriodStart": "2020-01-01T00:00:00Z",
                 "referencePeriodEnd": "2021-01-01T00:00:00Z"})


@pytest.mark.parametrize("case", ["explicit", "default", "control"])
def test_an_activity_dated_after_the_validity_end_is_not_bound(env, case):
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2027-03-01")
    doc = {"explicit": _doc(**EXPIRED_EXPLICIT), "default": _expired_default(),
           "control": _doc(**VALID_EXPLICIT)}[case]
    m = _factor(env, hdr, doc)
    r = _bind(env, hdr, m["factor_id"], aid)
    if case == "control":
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 400, r.text
    reason = r.json()["error"]["context"]["skipped"][0]["reason"]
    until, clause = {"explicit": ("2026-01-01T00:00:00Z", "4.6.1"),
                     "default": ("2024-01-01T00:00:00Z", "7.3")}[case]
    for said in (f"valid until {until}", clause, "2027-03-01"):
        assert said in reason, (said, reason)
    assert _activity(env, aid)["factor_id"] != m["factor_id"]


@pytest.mark.parametrize("date,bound", [("2025-12-31", True), ("2026-01-01", False)])
def test_the_validity_end_is_exclusive(env, date, bound):
    """validityPeriodEnd 2026-01-01T00:00:00Z (excluding, 7.3): the day before is inside."""
    hdr = _org(env)
    aid = _purchase(env, hdr, date=date)
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    assert _bind(env, hdr, m["factor_id"], aid).status_code == (200 if bound else 400)


def test_an_activity_whose_coverage_runs_past_the_validity_end_is_not_bound(env):
    hdr = _org(env)
    aid = _upload(env, hdr, ("2025-06-01", "polymer", "", "purchased polymer", 100, "kg",
                             "DE", "2025-06-01", "2026-01-15"),
                  head=CSV_HEAD + ",coverage_start,coverage_end")[0]
    m = _factor(env, hdr, _doc(**EXPIRED_EXPLICIT))
    r = _bind(env, hdr, m["factor_id"], aid)
    assert r.status_code == 400, r.text
    assert "2026-01-15" in r.json()["error"]["context"]["skipped"][0]["reason"]


@pytest.mark.parametrize("valid", [False, True], ids=["expired", "control_valid"])
def test_an_expired_suggestion_is_not_approved(env, valid):
    """The mapping pass suggests the footprint's factor for a polymer purchase in DE; approving
    it would bind a figure no longer valid for the purchase's date."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if valid else EXPIRED_EXPLICIT)))
    aid = _purchase(env, hdr, date="2027-03-01")
    assert _activity(env, aid)["suggested"] == m["factor_id"]
    r = env.client.post(f"/mappings/{aid}/approve", headers=hdr)
    if valid:
        assert r.status_code == 200, r.text
        return
    assert r.status_code == 400, r.text
    assert "valid until 2026-01-01T00:00:00Z" in r.json()["detail"], r.json()
    assert _activity(env, aid)["factor_id"] is None


@pytest.mark.parametrize("valid", [False, True], ids=["expired", "control_valid"])
def test_an_expired_footprint_is_not_overridden_onto_an_activity(env, valid):
    hdr = _org(env)
    aid = _purchase(env, hdr, date="2027-03-01")
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if valid else EXPIRED_EXPLICIT)))
    r = env.client.post(f"/mappings/{aid}/override", headers=hdr,
                        params={"factor_id": m["factor_id"]})
    assert r.status_code == (200 if valid else 400), r.text
    assert (_activity(env, aid)["factor_id"] == m["factor_id"]) is valid


@pytest.mark.parametrize("how", ["automatic", "person", "control_valid"])
def test_a_line_resting_on_an_expired_footprint_is_not_priced(env, how):
    """A binding that exists already: made by the mapping pass (an exact match on category,
    subcategory and geography), or by a person before validity was enforced. The run
    releases it for review, journalled, as it releases a withdrawn footprint's lines."""
    hdr = _org(env)
    m = _factor(env, hdr, _doc(**(VALID_EXPLICIT if how == "control_valid"
                                  else EXPIRED_EXPLICIT)))
    aid = _purchase(env, hdr, date="2027-03-01", sub="Acme Chemicals GmbH")
    assert _activity(env, aid)["factor_id"] == m["factor_id"]      # bound automatically
    if how == "person":
        with env.Session() as s:
            s.get(ActivityRecord, aid).mapping_status = "overridden"
            s.commit()
    run = _run(env, hdr)
    lines = _lines(env, hdr, run["run"]["id"])
    if how == "control_valid":
        assert lines[aid][0] == pytest.approx(200.0)              # 100 kg at 2.0
        return
    assert aid not in lines and run["total_co2e"] == pytest.approx(0.0), run["total_co2e"]
    assert _activity(env, aid) == {
        "factor_id": None, "status": "needs_review", "suggested": None,
        "basis": ("pact_footprint_withdrawn_auto" if how == "automatic"
                  else "pact_footprint_withdrawn")}
    events = env.client.get("/mappings/audit", headers=hdr,
                            params={"activity_id": aid}).json()["events"]
    assert events[-1]["action"] == "unmapped" and events[-1]["actor"] == "engine", events
    assert "valid until 2026-01-01T00:00:00Z" in events[-1]["note"], events[-1]


def test_a_footprint_whose_validity_cannot_be_read_is_never_used(env):
    """validityPeriodEnd 'soon' names no instant: nothing shows the footprint valid for
    any date. Refused by the import or by the materialisation, either way."""
    hdr = _org(env)
    imp = env.client.post("/pact/footprints/import", headers=hdr,
                          json=_doc(validityPeriodEnd="soon"))
    if imp.status_code != 200:
        assert imp.status_code in (400, 422), imp.text
        return
    r = _materialise(env, hdr, imp.json()["id"])
    assert r.status_code == 422, r.text
    assert any("validityPeriodEnd" in p for p in r.json()["problems"]), r.json()


# --- pact-numbers-06: declared data quality ----------------------------------------------------

@pytest.mark.parametrize("dqi,share,indicators,overall,sigma,primary", [
    # best ratings: reliability 1 (supplier_specific), completeness 2 (no gas breakdown),
    # temporal 1 (2025 against 2024), geography 1 (DE = DE), technology 1 (bound exactly).
    ({"technologicalDQR": "1", "geographicalDQR": "1", "temporalDQR": "1"}, "100",
     {"reliability": 1, "completeness": 2, "temporal": 1, "geographical": 1,
      "technological": 1}, 1.2, _sigma(1.00, 1.02, 1.00, 1.00, 1.00, 1.05), 100.0),
    # worst ratings bound technology, geography and time at 5: (1+2+5+5+5)/5 = 3.6.
    ({"technologicalDQR": "5", "geographicalDQR": "5", "temporalDQR": "5"}, "0",
     {"reliability": 1, "completeness": 2, "temporal": 5, "geographical": 5,
      "technological": 5}, 3.6, _sigma(1.00, 1.02, 1.50, 1.10, 2.00, 1.05), 0.0),
    # no dqi: scored as the worst, as the import warning promises.
    (None, "0",
     {"reliability": 1, "completeness": 2, "temporal": 5, "geographical": 5,
      "technological": 5}, 3.6, _sigma(1.00, 1.02, 1.50, 1.10, 2.00, 1.05), 0.0),
    # fractional ratings round UP to a whole pedigree score: 2.0 -> 2, 1.5 -> 2, 2.5 -> 3.
    ({"technologicalDQR": "2.0", "geographicalDQR": "1.5", "temporalDQR": "2.5"}, "62.5",
     {"reliability": 1, "completeness": 2, "temporal": 3, "geographical": 2,
      "technological": 2}, 2.0, _sigma(1.00, 1.02, 1.10, 1.01, 1.05, 1.05), 62.5),
], ids=["best", "worst", "absent", "fractional"])
def test_the_declared_dqi_bounds_the_line_pedigree(env, dqi, share, indicators, overall,
                                                   sigma, primary):
    hdr = _org(env)
    doc = _doc({"primaryDataShare": share, **({"dqi": dqi} if dqi else {})},
               drop=() if dqi else ("dqi",))
    _, run, (_, detail) = _priced(env, hdr, doc)
    dq = detail["data_quality"]
    assert dq["indicators"] == indicators, dq
    assert dq["overall"] == overall and dq["sigma_log"] == sigma, dq
    assert run["method_split"]["primary_data_share_pct"] == pytest.approx(primary)


def test_the_primary_data_share_counts_a_footprint_at_its_declared_share(env):
    """Two 100 kg purchases at 2.0 kg/kg: one on the footprint (primaryDataShare 62.5), one
    on an industry average. Primary data: 0.625 x 200 = 125 of 400 kg = 31.25%."""
    hdr = _org(env)
    on_pact, on_average = _upload(env, hdr, *[
        ("2025-06-15", "polymer", "", f"purchased polymer {i}", 100, "kg", "DE")
        for i in (1, 2)])
    m = _factor(env, hdr, _doc({"primaryDataShare": "62.5"}))
    assert _bind(env, hdr, m["factor_id"], on_pact).status_code == 200
    with env.Session() as s:
        average = EmissionFactor(source="INDUSTRY", version="1", geography="DE", year=2024,
                                 category="polymer", subcategory="", unit="kg",
                                 gwp_set="AR6", value=2.0, method_type="average_data",
                                 organisation_id=_org_id(env, hdr))
        s.add(average)
        s.commit()
        average_id = average.id
    assert env.client.post(f"/mappings/{on_average}/override", headers=hdr,
                           params={"factor_id": average_id}).status_code == 200
    assert env.client.post("/activities/ghgp-categories", headers=hdr,
                           params={"category": "polymer", "ghgp_category": 1}
                           ).status_code == 200
    run = _run(env, hdr)
    assert run["total_co2e"] == pytest.approx(400.0)
    assert run["method_split"]["primary_data_share_pct"] == pytest.approx(31.25)
    assert run["scope3_ghgp"]["categories"]["1"]["primary_data_pct"] == pytest.approx(31.25)
    shown = [f for f in run["derivations"]["figures"] if f["figure"] == "Primary-data share"]
    assert [t["value"] for t in shown[0]["terms"]] == [pytest.approx(125.0),
                                                       pytest.approx(400.0)], shown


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

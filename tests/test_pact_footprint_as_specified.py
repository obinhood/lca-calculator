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
import json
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
from app.models import (ActivityRecord, CalculationRun, EmissionFactor, Organisation,
                        RemovalRecord)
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

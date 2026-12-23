"""POST /demo/seed — one-click populate: loads the sample activities and runs a calculation."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from app.database import Base
from app import main as main_mod
from app.models import EmissionFactor, ActivityRecord


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def override():
        d = Session()
        try:
            yield d
        finally:
            d.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    c = TestClient(main_mod.app)
    # seed one factor so at least one demo activity maps and the run has a non-zero total
    s = Session()
    s.add(EmissionFactor(source="T", version="1", geography="GB", year=2024,
                         category="electricity", subcategory="", unit="kWh",
                         gwp_set="AR6", value=0.17))
    s.commit(); s.close()
    key = c.post("/organisations", params={"name": "DemoCo"}).json()["api_key"]
    yield c, {"X-API-Key": key}, Session
    main_mod.app.dependency_overrides.clear()


def test_seed_populates_activities_and_a_run(client):
    c, hdr, _ = client
    r = c.post("/demo/seed", headers=hdr)
    assert r.status_code == 200
    body = r.json()
    from app.main import _DEMO_ACTIVITIES
    assert body["seeded_activities"] == len(_DEMO_ACTIVITIES)
    assert body["already_had_activities"] is False
    assert body["run_id"] is not None
    # only the electricity factor is seeded in this fixture, so the total is the electricity
    # rows x 0.17 — proves the sample rows actually map and compute.
    elec = sum(q for (_d, cat, _s, _desc, q, _u, _g) in _DEMO_ACTIVITIES if cat == "electricity")
    assert body["total_co2e_kg"] == pytest.approx(elec * 0.17)


def test_seed_is_idempotent(client):
    c, hdr, Session = client
    c.post("/demo/seed", headers=hdr)
    r2 = c.post("/demo/seed", headers=hdr)               # second click
    assert r2.status_code == 200
    body = r2.json()
    assert body["seeded_activities"] == 0                # did not re-insert
    assert body["already_had_activities"] is True
    assert body["run_id"] is not None                    # but still (re)computed a run
    from app.main import _DEMO_ACTIVITIES
    db = Session()
    org = db.query(ActivityRecord).count()
    db.close()
    assert org == len(_DEMO_ACTIVITIES)                   # exactly one demo set, not doubled


def test_seed_requires_api_key(client):
    c, _, _ = client
    # org-scoped: 401 whether the header is missing or the key is wrong
    assert c.post("/demo/seed").status_code == 401
    assert c.post("/demo/seed", headers={"X-API-Key": "bogus"}).status_code == 401


# --- the demo shows the platform, not a subset -------------------------------------------

def test_the_demo_seeds_the_subsystems_it_used_to_omit(db):
    """POST /demo/seed populated exactly two tables, so an evaluator landed on a
    spend-and-energy calculator and saw none of the hourly matching, series screening or
    Scope 3 screen the product is largely made of."""
    from app.models import (HourlyLoad, GranularCertificate, HourlyGridIntensity,
                            ReportingPeriod, Scope3CategoryDeclaration, ActivityRecord)
    from app.services.demo_seed import seed_all
    from app.services.calc import compute_co2e
    from app.models import Organisation

    org = Organisation(name="DemoSeedOrg"); db.add(org); db.commit(); db.refresh(org)
    db.add(ActivityRecord(organisation_id=org.id, date="2025-06-01",
                          category="electricity", subcategory="", description="",
                          quantity=1000.0, unit="kWh", geo="GB"))
    db.commit()
    run = compute_co2e(db, org.id, gwp_set="AR6")
    out = seed_all(db, org.id, run=run)

    assert out["reporting_period"]["label"] == "FY2025"
    assert out["prior_period"]["label"] == "FY2024"
    assert out["hourly_scope2"]["seeded"] is True
    assert db.query(HourlyLoad).filter(HourlyLoad.organisation_id == org.id).count() == 24
    assert db.query(GranularCertificate).filter(
        GranularCertificate.organisation_id == org.id).count() > 0
    assert db.query(HourlyGridIntensity).count() == 24
    assert db.query(Scope3CategoryDeclaration).filter(
        Scope3CategoryDeclaration.organisation_id == org.id).count() == 15
    assert out["series_screening"]["activities_enrolled"] >= 1


def test_the_demo_seed_is_idempotent(db):
    from app.models import Organisation, HourlyLoad
    from app.services.demo_seed import seed_all
    org = Organisation(name="DemoIdemOrg"); db.add(org); db.commit(); db.refresh(org)
    seed_all(db, org.id)
    seed_all(db, org.id)
    seed_all(db, org.id)
    assert db.query(HourlyLoad).filter(HourlyLoad.organisation_id == org.id).count() == 24


def test_the_demo_never_declares_a_category_included_without_lines(db):
    """The first version guessed which categories carried lines and declared category 5
    included when it had none — the demo shipping the exact defect the product catches."""
    from app.models import Organisation, ActivityRecord, Scope3CategoryDeclaration
    from app.services.demo_seed import seed_all, scope3_categories_in_run
    from app.services.calc import compute_co2e

    org = Organisation(name="DemoScreenOrg"); db.add(org); db.commit(); db.refresh(org)
    db.add(ActivityRecord(organisation_id=org.id, date="2025-06-01",
                          category="electricity", subcategory="", description="",
                          quantity=1000.0, unit="kWh", geo="GB"))
    db.commit()
    run = compute_co2e(db, org.id, gwp_set="AR6")
    in_run = scope3_categories_in_run(db, run)
    out = seed_all(db, org.id, run=run)

    included = {d.category for d in db.query(Scope3CategoryDeclaration).filter(
        Scope3CategoryDeclaration.organisation_id == org.id,
        Scope3CategoryDeclaration.status == "included").all()}
    assert included <= in_run, (
        f"declared included without lines: {sorted(included - in_run)}")
    assert out["scope3_screen"]["categories_declared"] == 15


def test_the_bill_validator_is_reachable():
    """463 lines of validation logic with no endpoint, no import, no caller."""
    import app.main as main_mod
    paths = {getattr(r, "path", "") for r in main_mod.app.routes}
    assert "/bills/validate" in paths


# --- one database, many organisations: the hosted demo ----------------------------------
#
# Every visitor's workspace on the hosted demo lives in ONE database. The seed wrote its
# certificates under fixed references, and (issuer, certificate_ref) is unique across the
# whole database: the guard that stops one certificate being claimed twice. So every
# organisation after the first answered 500, and kept half a seed: its activities, its
# reporting periods and a first-pass run, without the hourly day, the Scope 3 screen or
# the scoped run the reports read. Clicking again added another first-pass run each time.

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path

from app.services import demo_seed

ROOT = Path(__file__).resolve().parents[1]
_SEEDED = ("activities", "calculation_runs", "reporting_periods", "hourly_loads",
           "granular_certificates", "scope3_category_declarations", "mapping_audit_events")


@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    """A database built the way the container builds one: scripts.init_db (the migration
    chain, then the demo factor catalogue) against a SQLite FILE."""
    path = tmp_path_factory.mktemp("demo_seed") / "template.db"
    run = subprocess.run([sys.executable, "-m", "scripts.init_db"], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": f"sqlite:///{path}"},
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return path


@contextmanager
def _api_over(path):
    """The API over the SQLite file at `path`, behind the engine the app builds
    (database._make_engine, the sqlite branch's arguments) and SessionLocal's settings."""
    from app.database import _make_engine
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    saved = main_mod.app.dependency_overrides.get(main_mod.get_db)
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        # A 500 is the ANSWER under test here, so it is returned rather than re-raised.
        yield TestClient(main_mod.app, raise_server_exceptions=False)
    finally:
        if saved is None:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        else:
            main_mod.app.dependency_overrides[main_mod.get_db] = saved
        engine.dispose()


@pytest.fixture
def shared(migrated_db, tmp_path):
    path = tmp_path / "shared.db"
    shutil.copy(migrated_db, path)
    with _api_over(path) as client:
        yield client, path


def _org(client, name):
    made = client.post("/organisations", params={"name": name})
    assert made.status_code == 200, made.text
    return made.json()["id"], {"X-API-Key": made.json()["api_key"]}


def _sql(path, query, *args):
    with closing(sqlite3.connect(path)) as c:
        return c.execute(query, args).fetchall()


def _rows_of(path, org_id):
    out = {t: _sql(path, f'SELECT COUNT(*) FROM "{t}" WHERE organisation_id = ?',
                   org_id)[0][0] for t in _SEEDED}
    out["emission_line_items"] = _sql(
        path, "SELECT COUNT(*) FROM emission_line_items WHERE run_id IN "
              "(SELECT id FROM calculation_runs WHERE organisation_id = ?)", org_id)[0][0]
    return out


def _everything(path):
    """Every row of every table: 'nothing was written' measured, not assumed."""
    tables = [t for (t,) in _sql(path, "SELECT name FROM sqlite_master WHERE type = 'table' "
                                       "ORDER BY name")]
    return {t: _sql(path, f'SELECT * FROM "{t}" ORDER BY rowid') for t in tables}


_CLOCK = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+\+00:00")


def _anon(value, name):
    """`value` with ONE organisation's identity taken out (the ids the database chose,
    a run's number quoted in text, its name, its certificate references, the clock), so
    two organisations compare."""
    if isinstance(value, dict):
        return {k: ("<id>" if (k == "id" or k.endswith("_id")) and isinstance(v, int)
                    else "<at>" if k.endswith("_at") and isinstance(v, str)
                    else _anon(v, name)) for k, v in value.items()}
    if isinstance(value, list):
        return [_anon(v, name) for v in value]
    if isinstance(value, str):
        value = re.sub(r"DEMO-ORG\d+-", "DEMO-ORG<n>-", value.replace(name, "<org>"))
        return _CLOCK.sub("<now>", re.sub(r"\brun #\d+", "run #<id>", value))
    return value


def _state(client, path, org_id, name, hdr, answer):
    """Everything the seed promises one organisation: its answer, its runs, the
    reports it says now have data, and the rows behind them."""
    body = answer.json()
    fy = body["also_seeded"]["reporting_period"]["id"]
    runs = client.get("/runs", headers=hdr).json()["runs"]
    got = {
        "answer": body,
        "runs": [dict(r, scoped_to_the_seeded_year=r["reporting_period_id"] == fy)
                 for r in runs],
        "summary": client.get("/results/summary", headers=hdr,
                              params={"run_id": body["run_id"]}).json(),
        "hourly": client.get("/reports/hourly_scope2", headers=hdr,
                             params={"reporting_period_id": fy}).json(),
        "secr": client.get("/reports/secr", headers=hdr).json(),
        "scope3": client.get("/reports/scope3_inventory", headers=hdr).json(),
        "rows": _rows_of(path, org_id),
    }
    return _anon(got, name)


def test_every_organisation_in_one_database_gets_the_whole_sample(shared):
    client, path = shared
    orgs = [(name, *_org(client, name)) for name in ("Alpha", "Bravo", "Charlie")]
    answers = [client.post("/demo/seed", headers=hdr) for _n, _i, hdr in orgs]
    assert [a.status_code for a in answers] == [200, 200, 200], [a.text[:300] for a in answers]

    states = [_state(client, path, org_id, name, hdr, a)
              for (name, org_id, hdr), a in zip(orgs, answers)]
    first = states[0]
    # The first is the promised sample, not merely the same as the others.
    assert {k: v for k, v in first["rows"].items() if k != "emission_line_items"} == {
        "activities": len(main_mod._DEMO_ACTIVITIES), "calculation_runs": 2,
        "reporting_periods": 2, "hourly_loads": 24, "granular_certificates": 11,
        "scope3_category_declarations": 15,
        "mapping_audit_events": len(main_mod._DEMO_ACTIVITIES)}
    assert first["rows"]["emission_line_items"] > 0
    assert first["answer"]["also_seeded"]["hourly_scope2"] == {
        "seeded": True, "hours": 24, "certificate_kwh": 624.0, "load_kwh": 1614.0}
    assert [r["scoped_to_the_seeded_year"] for r in first["runs"]] == [True, False]
    assert first["hourly"]["available"] is True
    assert (first["hourly"]["cfe"]["total_load_kwh"],
            first["hourly"]["cfe"]["matched_kwh"]) == (1614.0, 612.0)
    assert first["summary"]["total_co2e"] == first["answer"]["total_co2e_kg"] > 0
    for later in states[1:]:
        assert later == first

    # Each organisation holds its own certificates: none is shared, none is missing.
    held = {org_id: sorted(ref for (ref,) in _sql(
        path, "SELECT certificate_ref FROM granular_certificates WHERE organisation_id = ?",
        org_id)) for _n, org_id, _h in orgs}
    assert all(len(refs) == 11 for refs in held.values())
    assert len(set().union(*held.values())) == 33


def test_a_second_click_for_the_same_organisation_doubles_nothing(shared):
    client, path = shared
    assert client.post("/demo/seed", headers=_org(client, "Alpha")[1]).status_code == 200
    org_id, hdr = _org(client, "Bravo")
    assert client.post("/demo/seed", headers=hdr).status_code == 200
    again = client.post("/demo/seed", headers=hdr)
    assert again.status_code == 200, again.text
    assert (again.json()["seeded_activities"], again.json()["already_had_activities"]) \
        == (0, True)
    rows = _rows_of(path, org_id)
    # Two more runs (the first pass and the scoped run), as the contract has always said;
    # every other seeded row exactly once.
    assert {k: v for k, v in rows.items() if k != "emission_line_items"} == {
        "activities": len(main_mod._DEMO_ACTIVITIES), "calculation_runs": 4,
        "reporting_periods": 2, "hourly_loads": 24, "granular_certificates": 11,
        "scope3_category_declarations": 15,
        "mapping_audit_events": len(main_mod._DEMO_ACTIVITIES)}


def test_loading_the_sample_again_after_deleting_its_load_restores_it_once(shared):
    """seed_hourly read 'no load' as 'nothing hourly seeded', so after the sample's meter
    was deleted it wrote the same certificates again: under the old fixed references the
    database refused them (500), and under any reference not seen before the organisation
    would hold the day's certificates twice."""
    client, path = shared
    org_id, hdr = _org(client, "Alpha")
    first = client.post("/demo/seed", headers=hdr)
    assert first.status_code == 200, first.text
    fy = first.json()["also_seeded"]["reporting_period"]["id"]
    hourly = client.get("/reports/hourly_scope2", headers=hdr,
                        params={"reporting_period_id": fy}).json()
    gone = client.delete("/hourly/loads", headers=hdr, params={"metering_point": "HQ"})
    assert gone.status_code == 200, gone.text
    assert _rows_of(path, org_id)["hourly_loads"] == 0

    again = client.post("/demo/seed", headers=hdr)
    assert again.status_code == 200, again.text
    rows = _rows_of(path, org_id)
    assert (rows["hourly_loads"], rows["granular_certificates"]) == (24, 11)
    assert client.get("/reports/hourly_scope2", headers=hdr,
                      params={"reporting_period_id": fy}).json() == hourly


def _fail_after(real, call):
    """`real`, except that its `call`-th invocation does its work and THEN raises: the
    step has written what it writes before it fails."""
    calls = []

    def wrapper(*a, **kw):
        calls.append(None)
        out = real(*a, **kw)
        if len(calls) == call:
            raise RuntimeError("forced failure for the test")
        return out
    return wrapper


@pytest.mark.parametrize("module, attr, call, step", [
    ("app.services.resolver", "auto_map_activity", 1, "mapping the sample activities"),
    ("app.services.screening", "screen", 1, "screening the sample activities"),
    ("app.services.calc", "compute_co2e", 1, "the first-pass calculation"),
    ("app.services.demo_seed", "ensure_prior_period", 1, "the reporting periods"),
    ("app.services.demo_seed", "seed_hourly", 1, "the hourly Scope 2 day"),
    ("app.services.demo_seed", "seed_series_keys", 1, "the series screening keys"),
    ("app.services.demo_seed", "seed_scope3_declarations", 1, "the Scope 3 screen"),
    ("app.services.calc", "compute_co2e", 2, "the final calculation"),
])
def test_a_seed_that_fails_at_any_step_leaves_nothing_and_says_where(
        shared, monkeypatch, module, attr, call, step):
    client, path = shared
    assert client.post("/demo/seed", headers=_org(client, "Alpha")[1]).status_code == 200
    org_id, hdr = _org(client, "Bravo")
    before = _everything(path)
    import importlib
    target = importlib.import_module(module)
    monkeypatch.setattr(target, attr, _fail_after(getattr(target, attr), call))

    r = client.post("/demo/seed", headers=hdr)
    # Nothing the seed wrote survives, in any table: no run, no activity, no period, no
    # hourly row, no certificate, no screen, no audit event; Alpha is untouched.
    assert _everything(path) == before
    assert client.get("/runs", headers=hdr).json()["runs"] == []
    # And the answer says what failed, as the API's error body, not a bare 500.
    assert r.status_code == 500
    assert r.headers["content-type"].startswith("application/json"), r.text[:200]
    assert step in r.json()["detail"] and "nothing" in r.json()["detail"], r.json()
    assert r.json()["error"]["context"]["failed_step"] == step

    # The control: the same organisation, the cause removed, gets the whole sample.
    monkeypatch.undo()
    assert client.post("/demo/seed", headers=hdr).status_code == 200
    assert _rows_of(path, org_id)["calculation_runs"] == 2


def test_the_sample_is_screened_before_its_runs_are_computed(shared):
    """Both runs the seed computes froze a statement warning that no screening pass was
    recorded, so the demo showed its own screening register as never used. The sample is
    screened as a preparer would screen it, once, before the first run: each run's
    statement names that pass and says its data is the data screened."""
    client, path = shared
    org_id, hdr = _org(client, "Screened")
    assert client.post("/demo/seed", headers=hdr).status_code == 200
    passes = _sql(path, "SELECT id, activities_screened FROM screening_passes "
                        "WHERE organisation_id = ?", org_id)
    assert [n for _, n in passes] == [len(main_mod._DEMO_ACTIVITIES)]
    runs = client.get("/runs", headers=hdr).json()["runs"]
    assert len(runs) == 2
    for r in runs:
        st = client.get("/reports/screening", headers=hdr, params={"run_id": r["id"]}).json()
        assert st["statement"]["screening_pass_id"] == passes[0][0]
        assert st["statement"]["screened_against_run_data"] is True, st
        assert not any("no screening pass" in w for w in st["warnings"]), st["warnings"]


@pytest.mark.parametrize("holder", ["another organisation", "this organisation"])
def test_a_certificate_reference_already_taken_refuses_the_whole_seed(
        shared, tmp_path, holder):
    """Any tenant can register a certificate under any reference. One holding a reference
    the seed would give this organisation is refused BY NAME, and nothing is loaded: the
    guard against a certificate claimed twice is kept, never worked around. So is this
    organisation's own certificate under such a reference when it is not the sample's:
    taken for the sample's, it left the day without the sample's 104 kWh at noon while
    the answer still reported all 624."""
    client, path = shared
    _bravo_id, bravo = _org(client, "Bravo")
    org_id, hdr = _org(client, "Alpha")
    # Which references the seed gives Alpha, MEASURED: seed Alpha in a scratch copy of
    # this database, where it has the same id, and read what it was given.
    scratch = tmp_path / "scratch.db"
    shutil.copy(path, scratch)
    with _api_over(scratch) as dry:
        assert dry.post("/demo/seed", headers=hdr).status_code == 200
    refs = [r for (r,) in _sql(scratch, "SELECT issuer || '/' || certificate_ref FROM "
                                        "granular_certificates WHERE organisation_id = ? "
                                        "ORDER BY production_start", org_id)]
    assert len(refs) == 11
    issuer, ref = refs[5].split("/", 1)
    taken = client.post("/hourly/certificates", params={
        "issuer": issuer, "certificate_ref": ref,
        "production_start": "2025-06-15T12:00:00", "production_end": "2025-06-15T13:00:00",
        "kwh": 1.0, "grid_region": "GB"},
        headers=bravo if holder == "another organisation" else hdr)
    assert taken.status_code == 200, taken.text
    before = _everything(path)

    r = client.post("/demo/seed", headers=hdr)
    assert _everything(path) == before
    assert r.status_code == 409, r.text
    assert f"{issuer}/{ref}" in r.json()["detail"] and "nothing" in r.json()["detail"], \
        r.json()
    assert r.json()["error"]["context"]["certificates"] == [f"{issuer}/{ref}"]


def test_a_grid_hour_another_seed_wrote_meanwhile_is_not_an_error(shared, monkeypatch):
    """hourly_grid_intensities is reference data every organisation shares, unique per
    (region, hour, source, version). The seed writes the demo day's hours only where none
    is stored, but two organisations seeding a fresh database at once both read 'none' on
    Postgres (READ COMMITTED), and the second's insert collides. Forced here: Bravo's read
    is answered as though Alpha had not yet committed."""
    client, path = shared
    assert client.post("/demo/seed", headers=_org(client, "Alpha")[1]).status_code == 200
    org_id, hdr = _org(client, "Bravo")
    stale = []

    def missing_as_first_read(db, hours):
        stale.append(None)
        return list(hours) if len(stale) == 1 else real(db, hours)
    real = getattr(demo_seed, "_grid_hours_missing", None)
    # raising=False: the unfixed module has no such seam (its read was inline).
    monkeypatch.setattr(demo_seed, "_grid_hours_missing", missing_as_first_read,
                        raising=False)
    r = client.post("/demo/seed", headers=hdr)
    assert r.status_code == 200, r.text
    assert _rows_of(path, org_id)["hourly_loads"] == 24
    assert _sql(path, "SELECT COUNT(*) FROM hourly_grid_intensities")[0][0] == 24

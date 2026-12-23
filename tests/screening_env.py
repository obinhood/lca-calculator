"""The real app over the real migration, for the screening-register tests.

One SQLite file per test module, built by `alembic upgrade head` exactly as
scripts/init_db.py builds a database, with two factors carrying round values so every
expected figure in the tests is arithmetic written beside it. Each test works in its own
organisation through POST /organisations, and drives the product only through its HTTP
routes: upload, screen, dispose, calculate, report.
"""
import os
import pathlib
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.models import ActivityRecord, EmissionFactor

ELEC = 0.2    # kgCO2e per kWh of GB electricity: a round test value, not a published one
GAS = 0.18    # kgCO2e per kWh of GB gas: likewise

HEAD = "date,category,subcategory,description,quantity,unit,geo,coverage_start,coverage_end\n"
NOTE = {"note": "Investigated against the supplier statement and concluded as recorded."}


def alembic(path: pathlib.Path, *args: str) -> None:
    environ = {**os.environ, "DATABASE_URL": f"sqlite:///{path}",
               "PYTHONPATH": str(pathlib.Path.cwd())}
    done = subprocess.run([sys.executable, "-m", "alembic", *args], env=environ,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    path = tmp_path_factory.mktemp("screening") / "app.db"
    alembic(path, "upgrade", "head")
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=engine)
    s = Session()
    for category, value in (("electricity", ELEC), ("gas", GAS)):
        s.add(EmissionFactor(source="TEST", version="1", geography="GB", year=2024,
                             category=category, subcategory="", unit="kWh",
                             gwp_set="AR6", value=value, method_type="average_data"))
    s.commit()
    s.close()
    yield Session
    engine.dispose()


@pytest.fixture
def client(migrated):
    def override():
        s = migrated()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield TestClient(main_mod.app)
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)


def org(c, name):
    r = c.post("/organisations", params={"name": name})
    assert r.status_code == 200, r.text
    return {"X-API-Key": r.json()["api_key"]}, r.json()["id"]


def upload(c, hdr, rows, fname="acts.csv"):
    """`rows` are (date, category, description, quantity) or with a (start, end) window."""
    lines = []
    for row in rows:
        date, category, description, quantity = row[:4]
        start, end = row[4] if len(row) > 4 else ("", "")
        lines.append(f"{date},{category},,{description},{quantity},kWh,GB,{start},{end}\n")
    r = c.post("/activities/upload_csv", headers=hdr,
               files={"file": (fname, (HEAD + "".join(lines)).encode(), "text/csv")})
    assert r.status_code == 200, r.text
    assert r.json()["mapping"]["unmapped"] == 0, r.json()
    return r.json()


def org_factor(Session, org_id, value):
    """A GB electricity factor of `value` kg/kWh that only `org_id` can see, so binding a row
    to it by hand (POST /mappings/{id}/override) leaves every other test's mapping alone."""
    s = Session()
    try:
        f = EmissionFactor(organisation_id=org_id, source="TEST", version=f"own {value}",
                           geography="GB", year=2025, category="electricity",
                           subcategory="", unit="kWh", gwp_set="AR6", value=value,
                           method_type="average_data")
        s.add(f)
        s.commit()
        return f.id
    finally:
        s.close()


def rebind(c, hdr, activity_id, factor_id):
    r = c.post(f"/mappings/{activity_id}/override", headers=hdr,
               params={"factor_id": factor_id})
    assert r.status_code == 200, r.text


def activity_ids(Session, org_id):
    s = Session()
    try:
        return [a.id for a in s.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == org_id).order_by(ActivityRecord.id)]
    finally:
        s.close()


def screen(c, hdr, **params):
    r = c.post("/activities/screen", headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def findings(c, hdr, check_code=None, live_only=True):
    params = {"check_code": check_code} if check_code else {}
    body = c.get("/activities/findings", headers=hdr, params=params).json()
    rows = [f for f in body["findings"] if not live_only or f["status"] != "superseded"]
    return body["summary"], rows


def dispose(c, hdr, finding_id, status, reason_code):
    r = c.post(f"/activities/findings/{finding_id}/dispose", headers=hdr,
               params={"status": status, "reason_code": reason_code}, json=NOTE)
    assert r.status_code == 200, r.text
    return r.json()


def run(c, hdr, **params):
    r = c.post("/calculate/run", headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def statement(c, hdr, run_id):
    r = c.get("/reports/screening", headers=hdr, params={"run_id": run_id})
    assert r.status_code == 200, r.text
    return r.json()

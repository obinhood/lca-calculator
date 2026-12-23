"""The API over a database built as the container builds one, for the tests of the credits
register and the removals ledger (tests/test_credits_held_once.py, test_register_void.py,
test_register_numbers.py).

`scripts.init_db` runs the migration chain and seeds the demo factor catalogue into a
SQLite FILE once per module; each test gets a copy, served through the engine the app
builds (database._make_engine) with SessionLocal's settings. So every write goes through
the real route, the real engine and the schema the migrations made, and a 500 comes back
as the answer rather than as a raise.

The figures: the catalogue prices natural gas in GB at 0.18316 kgCO2e/kWh (DEFRA_DEMO
2024.1, app/ef_catalog/defra_2024_demo.csv, read from that file so the figure cannot go
stale), so 10,000 kWh is 1,831.6 kg = 1.8316 tCO2e and 5,000 kWh is 915.8 kg.
"""
import io
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from tests.claims_util import _demo_factor

ROOT = Path(__file__).resolve().parents[1]
GAS_KG_PER_KWH = _demo_factor("GB", "gas", "", "kWh")     # DEFRA_DEMO 2024.1, AR6


@pytest.fixture(scope="module")
def register_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("credit_register") / "template.db"
    run = subprocess.run([sys.executable, "-m", "scripts.init_db"], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": f"sqlite:///{path}"},
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return path


@pytest.fixture
def api(register_template, tmp_path):
    path = tmp_path / "api.db"
    shutil.copy(register_template, path)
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
        yield SimpleNamespace(c=TestClient(main_mod.app, raise_server_exceptions=False),
                              path=path, Session=Session)
    finally:
        if saved is None:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        else:
            main_mod.app.dependency_overrides[main_mod.get_db] = saved
        engine.dispose()


def sql(api, statement, params=()):
    """Read (or write) the database file directly, as an operator would."""
    with closing(sqlite3.connect(api.path)) as c:
        rows = c.execute(statement, params).fetchall()
        c.commit()
    return rows


def org(api, name):
    r = api.c.post("/organisations", params={"name": name})
    assert r.status_code == 200, r.text
    return {"X-API-Key": r.json()["api_key"]}


def inventory(api, hdr, kwh=10000, start="2025-01-01", end="2025-12-31",
              day="2025-06-01"):
    """One gas activity of `kwh` on `day`, and a period over it: the period id."""
    csv = ("date,category,subcategory,description,quantity,unit,geo\n"
           f"{day},gas,,boiler,{kwh},kWh,GB\n")
    r = api.c.post("/activities/upload_csv", headers=hdr,
                   files={"file": ("a.csv", io.BytesIO(csv.encode()), "text/csv")})
    assert r.status_code == 200, r.text
    r = api.c.post("/reporting_periods", headers=hdr,
                   params={"label": "FY", "start_date": start, "end_date": end})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def run(api, hdr, period_id):
    r = api.c.post("/calculate/run", headers=hdr,
                   params={"reporting_period_id": period_id, "gwp_set": "AR6"})
    assert r.status_code == 200, r.text
    return r.json()["run"]["id"]


def credit(api, hdr, expect=200, **params):
    p = {"registry": "puro", "quantity_tco2e": 1.0, "credit_type": "removal",
         "vintage_year": 2025, "ccp_approved": True, **params}
    r = api.c.post("/credits", headers=hdr, params=p)
    assert r.status_code == expect, r.text
    return r.json()


def removal(api, hdr, expect=200, **params):
    p = {"removal_category": "technological", "method": "dac", "scope": "1",
         "quantity_tco2e": 5.0, "quantification_method": "metered",
         "monitoring_method": "continuous CO2 flow metering at the injection well",
         "expected_durability_years": 10000, "as_of_date": "2025-12-31", **params}
    r = api.c.post("/removals", headers=hdr, params=p)
    assert r.status_code == expect, r.text
    return r.json()


def retire(api, hdr, credit_id, run_id, expect=200):
    r = api.c.post(f"/credits/{credit_id}/retire", headers=hdr, params={"run_id": run_id})
    assert r.status_code == expect, r.text
    return r.json()


def report(api, hdr, key, **params):
    r = api.c.get(f"/reports/{key}", headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def message(response) -> str:
    """The refusal's sentence, from the error body every HTTPException is answered with."""
    body = response.json()
    err = body.get("error") if isinstance(body, dict) else None
    return (err or {}).get("message", "") if isinstance(err, dict) else str(body)

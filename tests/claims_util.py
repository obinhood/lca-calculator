"""The real stack for the claims tests: the database the container builds, the engine the
app builds, and the app itself over HTTP.

`scripts.init_db` runs the migration chain and seeds the DEFRA demo catalogue into a
SQLite FILE once per session; every test then works on its own copy of that file, behind
`database._make_engine` and the real FastAPI app with only `get_db` overridden. Nothing is
built with `create_all` and no figure is written into the database by hand: every run in
these tests is computed by POST /calculate/run from uploaded activities.

The catalogue values the hand-derived expectations rest on are read from the file the
database is seeded from (app/ef_catalog/defra_2024_demo.csv, 2024, AR6): GB gas and
electricity per kWh, GB waste landfill_msw per kg, a GB average car per km, and Global
short-haul economy flights per pkm. So each expectation moves with the factor it rests
on; the figures the tests' comments quote are at the catalogue's values today (gas
0.18316 and electricity 0.169972 kgCO2e/kWh, waste 0.480 kgCO2e/kg, car 0.170972
kgCO2e/km, flights 0.1449972 kgCO2e/pkm).
"""
import csv
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod

ROOT = Path(__file__).resolve().parents[1]
# A local test value for the reference-data endpoints; it exists only in this process.
ADMIN = "claims-test-admin"


def _demo_factor(geography, category, subcategory, unit):
    """The seeded catalogue's 2024 value for one row: kg CO2e per unit."""
    with (ROOT / "app" / "ef_catalog" / "defra_2024_demo.csv").open(newline="") as f:
        rows = [r for r in csv.DictReader(f) if (
            r["geography"], r["year"], r["category"], r["subcategory"], r["unit"]) == (
                geography, "2024", category, subcategory, unit)]
    assert len(rows) == 1, rows
    return float(rows[0]["value"])


GAS_KG_PER_KWH = _demo_factor("GB", "gas", "", "kWh")
ELEC_KG_PER_KWH = _demo_factor("GB", "electricity", "", "kWh")
WASTE_KG_PER_KG = _demo_factor("GB", "waste", "landfill_msw", "kg")
CAR_KG_PER_KM = _demo_factor("GB", "car", "average", "km")
FLIGHT_KG_PER_PKM = _demo_factor("Global", "flight", "short_haul_economy", "pkm")


@pytest.fixture(scope="session")
def claims_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("claims") / "template.db"
    run = subprocess.run([sys.executable, "-m", "scripts.init_db"], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": f"sqlite:///{path}"},
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return path


class Api:
    def __init__(self, client, session_factory):
        self.c = client
        self.Session = session_factory

    def org(self, name):
        r = self.c.post("/organisations", params={"name": name})
        assert r.status_code == 200, r.text
        return Org(self.c, r.json()["api_key"])

    def admin_post(self, path, **params):
        r = self.c.post(path, params=params, headers={"X-Admin-Key": ADMIN})
        assert r.status_code == 200, r.text
        return r.json()

    def residual_mix(self, market, year, rate):
        return self.admin_post("/reference/residual_mix_rates", market=market, year=year,
                               kg_co2e_per_kwh=rate, publisher="AIB", gwp_set="AR6",
                               publication="European Residual Mixes")


class Org:
    def __init__(self, client, key):
        self.c = client
        self.h = {"X-API-Key": key}

    def get(self, path, **params):
        r = self.c.get(path, params=params, headers=self.h)
        assert r.status_code == 200, (path, r.status_code, r.text[:2000])
        return r.json()

    def post(self, path, json_body=None, **params):
        r = self.c.post(path, params=params, headers=self.h, json=json_body)
        assert r.status_code == 200, (path, r.status_code, r.text[:2000])
        return r.json()

    def upload(self, rows, filename="acts.csv"):
        """rows: (date, category, subcategory, quantity, unit, geo)."""
        buf = io.StringIO()
        buf.write("date,category,subcategory,description,quantity,unit,geo\n")
        for d, cat, sub, qty, unit, geo in rows:
            buf.write(f"{d},{cat},{sub},row,{qty},{unit},{geo}\n")
        r = self.c.post("/activities/upload_csv", headers=self.h,
                        files={"file": (filename, buf.getvalue().encode(), "text/csv")})
        assert r.status_code == 200, r.text
        return r.json()

    def period(self, label, start, end):
        return self.post("/reporting_periods", label=label, start_date=start,
                         end_date=end)["id"]

    def run(self, period_id=None):
        params = {"gwp_set": "AR6"}
        if period_id is not None:
            params["reporting_period_id"] = period_id
        return self.post("/calculate/run", **params)["run"]["id"]

    def target(self, base_run, base_year, coverage="1+2"):
        return self.post("/targets", name="Near-term 1.5C", target_type="near_term",
                         base_run_id=base_run, base_year=base_year, target_year=2030,
                         target_reduction_pct=0.42, scope_coverage=coverage,
                         ambition="1.5C")["id"]

    def retire_credit(self, run, qty, *, vintage=2025, ctype="removal", ccp=True,
                      serial=None):
        params = dict(registry="puro", quantity_tco2e=qty, credit_type=ctype,
                      ccp_approved=ccp, serial_number=serial)
        if vintage is not None:             # absent, not the string "None"
            params["vintage_year"] = vintage
        cid = self.post("/credits", **params)["id"]
        self.post(f"/credits/{cid}/retire", run_id=run)
        return cid

    def ghgp(self, category, ghgp_category):
        return self.post("/activities/ghgp-categories", category=category,
                         ghgp_category=ghgp_category)

    def consolidation(self, approach="operational_control"):
        return self.post("/organisations/consolidation", json_body={"reason": _REASON},
                         approach=approach)

    def screen(self, period_id, included=(), not_material=(3,)):
        """Declare all fifteen Scope 3 categories for a period: `included` as included,
        `not_material` screened out on all seven criteria, the rest not applicable."""
        from app.services.ghgp import SEVEN_CRITERIA
        crit = json.dumps({k: {"met": False, "note": "screened immaterial"}
                           for k in SEVEN_CRITERIA})
        for cat in range(1, 16):
            if cat in included:
                self.post("/scope3/declarations", json_body={"method_description": _METHOD},
                          reporting_period_id=period_id, category=cat, status="included")
            elif cat in not_material:
                self.post("/scope3/declarations", json_body={"justification": _IMMATERIAL},
                          reporting_period_id=period_id, category=cat,
                          status="not_material", screening_estimate_tco2e=0.001,
                          materiality_threshold_pct=5.0, criteria_json=crit)
            else:
                self.post("/scope3/declarations", json_body={"justification": _ABSENT},
                          reporting_period_id=period_id, category=cat,
                          status="not_applicable")


_REASON = ("Operational control: the organisation operates every site it reports and "
           "holds full authority over its operating policies.")
_METHOD = ("Activity data multiplied by the published emission factor for the period, "
           "average-data and spend-based methods per the Scope 3 Standard.")
_IMMATERIAL = ("Upstream fuel and grid T&D losses screened at under one percent of gross "
               "emissions across all seven relevance criteria.")
_ABSENT = ("This value-chain activity does not occur anywhere in the reporting entity's "
           "operations during the period, confirmed by the procurement ledger review.")


@pytest.fixture
def api(claims_template, tmp_path, monkeypatch):
    path = tmp_path / "claims.db"
    shutil.copy(claims_template, path)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN)
    monkeypatch.delenv("REGISTRATION_TOKEN", raising=False)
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
        yield Api(TestClient(main_mod.app, raise_server_exceptions=False), Session)
    finally:
        if saved is None:
            main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        else:
            main_mod.app.dependency_overrides[main_mod.get_db] = saved
        engine.dispose()

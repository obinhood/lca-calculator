"""The real app on the database `scripts/init_db.py` builds, driven over HTTP.

`init_db.py` is what an operator runs: `alembic upgrade head`, then the demo factor,
FX/CPI and CBAM seed. It runs ONCE per test module into a file; each test works on a copy
behind an engine built by the app's own factory, and talks to the app only through its
routes, so a report is rendered exactly as a caller sees it.

The expected figures are derived from the seeded DEFRA demo factors, read below from the
catalogue itself (app/ef_catalog/defra_2024_demo.csv) so that a correction to a row moves
the expectation with it: electricity 0.169972 kg/kWh, gas 0.18316 kg/kWh, diesel 2.67572
kg/L, flight long-haul economy 0.1099972 kg/pkm, waste landfill_msw 0.480 kg/kg. SECR and
ESOS convert diesel to energy at the DEMO constant 10 kWh/L.
"""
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
from app.database import SessionLocal, _make_engine
from tests.claims_util import _demo_factor

ELEC_KG_PER_KWH = _demo_factor("GB", "electricity", "", "kWh")
GAS_KG_PER_KWH = _demo_factor("GB", "gas", "", "kWh")
DIESEL_KG_PER_L = _demo_factor("GB", "diesel", "", "L")
FLIGHT_LONG_KG_PER_PKM = _demo_factor("Global", "flight", "long_haul_economy", "pkm")

ROOT = Path(__file__).resolve().parents[1]
ADMIN = "report-gates-admin-key"
HEADER = "date,category,subcategory,description,quantity,unit,geo\n"

OPERATIONAL = ("Operational control: the organisation operates every site it reports "
               "and holds full authority to introduce operating policies at each.")
EQUITY = ("Equity share reflects the economic interest the group holds in each "
          "operation, consistent with the consolidated financial statements.")
JUSTIFY = ("This value-chain activity does not occur anywhere in the reporting entity's "
           "operations during the period, confirmed by the procurement ledger review.")
METHOD = ("Activity data multiplied by the published emission factor for the period, "
          "average-data and spend-based methods per the Scope 3 Standard.")
IMMATERIAL = ("Upstream fuel and grid T&D losses screened at under one percent of gross "
              "emissions across all seven relevance criteria.")


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """The database `scripts/init_db.py` builds, once per module."""
    path = tmp_path_factory.mktemp("report_gates") / "seeded.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "scripts/init_db.py"], env=env, cwd=ROOT,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


class Org:
    """One organisation, spoken to with its own API key."""

    def __init__(self, c, name):
        self.c = c
        r = c.post("/organisations", params={"name": name})
        assert r.status_code == 200, r.text
        self.id, self.h = r.json()["id"], {"X-API-Key": r.json()["api_key"]}

    def get(self, path, **params):
        return self.c.get(path, params=params, headers=self.h)

    def post(self, path, json_body=None, **params):
        return self.c.post(path, params=params, headers=self.h, json=json_body)

    @staticmethod
    def ok(r):
        assert r.status_code == 200, (r.status_code, r.text[:2000])
        return r.json()

    def consolidate(self, approach="operational_control", reason=OPERATIONAL):
        return self.ok(self.post("/organisations/consolidation", {"reason": reason},
                                 approach=approach))

    def upload(self, rows, name="activities.csv"):
        body = HEADER + "".join(",".join(str(x) for x in row) + "\n" for row in rows)
        return self.ok(self.c.post("/activities/upload_csv", headers=self.h, files={
            "file": (name, io.BytesIO(body.encode()), "text/csv")}))

    def period(self, label="FY25", start="2025-01-01", end="2025-12-31"):
        return self.ok(self.post("/reporting_periods", label=label, start_date=start,
                                 end_date=end))["id"]

    def screen(self, period_id, included=(), not_material=(3,)):
        """Declare all fifteen Scope 3 categories for the period."""
        crit = json.dumps({k: {"met": False, "note": "screened immaterial"} for k in (
            "size", "influence", "risk", "stakeholders", "outsourcing", "sector_guidance",
            "other")})
        for c in range(1, 16):
            if c in included:
                r = self.post("/scope3/declarations", {"method_description": METHOD},
                              reporting_period_id=period_id, category=c, status="included")
            elif c in not_material:
                r = self.post("/scope3/declarations", {"justification": IMMATERIAL},
                              reporting_period_id=period_id, category=c,
                              status="not_material", screening_estimate_tco2e=0.001,
                              materiality_threshold_pct=5.0, criteria_json=crit)
            else:
                r = self.post("/scope3/declarations", {"justification": JUSTIFY},
                              reporting_period_id=period_id, category=c,
                              status="not_applicable")
            assert r.status_code == 200, (c, r.text)

    def run(self, period_id=None):
        params = {} if period_id is None else {"reporting_period_id": period_id}
        return self.ok(self.post("/calculate/run", **params))["run"]["id"]

    def report(self, key, **params):
        return self.ok(self.get(f"/reports/{key}", **params))


class Api:
    def __init__(self, c, Session):
        self.c, self.Session = c, Session

    def org(self, name):
        return Org(self.c, name)

    def load_factors(self, csv_text, version="2025.1"):
        """Factors through the loader `scripts/load_factors.py --source generic` runs: the
        operator's only route to a factor the demo seed does not hold."""
        from app.ef_catalog.loaders.base import load_factors
        from app.ef_catalog.loaders.generic import parse_generic_csv
        with self.Session() as db:
            out = load_factors(db, parse_generic_csv(csv_text.encode()), "TEST_LOADER",
                               version, supersede=False)
            db.commit()
        return out

    def residual_mix(self, year, market="GB", rate=0.30):
        """A published residual mix (admin reference data), so a market-based Scope 2
        figure has a methodology the residual-mix gate accepts."""
        r = self.c.post("/reference/residual_mix_rates", headers={"X-Admin-Key": ADMIN},
                        params=dict(market=market, year=year, kg_co2e_per_kwh=rate,
                                    publisher="AIB", gwp_set="AR6",
                                    publication="European Residual Mixes"))
        assert r.status_code == 200, r.text


@pytest.fixture
def api(tmp_path, seeded, monkeypatch):
    path = tmp_path / "app.db"
    shutil.copyfile(seeded, path)
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN)
    monkeypatch.delenv("REGISTRATION_TOKEN", raising=False)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield Api(TestClient(main_mod.app), Session)
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()

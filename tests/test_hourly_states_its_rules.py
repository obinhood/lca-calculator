"""The hourly report states every allocation rule that moves its figures, walks only the
hours inside the period, and never answers 500 on rows it has stored.

Reproduced on a0c23bb through GET /reports/hourly_scope2 (audit 4: H2, H3, H7, H8):
  H2  One annual certificate (876,000 kWh over 2027) against a day of 100 kWh an hour
      scored CFE 100% and 0 kg; the same day's 2,400 kWh as hourly certificates on the
      plant's profile scored 33.3333% and 480 kg. The only trace of the even-rate
      spreading was a bare count, certificates.excluded.apportioned_multi_hour, in a
      block defined as certificates never placed in the period.
  H3  Two organisations holding the same nuclear (0.012 kg/kWh) and wind certificates
      against the same load, registered in opposite orders, published different totals:
      the ledger was drawn in the order the rows came back from an unordered query.
  H7  A one-day report took 0.01 s, then 30 s once a 1,000-year certificate was stored:
      every hour of the window was listed and strptime()d before the overlap test.
  H8  Two certificates of 1e308 kWh, two meters' 1.5e308 kWh in one hour, or a rate of
      1e308 kg/kWh: every later report answered 500 (OverflowError in fsum, or an inf
      that JSON cannot carry).

Rows are planted through the ORM, as rows already stored: the writers bound windows and
magnitudes at registration (another stream's change), and what was stored before stays
stored. Everything else is the real app on the database `alembic upgrade head` builds.
Expected figures are worked by hand beside each test.
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import SessionLocal, _make_engine
from app.models import GranularCertificate, HourlyGridIntensity, HourlyLoad, ReportingPeriod

ROOT = Path(__file__).resolve().parents[1]
DAY = [f"2027-01-01T{h:02d}:00:00" for h in range(24)] + ["2027-01-02T00:00:00"]
ORDER = ["kg_co2e_per_kwh_highest_first", "hour_issued_before_apportioned",
         "certificate_id_lowest_first"]
NONE_NOT_FINITE = {"count": 0, "figures": [], "hour_rows": 0, "reason": None}


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    """The schema `alembic upgrade head` builds, once; each test runs on a copy."""
    path = tmp_path_factory.mktemp("hourly_rules") / "head.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env,
                          cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


@pytest.fixture
def api(tmp_path, migrated):
    """The real app over a copy of the migrated database, behind the engine the app
    builds. A 500 is an answer under test here, so it is returned, not re-raised."""
    path = tmp_path / "hourly.db"
    shutil.copyfile(migrated, path)
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield {"client": TestClient(main_mod.app, raise_server_exceptions=False),
               "Session": Session}
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


class Org:
    """One organisation of the API under test, and rows planted for it as stored."""

    def __init__(self, api, name):
        r = api["client"].post("/organisations", params={"name": name})
        assert r.status_code == 200, r.text
        self.api, self.id = api, r.json()["id"]
        self.hdr = {"X-API-Key": r.json()["api_key"]}

    def plant(self, *rows):
        with self.api["Session"]() as s:
            s.add_all(rows)
            s.commit()
            return [r.id for r in rows]

    def period(self, start="2027-01-01", end="2027-01-01"):
        return self.plant(ReportingPeriod(organisation_id=self.id, label="P",
                                          start_date=start, end_date=end))[0]

    def load(self, kwh, hours=DAY[:24], point="m1"):
        """`kwh` is one figure for every hour, or one per hour."""
        each = kwh if isinstance(kwh, list) else [kwh] * len(hours)
        self.plant(*[HourlyLoad(organisation_id=self.id, metering_point=point,
                                hour_start=h, kwh=k, grid_region="GB",
                                source_format="csv") for h, k in zip(hours, each)])

    def cert(self, ref, start, end, kwh, rate=0.0, technology="wind"):
        return self.plant(GranularCertificate(
            organisation_id=self.id, issuer="EnergyTagCo", certificate_ref=ref,
            production_start=start, production_end=end, kwh=kwh, grid_region="GB",
            technology=technology, kg_co2e_per_kwh=rate))[0]

    def report(self, period):
        return self.api["client"].get("/reports/hourly_scope2", headers=self.hdr, params={
            "reporting_period_id": period, "include_hours": "true"})


def _rates(api, residual=0.3, average=0.2, hours=DAY[:24]):
    """Grid intensity is reference data every tenant reads: one row per hour."""
    with api["Session"]() as s:
        s.add_all([HourlyGridIntensity(grid_region="GB", hour_start=h, source="TEST",
                                       kg_co2e_per_kwh_average=average,
                                       kg_co2e_per_kwh_residual=residual)
                   for h in hours])
        s.commit()


def _ok(response) -> dict:
    assert response.status_code == 200, response.text[:300]
    return response.json()


def _apportioned(body) -> dict:
    return body["certificates"].get("apportioned") or {}


def _headline(body) -> dict:
    return {"cfe_score_pct": body["cfe"]["cfe_score_pct"],
            "matched_kwh": body["cfe"]["matched_kwh"],
            "hourly_market_based_kg_co2e": body["emissions"]["hourly_market_based_kg_co2e"]}


# --- H3: within an hour and a region, a stated spending order ----------------------------

@pytest.mark.parametrize("order", [("nuclear", "wind"), ("wind", "nuclear")])
def test_registration_order_no_longer_moves_the_total(api, order):
    """The verifier's v03. Load 100 kWh in hour 00 and an explicit 0 kWh in every other
    hour, so the day is complete. 60 kWh nuclear at 0.012 kg/kWh and 60 kWh wind at 0 in
    hour 00. Highest intensity first: all 60 nuclear (60 x 0.012 = 0.72 kg), then 40 of
    the wind (0 kg); 20 wind is surplus. Nothing is unmatched, so the total is 0.72 kg
    in either order (a0c23bb: 0.72 nuclear-first, 0.48 wind-first)."""
    _rates(api, residual=0.3)
    org = Org(api, "-".join(order))
    p = org.period()
    org.load([100.0] + [0.0] * 23)
    for kind in order:
        org.cert(f"R-{kind}", DAY[0], DAY[1], 60.0, technology=kind,
                 rate=0.012 if kind == "nuclear" else 0.0)
    body = _ok(org.report(p))
    assert (body["emissions"]["hourly_market_based_kg_co2e"],
            body["emissions"]["hours_with_load_data"]["matched_kg_co2e"]) == (0.72, 0.72)
    assert (body["cfe"]["matched_kwh"],
            body["certificates"]["surplus_kwh_not_carried_forward"]) == (100.0, 20.0)
    allocation = body["cfe"]["allocation"]
    assert allocation.get("certificate_order") == ORDER
    assert "highest kg CO2e/kWh first" in allocation["note"]


def test_two_tenants_with_the_same_holdings_publish_the_same_total(api):
    """The auditor's p05: in every hour 100 kWh nuclear at 0.012 and 100 kWh wind at 0
    against 100 kWh of load. Nuclear is spent: 24 x 100 x 0.012 = 28.8 kg for both
    tenants, whichever kind each registered first (a0c23bb: 28.8 against 0.0)."""
    _rates(api, residual=0.3)
    totals = {}
    for name, kinds in (("NuclearFirst", ("nuc", "wind")), ("WindFirst", ("wind", "nuc"))):
        org = Org(api, name)
        p = org.period()
        org.load(100.0)
        for kind in kinds:
            for h in range(24):
                org.cert(f"{name}-{kind}-{h}", DAY[h], DAY[h + 1], 100.0,
                         rate=0.012 if kind == "nuc" else 0.0)
        totals[name] = _ok(org.report(p))["emissions"]["hourly_market_based_kg_co2e"]
    assert totals == {"NuclearFirst": 28.8, "WindFirst": 28.8}

"""The hourly report states every allocation rule that moves its figures, walks only the
hours inside the period, and never answers 500 on rows it has stored.

Reproduced on a0c23bb through GET /reports/hourly_scope2 (audit 4: H2, H3, H7, H8):
  H2  One annual certificate (876,000 kWh over 2027) against a day of 100 kWh an hour
      scored CFE 100% and 0 kg; the same day's 2,400 kWh issued hourly on the plant's
      profile scored 33.3333% and 480 kg. The spreading's only trace was a count,
      certificates.excluded.apportioned_multi_hour, among certificates never placed.
  H3  Two tenants with the same nuclear (0.012 kg/kWh) and wind certificates and load,
      registered in opposite orders, published different totals (an unordered query).
  H7  A one-day report took 0.01 s, then 30 s once a 1,000-year certificate was stored.
  H8  Two certificates of 1e308 kWh, two meters' 1.5e308 kWh in one hour, or a rate of
      1e308 kg/kWh: every later report answered 500 (fsum's OverflowError, or an inf).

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
NONE_NOT_FINITE = {"count": 0, "figures": [], "hour_rows": 0, "hours": [],
                   "reason": None}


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


# --- H2: even apportionment stays, and says what it buys ---------------------------------

def test_an_annual_certificate_is_spread_evenly_and_the_report_says_what_that_buys(api):
    """p18 (A). 876,000 kWh over the 8,760 hours of 2027 is 100 kWh an hour at an even
    rate, so the day's 24 hours hold 2,400 kWh of it, which matches the day's 100 kWh an
    hour: CFE 100%, and 0 kg because the certificate's rate is 0. Without it nothing is
    matched: CFE 0%, and 2,400 kWh at the 0.3 residual is 720 kg. The other 873,600 kWh
    is produced outside the day."""
    _rates(api, residual=0.3)
    org = Org(api, "Annual")
    p = org.period()
    org.load(100.0)
    org.cert("ANNUAL", "2027-01-01T00:00:00", "2028-01-01T00:00:00", 876000.0)
    body = _ok(org.report(p))
    c = body["certificates"]
    # Never placed in the period: retired elsewhere, unreadable, outside. This one is in it.
    assert c["excluded"] == {"retired_for_another_period": 0, "unparseable_window": 0,
                             "outside_period": 0}
    a = _apportioned(body)
    assert {k: a.get(k) for k in ("rule", "certificates", "kwh_in_period",
                                  "matched_kwh")} == {
        "rule": "even_rate_over_the_production_window", "certificates": 1,
        "kwh_in_period": 2400.0, "matched_kwh": 2400.0}
    # Even apportionment stays the headline; the block shows the same period without it.
    assert _headline(body) == {"cfe_score_pct": 100.0, "matched_kwh": 2400.0,
                               "hourly_market_based_kg_co2e": 0.0}
    assert a["with_apportioned_matching"] == _headline(body)
    assert a["without_apportioned_matching"] == {
        "cfe_score_pct": 0.0, "matched_kwh": 0.0, "hourly_market_based_kg_co2e": 720.0,
        "withheld_reason": None}
    assert a["listed"] == [{
        "certificate": "EnergyTagCo/ANNUAL", "production_start": "2027-01-01T00:00:00",
        "production_end": "2028-01-01T00:00:00", "hours_spread_over": 8760,
        "kwh_in_period": 2400.0, "matched_kwh": 2400.0}]
    # Every hour's match rests on the spreading, and each hour row says so.
    assert {h["apportioned_matched_kwh"] for h in body["hours"]} == {100.0}
    rec = c["reconciliation"]
    assert rec["reconciles"] is True and rec["terms"][-1] == {
        "term": "outside_period_part_of_certificates_straddling_its_edge",
        "kwh": 873600.0, "certificates": 1}
    assert "certificates.apportioned" in body["cfe"]["note"]
    assert body["version"] == "s2h-v2"


@pytest.mark.parametrize("holding, spread, kwh_in, matched_from, headline, without", [
    # One certificate for the day: 2,400 kWh at 100 an hour, every hour matched, night
    # included. Without it the day is unmatched: 2,400 x 0.3 = 720 kg.
    ("day_window", 1, 2400.0, 2400.0, (100.0, 2400.0, 0.0), (0.0, 0.0, 720.0)),
    # The same 2,400 kWh issued per hour on the plant's profile, 300 kWh in each of
    # 08:00-15:00: 800 matched (33.3333%), 1,600 unmatched x 0.3 = 480 kg. Nothing is
    # spread, so with and without are the same report.
    ("plant_profile", 0, 0.0, 0.0, (33.3333, 800.0, 480.0), (33.3333, 800.0, 480.0)),
])
def test_the_same_energy_scores_better_spread_flat_and_the_report_shows_by_how_much(
        api, holding, spread, kwh_in, matched_from, headline, without):
    """p18 (B) and the verifier's v02: same energy, same plant, same load."""
    _rates(api, residual=0.3)
    org = Org(api, holding)
    p = org.period()
    org.load(100.0)
    if holding == "day_window":
        org.cert("SOLAR-DAY", DAY[0], DAY[24], 2400.0, technology="solar")
    else:
        for h in range(8, 16):
            org.cert(f"SOLAR-{h}", DAY[h], DAY[h + 1], 300.0, technology="solar")
    body = _ok(org.report(p))
    a = _apportioned(body)
    assert (a.get("certificates"), a.get("kwh_in_period"), a.get("matched_kwh")) == (
        spread, kwh_in, matched_from)
    keys = ("cfe_score_pct", "matched_kwh", "hourly_market_based_kg_co2e")
    assert _headline(body) == dict(zip(keys, headline))
    assert a["without_apportioned_matching"] == {**dict(zip(keys, without)),
                                                 "withheld_reason": None}
    night = [h["apportioned_matched_kwh"] for h in body["hours"][:8]]
    assert night == ([100.0] * 8 if spread else [0.0] * 8)


@pytest.mark.parametrize("first", ["apportioned", "hourly"])
def test_an_hour_shared_by_both_kinds_spends_the_hour_issued_one_first(api, first):
    """Load 100 kWh in each of 00-03 and an explicit 0 kWh after; residual 0.5. An hourly
    certificate of 100 kWh in 00, and one of 200 kWh over 00-04 (50 an hour), both at 0
    kg/kWh, registered in either order. Hour 00 holds 150 for a load of 100: at equal
    intensity the hour-issued one is spent and the spread one's 50 is surplus. Then 50
    matched in each of 01-03. Matched 100 + 150 = 250 of 400 (62.5%), 150 of it spread;
    unmatched 3 x 50 x 0.5 = 75 kg. Without the spread one: 100 matched (25%), 300 x 0.5
    = 150 kg. Either registration order publishes the same figures."""
    _rates(api, residual=0.5)
    org = Org(api, first)
    p = org.period()
    org.load([100.0] * 4 + [0.0] * 20)
    made = {"apportioned": lambda: org.cert("SPREAD", DAY[0], DAY[4], 200.0),
            "hourly": lambda: org.cert("HOURLY", DAY[0], DAY[1], 100.0)}
    made[first]()
    made["hourly" if first == "apportioned" else "apportioned"]()
    body = _ok(org.report(p))
    a = _apportioned(body)
    assert (a.get("certificates"), a.get("kwh_in_period"), a.get("matched_kwh")) == (
        1, 200.0, 150.0)
    assert _headline(body) == {"cfe_score_pct": 62.5, "matched_kwh": 250.0,
                               "hourly_market_based_kg_co2e": 75.0}
    assert a["without_apportioned_matching"] == {
        "cfe_score_pct": 25.0, "matched_kwh": 100.0, "hourly_market_based_kg_co2e": 150.0,
        "withheld_reason": None}
    assert body["certificates"]["surplus_kwh_not_carried_forward"] == 50.0
    assert [h["apportioned_matched_kwh"] for h in body["hours"][:4]] == [0.0, 50.0, 50.0,
                                                                          50.0]


@pytest.mark.parametrize("gap", ["unpriced", "incomplete"])
def test_the_comparison_withholds_its_total_rather_than_guess_it(api, gap):
    """AFTERNOON spreads 1,200 kWh over 12:00-24:00, 100 an hour, against 100 kWh an
    hour. unpriced: residual 0.3 in the morning, none in the afternoon. With it the
    afternoon is matched and the morning priced: 50%, 1,200 kWh, 12 x 100 x 0.3 = 360 kg.
    Without it 1,200 kWh is unmatched in hours with no residual rate, and the average is
    never substituted: withheld. incomplete: no load in hour 23 (0.3 throughout), so
    11 x 100 = 1,100 of 2,300 kWh is matched, 47.8261%, and no total either way."""
    org = Org(api, "Gap")
    p = org.period()
    org.load(100.0, hours=DAY[:24] if gap == "unpriced" else DAY[:23])
    _rates(api, hours=DAY[:12])
    _rates(api, residual=None if gap == "unpriced" else 0.3, hours=DAY[12:24])
    org.cert("AFTERNOON", DAY[12], DAY[24], 1200.0)
    body = _ok(org.report(p))
    without = _apportioned(body).get("without_apportioned_matching") or {}
    assert (without.get("cfe_score_pct"), without.get("matched_kwh"),
            without.get("hourly_market_based_kg_co2e")) == (0.0, 0.0, None)
    if gap == "unpriced":
        assert list(_headline(body).values()) == [50.0, 1200.0, 360.0]
        assert ("1200.0 kWh of unmatched load is in hours with no published residual rate"
                in without["withheld_reason"])
    else:
        assert list(_headline(body).values()) == [47.8261, 1100.0, None]
        assert "hour coverage is incomplete" in without["withheld_reason"]


def test_every_place_that_says_surplus_never_offsets_states_the_exception():
    """README, the report catalogue and the SPA's note said surplus in one hour never
    offsets a deficit in another, while one annual certificate could be spread over
    every hour of the year. Each now states the exception and points at the figures."""
    import pathlib

    from app.reports.framework_guidance import FRAMEWORKS

    readme = " ".join(pathlib.Path("README.md").read_text().split())
    assert ("never offsets a deficit in another, with one stated exception: a certificate "
            "whose production window spans several hours is spread over them at an even "
            "rate, and `certificates.apportioned`") in readme
    ts = pathlib.Path("frontend/src/frameworks.ts").read_text()
    note = ts[ts.index('key: "hourly_scope2"'):]
    note = note[:note.index("params:")]
    said = " ".join(FRAMEWORKS["ghg_protocol_scope2"]["key_points"])
    for text in (readme, note, said):
        assert "spread over them at an even rate" in text
        assert "spent highest intensity first, so registration order never moves" in text
    assert "never offsets a deficit in another, with one exception" in note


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


# --- H7: the report walks the period's hours, not the certificate's ----------------------

def test_a_thousand_year_certificate_costs_a_one_day_report_next_to_nothing(api):
    """1500-01-01 to 2500-01-01 is 365,000 days plus 243 leap days (250 years divisible by
    4, less the 10 centuries, plus 1600, 2000 and 2400) = 365,243 days = 8,765,832 hours.
    8,765,832 kWh over them is 1 kWh an hour: the day holds 24, matching its 1 kWh an
    hour, and 8,765,808 is produced outside it. A second 1,000-year certificate
    (1027-2027, 5 kWh) ends as the day begins: outside the period. a0c23bb listed and
    parsed every hour of both windows: about 30 s each."""
    _rates(api, residual=0.3)
    org = Org(api, "Millennia")
    p = org.period()
    org.load(1.0)
    started = time.perf_counter()
    _ok(org.report(p))
    without_them = time.perf_counter() - started
    org.cert("MILLENNIUM", "1500-01-01T00:00:00", "2500-01-01T00:00:00", 8765832.0)
    org.cert("BEFORE", "1027-01-01T00:00:00", "2027-01-01T00:00:00", 5.0)
    started = time.perf_counter()
    body = _ok(org.report(p))
    with_them = time.perf_counter() - started
    assert with_them < 1.0 + 20 * without_them, (with_them, without_them)
    a = _apportioned(body)
    assert (a.get("kwh_in_period"), a.get("matched_kwh")) == (24.0, 24.0)
    assert a["listed"][0]["hours_spread_over"] == 8765832
    assert a["without_apportioned_matching"]["hourly_market_based_kg_co2e"] == 7.2
    assert body["certificates"]["excluded"]["outside_period"] == 1
    rec = body["certificates"]["reconciliation"]
    assert (rec["reconciles"], rec["certificates_held_kwh"]) == (True, 8765837.0)
    assert [t["kwh"] for t in rec["terms"]] == [24.0, 0.0, 0.0, 0.0, 0.0, 0.0, 5.0,
                                                 8765808.0]


# --- H8: a figure too large for a double is null, with a reason --------------------------

def _not_finite(body) -> dict:
    return body.get("figures_not_finite") or {}


def test_load_whose_hourly_sum_overflows_is_null_with_a_reason(api):
    """The verifier's v09 (a): meters m1 and m2 each store 1.5e308 kWh in hour 03. Each
    is finite; their sum, 3e308, is past the largest double (about 1.797e308). Load,
    unmatched load and the CFE score over it are null and listed, and the report is 200.
    Matched load is 0 (no certificate) and is still published as a number."""
    org = Org(api, "BigLoad")
    p = org.period()
    org.load(1.5e308, hours=[DAY[3]], point="m1")
    org.load(1.5e308, hours=[DAY[3]], point="m2")
    body = _ok(org.report(p))
    cfe = body["cfe"]
    assert (cfe["total_load_kwh"], cfe["unmatched_kwh"], cfe["cfe_score_pct"],
            cfe["matched_kwh"]) == (None, None, None, 0.0)
    nf = _not_finite(body)
    assert {"cfe.total_load_kwh", "cfe.unmatched_kwh", "cfe.cfe_score_pct",
            "hour_coverage.load_quality.estimation_unknown_kwh"} <= set(nf.get("figures", []))
    assert nf["count"] == len(nf["figures"]) and nf["hour_rows"] == 1
    assert "1.8e308" in nf["reason"]
    assert body["hours"][0]["load_kwh"] is None


def test_load_that_is_large_but_finite_is_published_as_a_number(api):
    """The negative control: 1e300 kWh in each meter sums to 2e300, which a double
    holds; so do two 1e300 kWh certificates in hour 05, which has no load, and OFF's
    1e306 kWh over 05:30-06:30, half in each hour (1e306 x 1,800 s would overflow on
    the way to / 3,600 s). Nothing is nulled, and the holding still reconciles."""
    org = Org(api, "LargeLoad")
    p = org.period()
    org.load(1e300, hours=[DAY[3]], point="m1")
    org.load(1e300, hours=[DAY[3]], point="m2")
    org.cert("BIG-A", DAY[5], DAY[6], 1e300)
    org.cert("BIG-B", DAY[5], DAY[6], 1e300)
    org.cert("OFF", "2027-01-01T05:30:00", "2027-01-01T06:30:00", 1e306)
    body = _ok(org.report(p))
    assert (body["cfe"]["total_load_kwh"], body["cfe"]["cfe_score_pct"]) == (2e300, 0.0)
    rec = body["certificates"]["reconciliation"]
    assert (rec["reconciles"], rec["certificates_held_kwh"]) == (True, 1e306 + 2 * 1e300)
    assert body.get("figures_not_finite") == NONE_NOT_FINITE


def test_certificates_whose_sum_overflows_are_null_and_never_reconciled(api):
    """p09: two certificates of 1e308 kWh in hour 00, against 100 kWh in every hour at a
    0.3 residual. Hour 00 matches 100, so matched is 100 and the total is 2,300 x 0.3 =
    690 kg: both finite, both published. The surplus (2e308 - 100) and the certificates
    held (2e308) are not: null and listed, and the reconciliation says it cannot check a
    breakdown it cannot add up, rather than passing it."""
    _rates(api, residual=0.3)
    org = Org(api, "BigCerts")
    p = org.period()
    org.load(100.0)
    org.cert("BIG-0", DAY[0], DAY[1], 1e308)
    org.cert("BIG-1", DAY[0], DAY[1], 1e308)
    body = _ok(org.report(p))
    assert (body["cfe"]["matched_kwh"],
            body["emissions"]["hourly_market_based_kg_co2e"]) == (100.0, 690.0)
    c = body["certificates"]
    assert c["surplus_kwh_not_carried_forward"] is None
    rec = c["reconciliation"]
    assert (rec["reconciles"], rec["terms"], rec["certificates_held_kwh"]) == (
        False, None, None)
    assert "cannot be checked" in rec["withheld_reason"]
    figures = set(_not_finite(body)["figures"])
    assert {"certificates.surplus_kwh_not_carried_forward",
            "certificates.reconciliation.certificates_held_kwh"} <= figures


def test_a_holding_too_large_to_sum_is_never_vouched_for(api, monkeypatch):
    """The gate's own control. Held: two 1e308 kWh certificates, so the holding sums to
    inf and its tolerance, ulp(inf), is inf: |terms - held| <= inf passes ANY breakdown.
    The matcher is made to lose LOST: the terms sum to 1e308 against inf, and the
    breakdown must be withheld, not shown as reconciling."""
    from app.services import hourly_scope2 as hs
    org = Org(api, "Lost")
    p = org.period()
    org.load(100.0)
    _rates(api)
    lost = org.cert("LOST", DAY[0], DAY[1], 1e308)
    org.cert("KEPT", DAY[1], DAY[2], 1e308)
    real = hs._certificates_by_hour
    monkeypatch.setattr(hs, "_certificates_by_hour", lambda *a: (lambda b, *rest: (
        {k: [i for i in v if i["certificate_id"] != lost] for k, v in b.items()},
        *rest))(*real(*a)))
    rec = _ok(org.report(p))["certificates"]["reconciliation"]
    assert (rec["reconciles"], rec["terms"]) == (False, None)
    assert "cannot be checked" in rec["withheld_reason"]


def test_a_period_the_overflowing_certificates_lie_outside_is_still_answered(api):
    """The verifier's v09 (b): two certificates of 9e307 kWh in 2027 hours 05 and 06, and
    a 2030 period with no load. The report is not available (no load), and the
    certificates' kWh outside the period (1.8e308) is null, never a 500."""
    org = Org(api, "Unrelated")
    p = org.period("2030-01-01", "2030-01-01")
    org.cert("BIG-5", DAY[5], DAY[6], 9e307)
    org.cert("BIG-6", DAY[6], DAY[7], 9e307)
    body = _ok(org.report(p))
    assert body["available"] is False
    rec = body["certificates"]["reconciliation"]
    assert (rec["reconciles"], rec["certificates_held_kwh"]) == (False, None)
    assert "certificates.reconciliation.certificates_held_kwh" in _not_finite(body)[
        "figures"]


def test_a_rate_whose_product_overflows_nulls_the_total_with_a_reason(api):
    """p09 (3): a 10 kWh certificate at 1e308 kg/kWh in hour 00, against 10 kWh in every
    hour. The day is complete and priced, so the total would be published, but 10 x 1e308
    is past a double: it is null and listed. The CFE score, 10 of 240 kWh = 4.1667%, is
    finite and published."""
    _rates(api, residual=0.3)
    org = Org(api, "BigRate")
    p = org.period()
    org.load(10.0)
    org.cert("RATE", DAY[0], DAY[1], 10.0, rate=1e308)
    body = _ok(org.report(p))
    assert body["cfe"]["cfe_score_pct"] == 4.1667
    assert (body["emissions"]["hourly_market_based_kg_co2e"],
            body["emissions"]["hours_with_load_data"]["matched_kg_co2e"]) == (None, None)
    assert {"emissions.hourly_market_based_kg_co2e",
            "emissions.hours_with_load_data.matched_kg_co2e"} <= set(
        _not_finite(body)["figures"])

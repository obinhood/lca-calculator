"""A row's consumption window, not its bill date, decides the vintage it is priced at.

A bill dated 5 January 2026 for December 2025's electricity was counted in FY2025 by its
window, but priced by its bill date: the 2026 residual mix, a 2026 REC, the 2026 CPI and
the 2026 data-quality year. The window decided membership and, when it straddled a period
boundary, the prorated share, but `coverage_overlap` returns (1.0, None) for a window wholly
inside the period and the pricing date then fell back to `date`. Consumption is priced at
the vintage it occurred in (GHG Protocol Scope 2 Guidance, Ch. 7 quality criteria: an
instrument must come from a vintage close to the consumption it covers), so the window
start prices a row whose window lies wholly inside the period, the overlap start prices a
prorated share, and a run with no period prices a windowed row at its window start.

Reference data is the only thing written straight to the database (the catalogue an
admin loads): an electricity factor for GB of 0.17 kg/kWh, published for 2024; a
professional-services spend factor of 0.045 kg/GBP at base year 2020; GBP CPI 2020 = 100,
2025 = 122, 2026 = 125. The residual mix (GB 2025 = 0.40, 2026 = 0.30 kg/kWh) is posted
through its admin route, and everything else through the routes a preparer uses.
"""
import itertools

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import EmissionFactor, PriceIndex

ADMIN = {"X-Admin-Key": "window-admin"}
HEADER = "date,category,subcategory,description,quantity,unit,geo,coverage_start,coverage_end\n"
_NAMES = itertools.count(1)
DEC25_POWER = "2026-01-05,electricity,,Dec-2025 power billed 5 Jan 2026,1000,kWh,GB,2025-12-01,2025-12-31\n"
DEC25_FEES = ("2026-01-05,spend,professional_services,Dec-2025 fees invoiced 5 Jan 2026,1000,GBP,GB,"
              "2025-12-01,2025-12-31\n")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN["X-Admin-Key"])
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    s.add_all([
        EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh", gwp_set="AR6",
                       value=0.17),
        EmissionFactor(source="T", version="1", geography="GB", year=2020, category="spend",
                       subcategory="professional_services", unit="GBP", gwp_set="AR6",
                       value=0.045, method_type="spend_based", base_year=2020),
        PriceIndex(currency="GBP", year=2020, index_value=100.0),
        PriceIndex(currency="GBP", year=2025, index_value=122.0),
        PriceIndex(currency="GBP", year=2026, index_value=125.0),
    ])
    s.commit()
    s.close()

    def override():
        d = Session()
        try:
            yield d
        finally:
            d.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    c = TestClient(main_mod.app)
    for year, rate in ((2025, 0.40), (2026, 0.30)):
        r = c.post("/reference/residual_mix_rates", headers=ADMIN, params={
            "market": "GB", "year": year, "kg_co2e_per_kwh": rate, "publisher": "AIB",
            "gwp_set": "AR6"})
        assert r.status_code == 200, r.text
    yield c
    main_mod.app.dependency_overrides.clear()


def _tenant(c, rows, period=("2025-01-01", "2025-12-31"), rec=None):
    """(headers, summary, lineage lines) of one run over `rows`, holding at most one REC."""
    hdr = {"X-API-Key": c.post("/organisations", params={
        "name": f"W{next(_NAMES)}"}).json()["api_key"]}
    r = c.post("/activities/upload_csv", headers=hdr,
               files={"file": ("bills.csv", (HEADER + rows).encode(), "text/csv")})
    assert r.status_code == 200, r.text
    if rec is not None:
        r = c.post("/market_instruments", headers=hdr, params={
            "instrument_type": "rec", "kg_co2e_per_kwh": 0.0, "coverage_kwh": 1000,
            "market": "GB", "start_date": rec[0], "end_date": rec[1]})
        assert r.status_code == 200, r.text
    params = {}
    if period is not None:
        params["reporting_period_id"] = c.post("/reporting_periods", headers=hdr, params={
            "label": "P", "start_date": period[0], "end_date": period[1]}).json()["id"]
    s = c.post("/calculate/run", headers=hdr, params=params)
    assert s.status_code == 200, s.text
    s = s.json()
    lines = c.get(f"/runs/{s['run']['id']}/lineage", headers=hdr).json()["line_items"]
    return hdr, s, lines


def _line(lines, method):
    [li] = [x for x in lines if x["method"] == method]
    return li["detail"]


# --- contractual instruments: the window's vintage, not the bill's ---------------------

def test_a_rec_of_the_consumptions_year_covers_a_bill_dated_after_it(env):
    """December 2025's 1000 kWh, billed 5 Jan 2026, against a calendar-2025 REC for
    1000 kWh at 0.0: market-based = 1000 x 0.0 = 0.00 kg. Priced at the bill date the
    REC did not apply and the line took the 2026 residual mix: 1000 x 0.30 = 300.00."""
    _, s, lines = _tenant(env, DEC25_POWER, rec=("2025-01-01", "2025-12-31"))
    assert s["scope2"]["location_based"] == pytest.approx(1000 * 0.17)       # 170.00
    assert s["scope2"]["market_based"] == pytest.approx(0.0)
    m = _line(lines, "market")
    assert [(a["instrument_type"], a["kwh_covered"]) for a in m["allocations"]] == [
        ("rec", 1000.0)]
    assert m["residual_mix_year_key"] == 2025


def test_a_rec_of_the_bills_year_does_not_cover_the_previous_years_consumption(env):
    """Only a calendar-2026 REC is held. It cannot cover December 2025, so the line takes
    the 2025 residual mix: 1000 x 0.40 = 400.00 kg. Priced at the bill date the 2026 REC
    covered it and the figure was 0.00."""
    _, s, lines = _tenant(env, DEC25_POWER, rec=("2026-01-01", "2026-12-31"))
    assert s["scope2"]["market_based"] == pytest.approx(1000 * 0.40)
    m = _line(lines, "market")
    assert [a["instrument_type"] for a in m["allocations"]] == ["residual_mix"]
    assert m["residual_mix_year_key"] == 2025
    assert m["residual_mix_rate_kg_per_kwh"] == pytest.approx(0.40)


def test_the_same_bill_for_januarys_consumption_takes_the_bills_vintage(env):
    """Negative control, varying the cause: the bill is the same date, but its window is
    January 2026, so FY2026 prices it at 2026 — the 2026 REC covers it (0.00), and with
    only a 2025 REC the 2026 residual mix applies: 1000 x 0.30 = 300.00 kg."""
    jan26 = DEC25_POWER.replace("2025-12-01,2025-12-31", "2026-01-01,2026-01-31")
    fy26 = ("2026-01-01", "2026-12-31")
    _, covered, _ = _tenant(env, jan26, period=fy26, rec=("2026-01-01", "2026-12-31"))
    assert covered["scope2"]["market_based"] == pytest.approx(0.0)
    _, uncovered, lines = _tenant(env, jan26, period=fy26, rec=("2025-01-01", "2025-12-31"))
    assert uncovered["scope2"]["market_based"] == pytest.approx(1000 * 0.30)
    assert _line(lines, "market")["residual_mix_year_key"] == 2026


# --- spend deflation and data quality read the same date ------------------------------

def test_spend_is_deflated_from_the_year_the_window_falls_in(env):
    """GBP 1000 of December 2025 fees at the 2025 CPI: 1000 x 100/122 x 0.045 =
    36.885246 kg. At the bill's 2026 CPI it was 1000 x 100/125 x 0.045 = 36.000000."""
    _, s, lines = _tenant(env, DEC25_FEES)
    li = [x for x in lines if x["detail"].get("spend_normalization")]
    assert len(li) == 1
    sn = li[0]["detail"]["spend_normalization"]
    assert (sn["spend_year"], sn["cpi_from"], sn["cpi_to"]) == (2025, 122.0, 100.0)
    assert li[0]["co2e"] == pytest.approx(1000 * 100 / 122 * 0.045)
    assert s["total_co2e"] == pytest.approx(36.885245901639344)


def test_the_data_quality_year_is_the_windows(env):
    """The electricity factor is published for 2024. Consumption in 2025 is one year from
    it, temporal score 1 (dq.temporal_score: a difference of at most 1 year); the bill's
    2026 is two years from it, score 2."""
    _, _, lines = _tenant(env, DEC25_POWER)
    assert _line(lines, "location")["data_quality"]["indicators"]["temporal"] == 1


# --- membership: a window with no bill date is not a data error ----------------------

def test_a_windowed_row_with_no_bill_date_is_counted_in_the_period_its_window_is_in(env):
    """June 2025's 100 kWh with an empty `date`. The window places it in FY2025, where it
    is 100 x 0.17 = 17.00 kg, and the run excludes nothing. It used to be admitted by its
    window and then excluded as 'missing/malformed date in a period-scoped run'."""
    row = ",electricity,,June 2025 power with no bill date,100,kWh,GB,2025-06-01,2025-06-30\n"
    _, s, _ = _tenant(env, row)
    assert s["exclusions"] == []
    assert s["total_co2e"] == pytest.approx(100 * 0.17)
    assert s["run"]["status"] == "complete"


def test_a_row_with_neither_a_date_nor_a_window_is_still_a_data_error(env):
    """Negative control: with no window there is nothing to place the row by."""
    _, s, _ = _tenant(env, ",electricity,,No date and no window,100,kWh,GB,,\n")
    assert [e["error"] for e in s["exclusions"]] == [
        "missing/malformed date in a period-scoped run"]
    assert s["total_co2e"] == pytest.approx(0.0)


def test_the_upload_does_not_say_a_windowed_row_with_no_date_will_be_excluded(env):
    """The upload's issue list told the preparer the row would be 'excluded from
    period-scoped runs as data errors'. A row with a window is not: it is placed and
    priced by its window. A row with neither keeps the warning."""
    hdr = {"X-API-Key": env.post("/organisations", params={"name": "Q"}).json()["api_key"]}
    body = HEADER + (",electricity,,windowed,100,kWh,GB,2025-06-01,2025-06-30\n"
                     ",electricity,,bare,100,kWh,GB,,\n")
    issues = env.post("/activities/upload_csv", headers=hdr,
                      files={"file": ("q.csv", body.encode(), "text/csv")}).json()["issues"]
    assert "Missing/unparseable dates in rows: [1] (kept; excluded from period-scoped runs " \
           "as data errors)" in issues
    windowed = [i for i in issues if "[0]" in i]
    assert len(windowed) == 1 and "excluded" not in windowed[0]
    assert "consumption window" in windowed[0]


# --- a run with no period prices a windowed row at its window start --------------------

def test_a_run_with_no_period_prices_a_windowed_row_at_its_window_start(env):
    """With no period the overlap is the whole window, so the window start prices it: the
    2025 REC covers it (0.00 kg) and spend takes the 2025 CPI (36.885246 kg)."""
    _, s, lines = _tenant(env, DEC25_POWER + DEC25_FEES, period=None,
                          rec=("2025-01-01", "2025-12-31"))
    assert s["scope2"]["market_based"] == pytest.approx(0.0)
    assert _line(lines, "market")["residual_mix_year_key"] == 2025
    spend = [x for x in lines if x["detail"].get("spend_normalization")]
    assert spend[0]["detail"]["spend_normalization"]["spend_year"] == 2025
    assert spend[0]["co2e"] == pytest.approx(1000 * 100 / 122 * 0.045)


def test_the_pricing_date_and_its_basis_are_frozen_on_the_line(env):
    """A reader of the lineage sees the bill dated 2026-01-05 and a 2025 residual-mix
    year; the line says which date priced it and why, read from what the run froze."""
    _, _, lines = _tenant(env, DEC25_POWER)
    for method in ("location", "market"):
        assert _line(lines, method).get("pricing_date") == {
            "date": "2025-12-01", "basis": "consumption_window_start"}
    _, _, bare = _tenant(env, DEC25_POWER.replace("2025-12-01,2025-12-31", ","),
                         period=("2026-01-01", "2026-12-31"))
    assert _line(bare, "location").get("pricing_date") == {
        "date": "2026-01-05", "basis": "record_date"}

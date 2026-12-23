"""A date is parsed once where it enters, stored as the date it names, compared as a date.

Python 3.11's date.fromisoformat reads "20250101" (ISO 8601 basic format) and
"2025-W01-1" (a week date), and the routes validated with it, then stored the caller's
text. Every later reader disagreed with the next: the hourly report's strptime refused
those forms; each string comparison put "20240101" after "2024-06-30", so a cutoff of 1
January 2024 admitted a position dated June 2024; and POST /finance/positions and
POST /scope3/declarations stored their dates without reading them at all. A writer now
accepts only YYYY-MM-DD and stores the date it read; readers compare parsed dates.

Rows written before the rule ("legacy") are planted straight into the database, as the
old writers stored them, because the API no longer accepts them.
"""
import itertools

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import ActivityRecord, FinancedPosition, ReportingPeriod

EXCLUSION = ("The group grants no franchises anywhere, so category 14 has no emissions "
             "source to report.")
NOT_DAYS = ["20250101", "2025-W01-1", "2025-1-01", "01/01/2025", "2025-01-01T00:00:00", "",
            "2025-02-30", "2025-01-01x"]
_N = itertools.count(1)


class Env:
    pass


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    e = Env()
    e.Session = sessionmaker(bind=engine)

    def override():
        s = e.Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    e.c = TestClient(main_mod.app)
    e.h = {"X-API-Key": e.c.post("/organisations", params={"name": f"D{next(_N)}"}
                                 ).json()["api_key"]}
    s = e.Session()
    e.org = s.query(main_mod.Organisation).one().id
    s.close()
    yield e
    main_mod.app.dependency_overrides.clear()


def _period(e, start, end, label="P"):
    return e.c.post("/reporting_periods", headers=e.h,
                    params={"label": label, "start_date": start, "end_date": end})


def _items(e, path):
    return e.c.get(path, headers=e.h).json()["items"]


def _plant(e, row):
    s = e.Session()
    s.add(row); s.commit(); rid = row.id
    s.close()
    return rid


# --- reporting periods --------------------------------------------------------------

@pytest.mark.parametrize("bound", ["start_date", "end_date"])
@pytest.mark.parametrize("value", NOT_DAYS)
def test_a_period_bound_not_written_yyyy_mm_dd_is_refused_and_nothing_stored(env, bound, value):
    """The first two were stored as sent; the platform read them as 1 January 2025 while
    the hourly report could not read them at all."""
    dates = {"start_date": "2025-01-01", "end_date": "2025-12-31", bound: value}
    r = _period(env, dates["start_date"], dates["end_date"])
    assert r.status_code == 400, r.text
    assert f"{bound} must be a date written YYYY-MM-DD" in r.json()["detail"]
    assert _items(env, "/reporting_periods") == []


def test_a_period_is_stored_as_the_date_it_names(env):
    """Blanks around a date are not part of it: ' 2025-01-01 ' was stored with them."""
    assert _period(env, " 2025-01-01 ", "2025-12-31\n").status_code == 200
    [p] = _items(env, "/reporting_periods")
    assert (p["start_date"], p["end_date"]) == ("2025-01-01", "2025-12-31")


def test_every_period_the_api_accepts_is_one_the_hourly_report_can_read(env):
    """H11: '20270101' and '2026-W53-5' (both 1 January 2027) were accepted, and the
    hourly report then said the period had no usable start/end date."""
    accepted = []
    for s in ("2027-01-01", "20270101", "2026-W53-5"):
        r = _period(env, s, s, label=s)
        if r.status_code != 200:
            continue
        accepted.append(s)
        rep = env.c.get("/reports/hourly_scope2", headers=env.h,
                        params={"reporting_period_id": r.json()["id"]}).json()
        assert "no usable start/end date" not in str(rep.get("reason")), (s, rep)
    assert accepted == ["2027-01-01"]


@pytest.mark.parametrize("start,end,status", [
    ("2024-01-01", "2025-12-31", 200),     # two calendar years: 366 + 365 = 731 days
    ("2024-12-30", "2026-01-03", 200),     # a 53-week year and a little: 370 days
    ("2025-01-01", "2025-01-01", 200),     # one day
    ("2024-01-01", "2026-01-01", 400),     # 732 days
    ("2025-01-01", "9999-12-31", 400),     # H7: 2.9 million days, 70 million hours
    ("0001-01-01", "2025-12-31", 400),
    ("2025-12-31", "2025-01-01", 400),     # the end before the start
])
def test_a_period_is_at_most_two_years_long(env, start, end, status):
    r = _period(env, start, end)
    assert r.status_code == status, r.text
    if status == 400 and start < end:
        assert "at most 731 days" in r.json()["detail"]
    assert len(_items(env, "/reporting_periods")) == (status == 200)


def _hq_series(e):
    """One declared series: HQ electricity, 100 kWh in March 2024 and 1200 in March 2025."""
    body = ("date,category,subcategory,description,quantity,unit,geo\n"
            "2024-03-01,electricity,,HQ 2024,100,kWh,GB\n"
            "2025-03-01,electricity,,HQ 2025,1200,kWh,GB\n")
    assert e.c.post("/activities/upload_csv", headers=e.h, files={
        "file": ("hq.csv", body.encode(), "text/csv")}).status_code == 200
    assert e.c.post("/activities/series_key", headers=e.h, params={
        "series_key": "hq-electricity", "category": "electricity"}).status_code == 200


def test_the_series_screen_reads_a_legacy_period_as_the_dates_it_names(env):
    """T1: a period stored as '20250101'..'20251231' was compared as text, so no 2025 row
    fell inside it and the screen reported 'no_comparable_series' over 1200 kWh of 2025
    electricity. Read as dates, HQ electricity went from 100 kWh (2024) to 1200 kWh
    (2025): ratio 1200 / 100 = 12, past the 3x backstop."""
    _hq_series(env)
    base = _period(env, "2024-01-01", "2024-12-31", "FY24").json()["id"]
    cur = _plant(env, ReportingPeriod(organisation_id=env.org, label="FY25",
                                      start_date="20250101", end_date="20251231",
                                      frozen=False))
    scr = env.c.get("/reports/series_screen", headers=env.h, params={
        "current_period_id": cur, "baseline_period_id": base}).json()
    assert scr["status"] == "screened", scr
    assert scr["current_period"]["days"] == 365 and scr["period_length_comparable"] is True
    [f] = scr["findings"]
    assert (f["baseline_quantity"], f["current_quantity"], f["ratio"]) == (100.0, 1200.0, 12.0)


def test_the_series_screen_refuses_a_period_whose_dates_cannot_be_read(env):
    """A legacy period starting '2025-02-30' names no day. As text it sorted before
    '2025-03-01' and the screen compared a 1200 kWh 'FY25'; read as an open bound, it
    would have swept in the 2024 row as well. Neither is a scope: it is refused."""
    _hq_series(env)
    base = _period(env, "2024-01-01", "2024-12-31", "FY24").json()["id"]
    cur = _plant(env, ReportingPeriod(organisation_id=env.org, label="FY25",
                                      start_date="2025-02-30", end_date="2025-12-31",
                                      frozen=False))
    scr = env.c.get("/reports/series_screen", headers=env.h, params={
        "current_period_id": cur, "baseline_period_id": base}).json()
    assert (scr["available"], scr["status"]) == (False, "period_not_dated"), scr
    assert not scr.get("findings")


def test_the_series_screen_places_an_undated_row_by_its_window_as_the_run_does(env):
    """A row with no date but a consumption window is placed by the window in a run
    (compute_co2e counts it, not a data_error), so the screen places it the same way:
    the March 2025 reading of 1200 kWh, declared for 2025-03-01..2025-03-31, is FY25's.
    100 kWh (2024) to 1200 kWh (2025) is a ratio of 12, past the 3x backstop."""
    body = ("date,category,subcategory,description,quantity,unit,geo\n"
            "2024-03-01,electricity,,HQ 2024,100,kWh,GB\n")
    assert env.c.post("/activities/upload_csv", headers=env.h, files={
        "file": ("hq.csv", body.encode(), "text/csv")}).status_code == 200
    _plant(env, ActivityRecord(organisation_id=env.org, date=None, category="electricity",
                               subcategory="", description="HQ 2025", quantity=1200.0,
                               unit="kWh", geo="GB", coverage_start="2025-03-01",
                               coverage_end="2025-03-31"))
    assert env.c.post("/activities/series_key", headers=env.h, params={
        "series_key": "hq-electricity", "category": "electricity"}).status_code == 200
    base = _period(env, "2024-01-01", "2024-12-31", "FY24").json()["id"]
    cur = _period(env, "2025-01-01", "2025-12-31", "FY25").json()["id"]
    scr = env.c.get("/reports/series_screen", headers=env.h, params={
        "current_period_id": cur, "baseline_period_id": base}).json()
    assert scr["status"] == "screened", scr
    [f] = scr["findings"]
    assert (f["baseline_quantity"], f["current_quantity"], f["ratio"]) == (100.0, 1200.0, 12.0)


# --- financed emissions: the run's cutoff, the position's date, the PCAF cutoff --------

def _position(e, as_of_date, scope1=100.0, name="AfterCutoff"):
    """outstanding 50 / denominator 100 = attribution 0.5 of the investee's emissions.
    `as_of_date` None sends no date at all."""
    params = dict(investee_name=name, asset_class="listed_equity", currency="EUR",
                  outstanding_amount=50, attribution_denominator=100,
                  investee_scope1_tco2e=scope1, investee_scope2_tco2e=0)
    if as_of_date is not None:
        params["as_of_date"] = as_of_date
    return e.c.post("/finance/positions", headers=e.h, params=params)


@pytest.mark.parametrize("value", ["20240101", "2024-W01-1", "2024-01-01T00:00:00", ""])
def test_a_financed_cutoff_not_written_yyyy_mm_dd_is_refused(env, value):
    """T2: '20240101' admitted the position dated 2024-06-30 (0.5 x 100 t = 50,000 kg)
    that '2024-01-01' excludes. Refused, and no run is written."""
    assert _position(env, "2024-06-30").status_code == 200
    r = env.c.post("/calculate/run", headers=env.h, params={"financed_as_of": value})
    assert r.status_code == 400, r.text
    assert "financed_as_of must be a date written YYYY-MM-DD" in r.json()["detail"]
    assert env.c.get("/runs", headers=env.h).json()["runs"] == []


def test_the_financed_cutoff_is_read_as_a_date(env):
    """The control: 1 January 2024 is before the position's 30 June 2024, so the cutoff
    excludes every position and the figure is not evaluated (None), never a zero."""
    assert _position(env, "2024-06-30").status_code == 200
    s = env.c.post("/calculate/run", headers=env.h,
                   params={"financed_as_of": "2024-01-01"}).json()
    assert s["financed_co2e"] is None
    s = env.c.post("/calculate/run", headers=env.h,
                   params={"financed_as_of": "2024-06-30"}).json()
    assert s["financed_co2e"] == pytest.approx(0.5 * 100 * 1000)      # 50,000 kg


@pytest.mark.parametrize("value", ["2025-02-30", "nan", "inf", "yesterday", "20250630", ""])
def test_a_position_date_not_written_yyyy_mm_dd_is_refused_and_nothing_stored(env, value):
    """T5: every one of these was stored with a 200, and '2025-02-30' then counted under
    a 2025-12-31 cutoff while the others silently dropped out."""
    r = _position(env, value)
    assert r.status_code == 400, r.text
    assert "as_of_date must be a date written YYYY-MM-DD" in r.json()["detail"]
    assert _items(env, "/finance/positions") == []


def test_a_position_is_stored_as_the_date_it_names(env):
    assert _position(env, " 2025-06-30").status_code == 200
    assert _position(env, None, name="Undated").status_code == 200   # no date: NULL
    assert {p["investee_name"]: p["as_of_date"] for p in _items(env, "/finance/positions")
            } == {"AfterCutoff": "2025-06-30", "Undated": None}


@pytest.mark.parametrize("value", ["20240101", "2024-1-1", "not a date"])
def test_the_pcaf_cutoff_not_written_yyyy_mm_dd_is_refused(env, value):
    """T2: GET /reports/pcaf?as_of=20240101 counted the June 2024 position (50 t)."""
    assert _position(env, "2024-06-30").status_code == 200
    r = env.c.get("/reports/pcaf", headers=env.h, params={"as_of": value})
    assert r.status_code == 400, r.text
    assert "as_of must be a date written YYYY-MM-DD" in r.json()["detail"]


def test_the_pcaf_report_and_the_run_count_the_same_positions(env):
    """One rule decides which positions a cutoff admits: their dates, parsed.

    A '2025-03-31' (0.5 x 100 t = 50 t), B '20250630' and C '2025-02-30' were stored by
    the old writer. As text against '2025-12-31', B ('0' after '-') fell out and C (no
    such day) counted: 50 + 5 = 55 t, while the staleness gate, which parsed, held the
    run's frozen positions {A, C} against {A, B} and called a correct run stale. Parsed,
    A and B count: 50 + 0.5 x 40 = 70 t; C's date cannot be read, so it is not counted
    under a cutoff and is named, never silently dropped."""
    assert _position(env, "2025-03-31", 100.0, "A").status_code == 200
    b = _plant(env, FinancedPosition(
        organisation_id=env.org, investee_name="B", asset_class="listed_equity",
        currency="EUR", outstanding_amount=50, attribution_denominator=100,
        investee_scope1_tco2e=40.0, investee_scope2_tco2e=0.0, data_quality_score=5,
        as_of_date="20250630"))
    c = _plant(env, FinancedPosition(
        organisation_id=env.org, investee_name="C", asset_class="listed_equity",
        currency="EUR", outstanding_amount=50, attribution_denominator=100,
        investee_scope1_tco2e=10.0, investee_scope2_tco2e=0.0, data_quality_score=5,
        as_of_date="2025-02-30"))
    pf = env.c.get("/reports/pcaf", headers=env.h, params={"as_of": "2025-12-31"}).json()
    assert pf["financed_emissions_tco2e"]["total"] == pytest.approx(50 + 20)
    assert sorted(ln["investee"] for ln in pf["lines"]) == ["A", "B"]
    assert pf.get("as_of_unreadable_position_ids") == [c]
    assert any(f"position {c}" in w and "cannot be read" in w for w in pf["warnings"])

    pid = _period(env, "2025-01-01", "2025-12-31").json()["id"]
    s = env.c.post("/calculate/run", headers=env.h, params={"reporting_period_id": pid}).json()
    assert s["financed_co2e"] == pytest.approx(70 * 1000)
    inv = env.c.get("/reports/scope3_inventory", headers=env.h,
                    params={"run_id": s["run"]["id"]}).json()
    assert not [x for x in inv["blockers"] if "changed since it was filed" in x], b


def test_a_position_with_no_date_is_named_undated_not_unreadable(env):
    """A position may be added with no as_of_date (stored NULL). Under a cutoff it cannot
    be placed at or before it, so it is not counted; but it was named among the dates that
    'cannot be read', with the remedy 'correct its date', and no route edits a position.
    A date never given and a date given that names no day stay apart, and neither warning
    prints a remedy the API cannot carry out. Counted: only 'Dated', 0.5 x 100 t = 50 t.
    Without a cutoff every position counts (50 + 50 = 100 t) and none is named."""
    u = _position(env, None, name="Undated").json()["id"]
    assert _position(env, "2025-06-30", name="Dated").status_code == 200
    bad = _plant(env, FinancedPosition(
        organisation_id=env.org, investee_name="Bad", asset_class="listed_equity",
        currency="EUR", outstanding_amount=50, attribution_denominator=100,
        investee_scope1_tco2e=100.0, investee_scope2_tco2e=0.0, data_quality_score=5,
        as_of_date="2025-02-30"))
    pf = env.c.get("/reports/pcaf", headers=env.h, params={"as_of": "2025-12-31"}).json()
    assert pf["financed_emissions_tco2e"]["total"] == pytest.approx(50)
    assert (pf.get("as_of_undated_position_ids"), pf.get("as_of_unreadable_position_ids")
            ) == ([u], [bad]), pf
    [wu] = [w for w in pf["warnings"] if f"position {u} " in w]
    [wb] = [w for w in pf["warnings"] if f"position {bad} " in w]
    assert "has no as_of_date" in wu and "cannot be read" not in wu, wu
    assert "'2025-02-30'" in wb and "cannot be read" in wb, wb
    assert not [w for w in (wu, wb) if "correct" in w]
    whole = env.c.get("/reports/pcaf", headers=env.h).json()
    assert whole["financed_emissions_tco2e"]["total"] == pytest.approx(150)
    assert (whole["as_of_undated_position_ids"], whole["as_of_unreadable_position_ids"]
            ) == ([], [])


def test_the_spa_asks_for_the_pcaf_cutoff_in_the_form_the_report_accepts(env):
    """The SPA's PCAF form asked for 'As of (ISO timestamp)', which the report refuses
    with a 400 now that its cutoff is a date. The label names the form the API takes."""
    import pathlib
    import re
    src = (pathlib.Path(__file__).resolve().parents[1] / "frontend" / "src"
           / "frameworks.ts").read_text()
    block = src[src.index('key: "pcaf"'):]
    block = block[:block.index("{ key:", 1)]
    label = re.search(r'\{ name: "as_of", label: "([^"]*)"', block).group(1)
    assert "YYYY-MM-DD" in label and "timestamp" not in label, label
    assert _position(env, "2024-06-30").status_code == 200
    q = env.c.get("/reports/pcaf", headers=env.h, params={"as_of": "2024-06-30"})
    assert q.status_code == 200 and q.json()["positions"] == 1
    assert env.c.get("/reports/pcaf", headers=env.h, params={
        "as_of": "2024-06-30T00:00:00+00:00"}).status_code == 400


# --- a run's cutoffs, read from a period whose text a filed run kept -------------------

def _removal(e, pid, as_of_date, tonnes):
    return e.c.post("/removals", headers=e.h, params=dict(
        removal_category="technological", method="DACCS", scope="1", quantity_tco2e=tonnes,
        quantification_method="metered", monitoring_method="metered",
        reporting_period_id=pid, as_of_date=as_of_date))


@pytest.mark.parametrize("kept_end", ["2025-06-30", "20250630", "2025-W27-1"])
def test_a_run_reads_a_kept_period_end_as_the_day_it_names(env, kept_end):
    """T3. Migration 91a6b71f09e4 leaves a period's text as stored once a filed run has
    read it (the run's evidence-pack hash covers it), so a period ending '20250630' or
    '2025-W27-1' (both 30 June 2025) can still be run on. The removals cutoff took that
    text and compared it as text: '2025-07-15' sorts before '20250630' ('-' before '0')
    and before '2025-W27-1' ('0' before 'W'), so a 7 t removal dated 15 July counted:
    (5 + 7) x 1000 = 12,000 kg. Read as the day it names, only the 5 t removal of 15
    June counts: 5 x 1000 = 5,000 kg. The financed cutoff taken from the same end is
    stamped on the disclosures as that day too. '2025-06-30' is the control."""
    pid = _period(env, "2025-01-01", "2025-06-30", "H1").json()["id"]
    assert env.c.post("/calculate/run", headers=env.h,
                      params={"reporting_period_id": pid}).status_code == 200
    s = env.Session()
    s.get(ReportingPeriod, pid).end_date = kept_end
    s.commit()
    s.close()
    assert _removal(env, pid, "2025-06-15", 5).status_code == 200
    assert _removal(env, pid, "2025-07-15", 7).status_code == 200
    assert _position(env, "2025-03-31", name="InPeriod").status_code == 200
    run = env.c.post("/calculate/run", headers=env.h,
                     params={"reporting_period_id": pid}).json()["run"]["id"]
    rem = env.c.get("/reports/removals", headers=env.h, params={"run_id": run}).json()
    assert rem["inventory_removals_kg"] == pytest.approx(5 * 1000), rem
    assert not [b for b in rem["blockers"] if "changed since" in b], rem["blockers"]
    inv = env.c.get("/reports/scope3_inventory", headers=env.h,
                    params={"run_id": run}).json()
    fin = inv["scope3"]["categories"]["15"]["financed_emissions"]
    assert (fin["tco2e"], fin["as_of"]) == (pytest.approx(0.5 * 100), "2025-06-30"), fin


@pytest.mark.parametrize("kept_start", ["2027-01-15", "20270115", "2027-W02-5"])
def test_a_kept_period_start_is_read_as_the_day_it_names(env, kept_start):
    """The same kept text, at the start: all three spellings are Friday 15 January 2027.
    SBTi V2.0 takes effect for periods starting on or after 2027-02-01, and as text both
    legacy forms sort after it, so the report said V2 was in force. ISAE 3410 is withdrawn
    for periods beginning on or after 2026-12-15 (ISSA 5000); the selector could not read
    either legacy form, so it took the period as unknown and accepted an ISAE 3410
    engagement with a warning, which over the control it refuses. '2027-01-15' is the
    control."""
    pid = _period(env, "2027-01-15", "2027-12-31", "FY27").json()["id"]
    run = env.c.post("/calculate/run", headers=env.h,
                     params={"reporting_period_id": pid}).json()["run"]["id"]
    s = env.Session()
    s.get(ReportingPeriod, pid).start_date = kept_start
    s.commit()
    s.close()
    v = env.c.get("/reports/sbti_v2", headers=env.h,
                  params={"run_id": run}).json()["version_applicability"]
    assert (v["period_start"], v["v2_in_force_for_period"]) == ("2027-01-15", False), v
    r = env.c.post("/assurance/engagements", headers=env.h, params={
        "run_id": run, "standard": "ISAE_3410", "level": "limited"},
        json={"assuror_name": "Assuror"})
    assert r.status_code == 400 and "withdrawn" in r.json()["detail"], r.text
    r = env.c.post("/assurance/engagements", headers=env.h, params={
        "run_id": run, "standard": "ISSA_5000", "level": "limited"},
        json={"assuror_name": "Assuror"})
    assert r.status_code == 200 and not r.json().get("warning"), r.text


# --- the Scope 3 screen's date ----------------------------------------------------------

def _declare(e, pid, **params):
    return e.c.post("/scope3/declarations", headers=e.h, params={
        "reporting_period_id": pid, "category": 14, "status": "not_applicable", **params},
        json={"justification": EXCLUSION})


@pytest.mark.parametrize("value", ["20250630", "2025-W26-1", "30/06/2025", "soon"])
def test_a_screening_date_not_written_yyyy_mm_dd_is_refused_and_nothing_stored(env, value):
    """It drives the three-year re-screen clock, and was stored without being read."""
    pid = _period(env, "2025-01-01", "2025-12-31").json()["id"]
    r = _declare(env, pid, screened_at=value)
    assert r.status_code == 400, r.text
    assert "screened_at must be a date written YYYY-MM-DD" in r.json()["detail"]
    assert _items(env, "/scope3/declarations") == []


def test_a_screening_date_is_stored_as_the_date_it_names_or_today(env):
    from app.services.calc import _utcnow_iso
    pid = _period(env, "2025-01-01", "2025-12-31").json()["id"]
    assert _declare(env, pid, screened_at="2025-06-30 ").status_code == 200
    assert [d["screened_at"] for d in _items(env, "/scope3/declarations")] == ["2025-06-30"]
    assert _declare(env, pid).status_code == 200              # none given: today, UTC
    assert [d["screened_at"] for d in _items(env, "/scope3/declarations")] == [
        _utcnow_iso()[:10]]

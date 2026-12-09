"""The hourly Scope 2 period total needs every hour of the period.

`emissions.hourly_market_based_kg_co2e` is the PERIOD's hourly market-based figure. It
was withheld when an hour's unmatched load had no residual rate, because substituting
the average would understate, but published whenever every hour that HAD load was
priced. So a period missing hours reported the sum of the hours it had, under the key a
complete period uses, qualified only by `hour_coverage.complete: false` in another
block. A missing hour is unknown consumption, not zero, and load and rates are never
negative, so that sum can only understate: the unpriced hour's reasoning exactly.

Reproduced on main through the endpoint, on a fresh database: load for 20 of a day's 24
hours, 100 kWh each, residual 0.5, no certificates -> `hourly_market_based_kg_co2e`
1000.0 beside `complete: false`. All 24 hours -> 1200.0.

The scenario below adds certificates so that the partial sum is a number nothing else
in the payload equals: load 100 kWh an hour in GB, residual 0.5 every hour, and a
100 kWh certificate at 0.02 kg/kWh in each of the first five hours.
    20 hours:  matched 5 x 100 x 0.02 = 10.0, unmatched 15 x 100 x 0.5 = 750.0 -> 760.0
    24 hours:  matched 10.0, unmatched 19 x 100 x 0.5 = 950.0 -> 960.0 (the control)
"""
import csv
import io

import pytest

from app.models import (
    GranularCertificate, HourlyGridIntensity, HourlyLoad, Organisation, ReportingPeriod,
)
from app.services.hourly_scope2 import match
from tests.green_button_util import api_env

H = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]
PARTIAL_SUM = 760.0          # what main published for the 20-hour day
COMPLETE_TOTAL = 960.0       # the 24-hour day, before and after


# --- fixtures --------------------------------------------------------------------------

def _org_period(db):
    org = Organisation(name="Coverage")
    db.add(org); db.commit(); db.refresh(org)
    p = ReportingPeriod(organisation_id=org.id, label="D1",
                        start_date="2027-01-01", end_date="2027-01-01")
    db.add(p); db.commit(); db.refresh(p)
    return org, p


def _intensity_all_day(db):
    db.add_all(HourlyGridIntensity(grid_region="GB", hour_start=h, source="T",
                                   kg_co2e_per_kwh_average=0.4,
                                   kg_co2e_per_kwh_residual=0.5) for h in H)
    db.commit()


def _scenario(db, org, hours, point="m"):
    """100 kWh an hour for `hours`; a 100 kWh certificate at 0.02 in each of H[:5]."""
    db.add_all(HourlyLoad(organisation_id=org.id, metering_point=point, hour_start=h,
                          kwh=100.0, grid_region="GB") for h in hours)
    for i, h in enumerate(H[:5]):
        db.add(GranularCertificate(
            organisation_id=org.id, issuer="E", certificate_ref=f"C{i}",
            production_start=h, production_end=H[i + 1], kwh=100.0,
            technology="wind", grid_region="GB", kg_co2e_per_kwh=0.02))
    db.commit()
    _intensity_all_day(db)


def _numbers(obj, path=""):
    """Every numeric leaf of a payload as (path, key, value, the dict holding it)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                yield f"{path}.{k}", k, v, obj
            else:
                yield from _numbers(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _numbers(v, f"{path}[{i}]")


@pytest.fixture
def env():
    yield from api_env()


def _api_scenario(hours):
    """The same scenario written into the API's database, for the endpoint tests."""
    from app import main as main_mod
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    try:
        _scenario(s, s.query(Organisation).one(), hours)
    finally:
        s.close()


def _report(client, hdr, period, **params):
    r = client.get("/reports/hourly_scope2", headers=hdr,
                   params={"reporting_period_id": period, **params})
    assert r.status_code == 200, r.text
    return r.json()


# --- the defect: a partial period's total ------------------------------------------------

def test_a_partial_period_withholds_the_total_and_names_the_missing_hours(env):
    """20 of 24 hours, every one of them priced. Main published 760.0 here."""
    client, hdr, period, _ = env
    _api_scenario(H[:20])
    body = _report(client, hdr, period)
    em, cov = body["emissions"], body["hour_coverage"]

    assert cov["complete"] is False and cov["hours_with_load_data"] == 20
    # Withheld for coverage alone: every hour that has load is priced.
    assert em["priced_completely"] is True and em["unpriced_reason"] is None
    assert em["hourly_market_based_kg_co2e"] is None
    assert cov["hours_without_load_data"] == 4
    assert cov["runs_without_load_data"] == [
        {"from": H[20], "to": H[23], "hours": 4}]
    reason = em["coverage_reason"]
    assert reason.startswith("The hourly emissions total is withheld because hour "
                             "coverage is incomplete.")
    assert f"meter 'm' has none in 4 of 24 hours: {H[20]} to {H[23]} (4 h)" in reason
    assert "unknown consumption, not zero" in reason
    assert "explicit 0 kWh rows" in reason


def test_a_complete_priced_period_reports_the_same_total_as_before(db):
    """The positive control: nothing missing, nothing unpriced, the figure main gave.
    Reads only keys main had, so it passes on main and on the fix alike."""
    org, p = _org_period(db)
    _scenario(db, org, H)
    r = match(db, org.id, p.id)
    em = r["emissions"]
    assert r["hour_coverage"]["complete"] is True and em["priced_completely"] is True
    assert em["hourly_market_based_kg_co2e"] == COMPLETE_TOTAL
    assert em["unpriced_reason"] is None


def test_a_complete_period_says_its_figures_cover_the_whole_period(db):
    org, p = _org_period(db)
    _scenario(db, org, H)
    r = match(db, org.id, p.id)
    em = r["emissions"]
    assert em["coverage_reason"] is None
    assert r["hour_coverage"]["hours_without_load_data"] == 0
    assert r["hour_coverage"]["runs_without_load_data"] == []
    block = em["hours_with_load_data"]
    assert (block["matched_kg_co2e"], block["unmatched_at_residual_kg_co2e"]) == (10.0, 950.0)
    assert block["sum_is_the_period_total"] is True
    assert r["cfe"]["covers_the_whole_period"] is True and r["cfe"]["coverage_note"] is None


def test_an_unreadable_load_row_withholds_the_total(db):
    """Every hour of the day is loaded, but a stored row whose hour cannot be read holds
    7 kWh that may belong to this period: the day's total could be short by it."""
    org, p = _org_period(db)
    _scenario(db, org, H)
    db.add(HourlyLoad(organisation_id=org.id, metering_point="m2",
                      hour_start="2027-01-01T05:00:00+garbage", kwh=7.0, grid_region="GB"))
    db.commit()
    r = match(db, org.id, p.id)
    em, cov = r["emissions"], r["hour_coverage"]
    assert cov["hours_with_load_data"] == 24 and cov["malformed_load_rows"] == 1
    assert cov["complete"] is False and em["priced_completely"] is True
    assert em["hourly_market_based_kg_co2e"] is None
    assert cov["hours_without_load_data"] == 0
    assert ("1 stored load row(s) have an hour_start that cannot be read, so their kWh "
            "may belong to this period: meter 'm2' at '2027-01-01T05:00:00+garbage' "
            "(7.0 kWh)") in em["coverage_reason"]


def test_an_ambiguous_hour_withholds_the_total(db):
    """Meter m's 05:00 stored twice, as "…05:00:00" and "…05:00:00Z": the hour is withheld
    from scoring, so the day has 23 scored hours and its total is unknown."""
    org, p = _org_period(db)
    _scenario(db, org, H)
    db.add(HourlyLoad(organisation_id=org.id, metering_point="m",
                      hour_start="2027-01-01T05:00:00Z", kwh=100.0, grid_region="GB"))
    db.commit()
    r = match(db, org.id, p.id)
    em, cov = r["emissions"], r["hour_coverage"]
    assert cov["ambiguous_hours"] == 1 and cov["hours_with_load_data"] == 23
    assert em["priced_completely"] is True
    assert em["hourly_market_based_kg_co2e"] is None
    assert ("1 hour(s) have load that is withheld as ambiguous: 2027-01-01T05:00:00"
            in em["coverage_reason"])
    # The ambiguous hour HAS data; it is named in ambiguous_load, not as a missing run.
    assert cov["hours_without_load_data"] == 0 and cov["runs_without_load_data"] == []
    assert "no load data" not in em["coverage_reason"]


def test_the_demo_day_in_a_year_withholds_the_year_total(db):
    """The one-click demo seeds one metered day into FY2025. Main published that day's
    emissions as the year's hourly market-based total. Jan 1 - Jun 14 is 165 days (3960
    hours), Jun 16 - Dec 31 is 199 days (4776 hours)."""
    from app.services.demo_seed import ensure_period, seed_hourly
    org = Organisation(name="Demo")
    db.add(org); db.commit(); db.refresh(org)
    period = ensure_period(db, org.id)
    assert seed_hourly(db, org.id, period.id)["seeded"] is True
    r = match(db, org.id, period.id)
    em, cov = r["emissions"], r["hour_coverage"]
    assert (cov["hours_in_period"], cov["hours_with_load_data"]) == (8760, 24)
    assert em["hourly_market_based_kg_co2e"] is None
    assert cov["runs_without_load_data"] == [
        {"from": "2025-01-01T00:00:00", "to": "2025-06-14T23:00:00", "hours": 3960},
        {"from": "2025-06-16T00:00:00", "to": "2025-12-31T23:00:00", "hours": 4776}]
    assert ("meter 'HQ' has none in 8736 of 8760 hours: 2025-01-01T00:00:00 to "
            "2025-06-14T23:00:00 (3960 h), 2025-06-16T00:00:00 to 2025-12-31T23:00:00 "
            "(4776 h)") in em["coverage_reason"]
    assert r["cfe"]["covers_the_whole_period"] is False


# --- what the hours with data contribute, labelled as exactly that ----------------------

def test_the_contributions_and_the_score_are_labelled_as_hours_with_data_only(db):
    org, p = _org_period(db)
    _scenario(db, org, H[:20])
    r = match(db, org.id, p.id)
    em, cfe = r["emissions"], r["cfe"]

    block = em["hours_with_load_data"]
    assert {k: block[k] for k in (
        "covers", "hours", "hours_in_period", "matched_kg_co2e",
        "unmatched_at_residual_kg_co2e", "sum_is_the_period_total")} == {
        "covers": "hours_with_load_data", "hours": 20, "hours_in_period": 24,
        "matched_kg_co2e": 10.0, "unmatched_at_residual_kg_co2e": 750.0,
        "sum_is_the_period_total": False}
    # The old names said "component" of a total they no longer compose.
    assert "matched_component_kg_co2e" not in em
    assert "unmatched_component_kg_co2e" not in em

    # The CFE score is a ratio over the hours with data: still reported, but labelled.
    assert cfe["cfe_score_pct"] == pytest.approx(25.0)          # 500 of 2000 kWh
    assert cfe["covers"] == "hours_with_load_data"
    assert cfe["covers_the_whole_period"] is False
    assert (cfe["hours_with_load"], cfe["hours_in_period"]) == (20, 24)
    assert ("over the load data that exists, not the period's score: 20 of the 24 "
            "meter-hours the period needs (1 meter(s) x 24 hours)") in cfe["coverage_note"]


def test_no_figure_in_the_payload_is_the_partial_sum_and_every_emissions_figure_is_labelled(env):
    """Measured over the whole payload, the hourly series included: the partial sum is
    published nowhere, and every kg CO2e figure sits in a block that says it covers only
    the hours with load data."""
    client, hdr, period, _ = env
    _api_scenario(H[:20])
    body = _report(client, hdr, period, include_hours=True)
    numbers = list(_numbers(body))
    assert len(body["hours"]) == 20 and numbers
    assert [p for p, _k, v, _d in numbers if v == PARTIAL_SUM] == []
    emissions = [(p, d) for p, k, _v, d in numbers if k.endswith("_kg_co2e")]
    assert [p for p, _d in emissions] == [
        ".emissions.hours_with_load_data.matched_kg_co2e",
        ".emissions.hours_with_load_data.unmatched_at_residual_kg_co2e"]
    assert all(d.get("covers") == "hours_with_load_data" for _p, d in emissions)


# --- every renderer of the payload ------------------------------------------------------

def test_every_renderer_handles_the_withheld_total(env):
    """The JSON route is the only surface that serves this payload: it is not in the
    export registry, so /export and /compliance refuse it. The generic CSV and PDF
    renderers are run over it anyway, so that registering it later cannot crash on the
    None or print the partial sum. The all-withheld payload (every hour ambiguous, no
    `cfe` or `emissions` block at all) goes through both too."""
    from app.reports.export import BUILDERS, to_csv, to_pdf
    from pypdf import PdfReader

    client, hdr, period, _ = env
    _api_scenario(H[:20])
    body = _report(client, hdr, period)
    assert body["emissions"]["hourly_market_based_kg_co2e"] is None

    assert "hourly_scope2" not in BUILDERS
    for fmt in ("csv", "pdf"):
        assert client.get("/export/hourly_scope2", headers=hdr, params={
            "reporting_period_id": period, "format": fmt}).status_code == 404
    assert client.get("/compliance/hourly_scope2", headers=hdr, params={
        "reporting_period_id": period}).status_code == 404

    rows = list(csv.reader(io.StringIO(to_csv(body))))
    assert ["emissions", "hourly_market_based_kg_co2e", ""] in rows
    assert not any("760" in cell for row in rows for cell in row)
    labelled = {r[1]: r[2] for r in rows if r[1].startswith("hours_with_load_data.")}
    assert (labelled["hours_with_load_data.covers"],
            labelled["hours_with_load_data.unmatched_at_residual_kg_co2e"]) == (
        "hours_with_load_data", "750.0")

    pdf = to_pdf(body, framework_label="Hourly Scope 2", organisation="Coverage",
                 generated_at="2027-02-01T00:00:00")
    text = "".join(pg.extract_text() for pg in PdfReader(io.BytesIO(pdf)).pages)
    assert "Hourly Scope 2" in text and "760" not in text

    # A second day whose only load is one meter-hour stored twice: every hour of it is
    # withheld, and the report has no cfe or emissions block at all.
    day2 = client.post("/reporting_periods", headers=hdr, params={
        "label": "D2", "start_date": "2027-01-02", "end_date": "2027-01-02"}).json()["id"]
    from app import main as main_mod
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    org_id = s.query(Organisation).one().id
    s.add_all(HourlyLoad(organisation_id=org_id, metering_point="m", hour_start=h,
                         kwh=100.0, grid_region="GB")
              for h in ("2027-01-02T00:00:00", "2027-01-02T00:00:00Z"))
    s.commit(); s.close()
    withheld = _report(client, hdr, day2)
    assert withheld["available"] is False and withheld["ambiguous_hours"] == 1
    assert "cfe" not in withheld and "emissions" not in withheld
    assert ["reason", "reason", withheld["reason"]] in list(
        csv.reader(io.StringIO(to_csv(withheld))))
    assert to_pdf(withheld, framework_label="Hourly Scope 2", organisation="Coverage",
                  generated_at="2027-02-01T00:00:00").startswith(b"%PDF")

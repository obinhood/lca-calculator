"""The series screen gives a period the quantity the run gives it.

GET /reports/series_screen used to attribute each row by its `date` alone, while a
period-scoped run lets a declared consumption window decide (calc.activities_in_scope)
and counts the share of the window inside the period (calc.coverage_overlap). So the
two disagreed on the commonest billing patterns: a bill dated after the period it
covers. Driven through the real routes over the real migration (tests/screening_env.py),
with electricity at 0.2 and gas at 0.18 kg/kWh so the run totals are arithmetic.
"""
import re

import pytest

from app.models import ActivityRecord
from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)
from tests.screening_env import (  # noqa: F401  (fixtures)
    ELEC, GAS, client, migrated, org, run, upload,
)


def _periods(c, hdr, *years):
    ids = []
    for y in years:
        r = c.post("/reporting_periods", headers=hdr, params={
            "label": f"CY{y}", "start_date": f"{y}-01-01", "end_date": f"{y}-12-31"})
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
    return ids


def _enrol(c, hdr, key, fname):
    r = c.post("/activities/series_key", headers=hdr,
               params={"series_key": key, "source_file": fname})
    assert r.status_code == 200, r.text


def _screen(c, hdr, current, baseline):
    r = c.get("/reports/series_screen", headers=hdr,
              params={"current_period_id": current, "baseline_period_id": baseline})
    assert r.status_code == 200, r.text
    return r.json()


def _found(body):
    return [(f["series_key"], f["baseline_quantity"], f["current_quantity"], f["ratio"],
             f["triggered_by"]) for f in body.get("findings", [])]


@pytest.mark.parametrize("dated", ["2026-01-15", "2025-12-31"])
def test_an_annual_bill_dated_after_its_year_is_compared_in_that_year(client, migrated,
                                                                      dated):
    """FY2024 12000 kWh; FY2025 36000 kWh on one bill whose window is 2025. Dated
    2026-01-15, the run counts it in FY2025 (36000 x 0.2 = 7200 kg) and the screen read
    the series as absent there; dated 2025-12-31 (the control) both always agreed. Either
    way 36000 / 12000 = 3.0 meets the 3x backstop."""
    hdr, _ = org(client, f"U10 annual bill {dated}")
    fy24, fy25 = _periods(client, hdr, 2024, 2025)
    upload(client, hdr, [("2024-12-31", "electricity", "HQ annual bill", 12000),
                         (dated, "electricity", "HQ annual bill", 36000,
                          ("2025-01-01", "2025-12-31"))], fname="hq-annual.csv")
    _enrol(client, hdr, "hq-meter", "hq-annual.csv")
    assert run(client, hdr, reporting_period_id=fy25)["total_co2e"] == \
        pytest.approx(36000 * ELEC)
    body = _screen(client, hdr, fy25, fy24)
    assert body["status"] == "screened", body
    assert _found(body) == [("hq-meter", 12000.0, 36000.0, 3.0, "backstop")]
    assert body["series_absent"] == []


def test_bills_dated_the_month_after_are_compared_in_their_own_months(client, migrated):
    """24 monthly gas bills of 1000 kWh, each dated the 5th of the next month with its
    window on its own month, and December 2025 keyed 40000. The runs count CY2024 as
    12 x 1000 = 12000 kWh (2160 kg) and CY2025 as 11 x 1000 + 40000 = 51000 kWh
    (9180 kg): 4.25x, past the backstop. By date the screen compared 11000 with 12000."""
    hdr, _ = org(client, "U10 monthly bills")
    cy24, cy25 = _periods(client, hdr, 2024, 2025)
    rows = []
    for y in (2024, 2025):
        for m in range(1, 13):
            end = {2: 29 if y == 2024 else 28, 4: 30, 6: 30, 9: 30, 11: 30}.get(m, 31)
            billed = f"{y + 1}-01-05" if m == 12 else f"{y}-{m + 1:02d}-05"
            qty = 40000 if (y, m) == (2025, 12) else 1000
            rows.append((billed, "gas", "Boiler", qty,
                         (f"{y}-{m:02d}-01", f"{y}-{m:02d}-{end}")))
    upload(client, hdr, rows, fname="boiler.csv")
    _enrol(client, hdr, "boiler", "boiler.csv")
    assert run(client, hdr, reporting_period_id=cy24)["total_co2e"] == \
        pytest.approx(12000 * GAS)
    assert run(client, hdr, reporting_period_id=cy25)["total_co2e"] == \
        pytest.approx(51000 * GAS)
    body = _screen(client, hdr, cy25, cy24)
    assert _found(body) == [("boiler", 12000.0, 51000.0, 4.25, "backstop")]


def test_a_window_across_the_year_end_is_shared_as_the_run_shares_it(client, migrated):
    """One 4000 kWh bill covering 2024-12-07..2025-03-16: 100 days, 25 of them in 2024
    and 75 in 2025, so the runs count 1000 kWh (200 kg) and 3000 kWh (600 kg). Dated
    2025-03-20, the screen gave all 4000 to 2025 and none to 2024, so the series had no
    baseline and was never compared; prorated, 3000 / 1000 = 3.0 meets the backstop."""
    hdr, _ = org(client, "U10 straddle")
    cy24, cy25 = _periods(client, hdr, 2024, 2025)
    upload(client, hdr, [("2025-03-20", "electricity", "Winter bill", 4000,
                          ("2024-12-07", "2025-03-16"))], fname="winter.csv")
    _enrol(client, hdr, "workshop", "winter.csv")
    assert run(client, hdr, reporting_period_id=cy24)["total_co2e"] == \
        pytest.approx(1000 * ELEC)
    assert run(client, hdr, reporting_period_id=cy25)["total_co2e"] == \
        pytest.approx(3000 * ELEC)
    body = _screen(client, hdr, cy25, cy24)
    assert body["status"] == "screened", body
    assert _found(body) == [("workshop", 1000.0, 3000.0, 3.0, "backstop")]
    # The same data gives other quantities than before, so the method stamp moved.
    assert body["version"] == "ser-v2"


def test_a_row_whose_date_cannot_be_read_counts_where_the_run_counts_it(client, migrated):
    """A meter's annual bills, 4000 kWh in 2024 and 12000 in 2025, two more 2025 rows of it
    whose date cannot be read ('notadate', and none) each with a window inside 2025, and a
    third such row with no window. A window places and prices a row with no date, so the
    run counts 12000 + 30000 + 5000 = 47000 kWh in CY2025. The row with neither a date nor
    a window cannot be placed: the run makes it a data error, and the screen leaves it out
    too, 47000 / 4000 = 11.75; counting it gave (47000 + 7000) / 4000 = 13.5."""
    hdr, _ = org(client, "U10 undatable rows")
    cy24, cy25 = _periods(client, hdr, 2024, 2025)
    upload(client, hdr, [("2024-06-30", "electricity", "Meter", 4000,
                          ("2024-01-01", "2024-12-31")),
                         ("2025-06-30", "electricity", "Meter", 12000,
                          ("2025-01-01", "2025-12-31")),
                         ("notadate", "electricity", "Meter", 30000,
                          ("2025-07-01", "2025-07-31")),
                         ("", "electricity", "Meter", 5000,
                          ("2025-08-01", "2025-08-31")),
                         ("notadate", "electricity", "Meter", 7000)], fname="meter.csv")
    _enrol(client, hdr, "meter", "meter.csv")
    res = run(client, hdr, reporting_period_id=cy25)
    assert res["total_co2e"] == pytest.approx(47000 * ELEC)
    assert res["coverage"]["data_errors"] == 1
    assert run(client, hdr, reporting_period_id=cy24)["total_co2e"] == \
        pytest.approx(4000 * ELEC)
    body = _screen(client, hdr, cy25, cy24)
    assert _found(body) == [("meter", 4000.0, 47000.0, 11.75, "backstop")]


# --- a baseline is the earlier of the two ----------------------------------------------------

@pytest.fixture
def growing(api):  # noqa: F811
    """Six meters over four years: five hold at 1,000 kWh, and one goes 1,000, 4,000, 16,000,
    64,000. The organisation, and its periods, oldest first."""
    org = api.org("Growing")
    ids = [org.period(f"FY{y}", f"20{y}-01-01", f"20{y}-12-31") for y in (22, 23, 24, 25)]
    with api.Session() as db:
        for n, year in enumerate((2022, 2023, 2024, 2025)):
            for meter in range(6):
                db.add(ActivityRecord(
                    organisation_id=org.id, date=f"{year}-06-15", category="electricity",
                    quantity=1000.0 * (4 ** n if meter == 5 else 1), unit="kWh", geo="GB",
                    series_key=f"m{meter}", mapping_basis="exact", mapping_status="approved"))
        db.commit()
    return org, ids


def _history(org, ids):
    return org.get("/reports/series_screen_history", period_ids=",".join(map(str, ids)))


def test_years_named_newest_first_are_not_a_fall(growing):
    """Growth of four times a year, sent newest first, was a level shift of "decrease", to be
    routed to the recalculation of the base year."""
    org, ids = growing
    [shift] = org.ok(_history(org, ids))["level_shifts"]
    assert (shift["series_key"], shift["direction"], shift["consecutive_periods"]) == (
        "m5", "increase", 3)
    r = _history(org, ids[::-1])
    assert r.status_code == 400, r.text
    # The call it names, sent as it is written.
    named = re.search(r"Send period_ids=([\d,]+)$", r.json()["detail"])[1]
    assert named == ",".join(map(str, ids))
    assert org.ok(_history(org, named.split(",")))["level_shifts"] == [shift]


@pytest.mark.parametrize("order", [(0, 1, 0, 1), (0, 1, 1, 2), (0, 2, 1, 3)])
def test_years_repeated_or_out_of_order_are_refused(growing, order):
    org, ids = growing
    r = _history(org, [ids[i] for i in order])
    assert r.status_code == 400 and "the oldest first" in r.json()["detail"], r.text
    # A list to send only where the API takes it: two years are no history.
    named = re.search(r"Send period_ids=([\d,]+)$", r.json()["detail"])
    assert (named is None) == (len(set(order)) < 3), r.text
    if named:
        org.ok(_history(org, named[1].split(",")))


def test_a_year_named_with_its_restatement_is_given_no_order_to_send(growing):
    """Neither of two periods over the same days follows the other, in any order."""
    org, ids = growing
    again = org.period("FY23 restated", "2023-01-01", "2023-12-31")
    r = _history(org, [ids[2], ids[1], again, ids[0]])
    assert r.status_code == 400 and "Send" not in r.json()["detail"], r.text


def test_an_id_no_period_can_have_is_not_found(growing):
    """SQLite cannot bind it: a 500, with the two before it in order or not."""
    org, (first, second, *_) = growing
    for pair in ((first, second), (second, first)):
        assert _history(org, [*pair, 10 ** 20]).status_code == 404


def test_a_later_baseline_is_refused_with_the_two_the_other_way_round(growing):
    org, (first, second, *_) = growing
    got = org.report("series_screen", current_period_id=first, baseline_period_id=second)
    assert (got["available"], got["status"]) == (False, "baseline_not_earlier")
    assert got["reason"].endswith(
        f"Send current_period_id={second} and baseline_period_id={first}")
    [f] = org.report("series_screen", current_period_id=second,
                     baseline_period_id=first)["findings"]
    assert (f["series_key"], f["direction"], f["ratio"]) == ("m5", "increase", 4.0)


@pytest.mark.parametrize("start, end", [
    ("2023-01-01", "2023-12-31"), ("2023-01-01", "2023-06-30"), ("2022-06-01", "2023-12-31")])
def test_a_part_of_the_period_or_the_whole_around_it_is_no_baseline(growing, start, end):
    org, (_, second, *_) = growing
    other = org.period("Other", start, end)
    got = org.report("series_screen", current_period_id=second, baseline_period_id=other)
    assert got["status"] == "baseline_not_earlier" and "Send" not in got["reason"], got


def test_a_baseline_that_shares_a_day_is_the_earlier(growing):
    """Every filer's does whose year runs from 31 March to 31 March."""
    org, _ = growing
    a, b = (org.period(f"M{y}", f"20{y}-03-31", f"20{y + 1}-03-31") for y in (22, 23))
    assert org.report("series_screen", current_period_id=b, baseline_period_id=a)["available"]

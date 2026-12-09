"""Hour coverage is per meter: every meter with a row in the period is expected in every
hour of it, and the period's total is withheld while any meter-hour is missing.

Counting hours alone read a period complete when each hour had SOME load. Reproduced
through the endpoints on a fresh database before this change: meter A 100 kWh in each of
24 hours, meter B 100 kWh in hours 00-19 and nothing after, residual 0.5 every hour, no
certificates -> `hour_coverage.complete: true`, `cfe.covers_the_whole_period: true` and
`hourly_market_based_kg_co2e` 2200.0, which leaves out whatever B drew in 20-23.
Uploading B's last four hours as explicit 0 kWh rows changed nothing: a stated zero and
a gap read the same.

    A: 24 x 100 x 0.5 = 1200.0;  B: 20 x 100 x 0.5 = 1000.0  ->  2200.0

An explicit 0 kWh row is a statement and completes the meter-hour; a missing row is
unknown. A meter with no row in the period at all is invisible, so it is not expected.
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.models import HourlyGridIntensity, HourlyLoad, Organisation
from app.services.hourly_coverage import coverage_reason, listed, meter_coverage
from app.services.hourly_inputs import _load_by_hour, meter_of
from app.services.hourly_time import _hours_between
from tests.green_button_util import api_env, feed, hourly, post, reading, usage_point

H = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]
CSV = "hour_start,kwh,grid_region,metering_point\n"
DAY = (datetime(2027, 1, 1), datetime(2027, 1, 2))
TOTAL = 2200.0               # A 1200.0 + B 1000.0, once B's last four hours are stated


@pytest.fixture
def env():
    yield from api_env()


def _session():
    from app import main as main_mod
    return next(main_mod.app.dependency_overrides[main_mod.get_db]())


def _residual_all_day():
    s = _session()
    try:
        s.add_all(HourlyGridIntensity(grid_region="GB", hour_start=h, source="T",
                                      kg_co2e_per_kwh_average=0.4,
                                      kg_co2e_per_kwh_residual=0.5) for h in H)
        s.commit()
    finally:
        s.close()


def _plant(*rows):
    """Rows as an earlier writer stored them: (metering_point, hour, kWh)."""
    s = _session()
    try:
        org = s.query(Organisation).one()
        s.add_all(HourlyLoad(organisation_id=org.id, metering_point=m, hour_start=h,
                             kwh=k, grid_region="GB") for m, h, k in rows)
        s.commit()
    finally:
        s.close()


def _csv(client, hdr, rows):
    body = CSV + "".join(f"{h},{kwh},GB,{meter}\n" for meter, h, kwh in rows)
    r = client.post("/hourly/loads", headers=hdr,
                    files={"file": ("l.csv", body, "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def _report(client, hdr, period):
    r = client.get("/reports/hourly_scope2", headers=hdr,
                   params={"reporting_period_id": period})
    assert r.status_code == 200, r.text
    return r.json()


def _a_full_b_partial(client, hdr):
    _residual_all_day()
    up = _csv(client, hdr, [("A", h, 100) for h in H] + [("B", h, 100) for h in H[:20]])
    assert (up["accepted"], up["rejected"]) == (44, 0)


# --- one meter short in hours another meter reported -------------------------------------

def test_a_meter_short_of_hours_another_reported_withholds_the_total_naming_it(env):
    client, hdr, period, _ = env
    _a_full_b_partial(client, hdr)
    body = _report(client, hdr, period)
    em, cov, cfe = body["emissions"], body["hour_coverage"], body["cfe"]

    # Every hour has SOME load, so the hour count alone reads complete...
    assert (cov["hours_with_load_data"], cov["hours_in_period"]) == (24, 24)
    assert cov["hours_without_load_data"] == 0 and cov["runs_without_load_data"] == []
    # ...but B has no row in 20-23, so the period is not.
    assert cov["complete"] is False
    assert em["priced_completely"] is True and em["unpriced_reason"] is None
    assert em["hourly_market_based_kg_co2e"] is None
    assert em["hours_with_load_data"]["sum_is_the_period_total"] is False
    assert (em["hours_with_load_data"]["meter_hours"],
            em["hours_with_load_data"]["meter_hours_expected"]) == (44, 48)

    reason = em["coverage_reason"]
    assert reason.startswith("The hourly emissions total is withheld because hour "
                             "coverage is incomplete.")
    assert ("1 of 2 meter(s) have hours with no load data: meter 'B' has none in 4 of 24 "
            "hours: 2027-01-01T20:00:00 to 2027-01-01T23:00:00 (4 h); see "
            "hour_coverage.meters.") in reason
    assert "meter 'A'" not in reason
    assert ("uploading explicit 0 kWh rows for those hours: an explicit zero is a "
            "statement, a missing row is unknown") in reason
    assert "lack load data in hours another meter reported" in cov["warning"]

    # The CFE label follows the same rule: the score is over 44 of 48 meter-hours.
    assert cfe["covers_the_whole_period"] is False
    assert (cfe["meter_hours_with_load_data"], cfe["meter_hours_expected"]) == (44, 48)
    assert "44 of the 48 meter-hours the period needs (2 meter(s) x 24 hours)" in \
        cfe["coverage_note"]


def test_the_per_meter_breakdown_says_which_meter_is_short(env):
    client, hdr, period, _ = env
    _a_full_b_partial(client, hdr)
    cov = _report(client, hdr, period)["hour_coverage"]
    assert (cov["meters_total"], cov["meters_short"]) == (2, 1)
    assert (cov["meter_hours_with_load_data"], cov["meter_hours_expected"]) == (44, 48)
    assert cov["meters"] == [
        {"metering_point": "B", "entity_id": None,
         "hours_present": 20, "hours_expected": 24, "hours_without_load_data": 4,
         "hours_withheld_as_ambiguous": 0,
         "runs_without_load_data": [{"from": H[20], "to": H[23], "hours": 4}],
         "runs_without_load_data_count": 1, "complete": False},
        {"metering_point": "A", "entity_id": None,
         "hours_present": 24, "hours_expected": 24, "hours_without_load_data": 0,
         "hours_withheld_as_ambiguous": 0, "runs_without_load_data": [],
         "runs_without_load_data_count": 0, "complete": True},
    ]


# --- the remedy is data: an explicit 0 kWh row --------------------------------------------

def test_the_short_meter_completed_with_csv_zeros_publishes_the_total(env):
    client, hdr, period, rows = env
    _a_full_b_partial(client, hdr)
    up = _csv(client, hdr, [("B", h, 0) for h in H[20:]])
    assert (up["accepted"], up["rejected"], up["rejections"]) == (4, 0, [])
    assert [rows()[("B", h)].kwh for h in H[20:]] == [0.0] * 4

    body = _report(client, hdr, period)
    em, cov = body["emissions"], body["hour_coverage"]
    assert cov["complete"] is True and cov["meters_short"] == 0
    assert cov["malformed_load_rows"] == 0 and cov["ambiguous_hours"] == 0
    assert [(m["metering_point"], m["hours_present"]) for m in cov["meters"]] == [
        ("A", 24), ("B", 24)]
    assert em["coverage_reason"] is None
    assert em["hourly_market_based_kg_co2e"] == TOTAL
    assert em["hours_with_load_data"]["sum_is_the_period_total"] is True
    assert body["cfe"]["covers_the_whole_period"] is True
    assert body["cfe"]["coverage_note"] is None


def test_a_green_button_zero_reading_is_imported_and_covers_its_hour(env):
    """B's utility export: 100 kWh (100000 Wh) in 00-19. Withheld, naming B. The next
    export carries 20-23 as explicit 0 Wh readings: imported, stored as 0 kWh, and the
    total is published."""
    client, hdr, period, rows = env
    _residual_all_day()
    _csv(client, hdr, [("A", h, 100) for h in H])

    r = post(client, hdr, feed(usage_point("B1", [reading("1", hourly([100000] * 20))])),
             metering_point="B", grid_region="GB")
    assert r.status_code == 200, r.text
    em = _report(client, hdr, period)["emissions"]
    assert em["hourly_market_based_kg_co2e"] is None
    assert "meter 'B' has none in 4 of 24 hours" in em["coverage_reason"]

    zeros = hourly([0] * 4, start=1798761600 + 20 * 3600)
    r = post(client, hdr, feed(usage_point("B1", [reading("1", zeros)])),
             metering_point="B", grid_region="GB")
    assert r.status_code == 200, r.text
    assert [rows()[("B", h)].kwh for h in H[20:]] == [0.0] * 4
    body = _report(client, hdr, period)
    assert body["hour_coverage"]["complete"] is True
    assert body["hour_coverage"]["malformed_load_rows"] == 0
    assert body["emissions"]["hourly_market_based_kg_co2e"] == TOTAL


# --- which rows are one meter --------------------------------------------------------------

@pytest.mark.parametrize("stored", [None, "", "   ", "default"])
def test_a_row_naming_no_meter_is_the_one_unnamed_meter(stored):
    """As the CSV upload reads the cell: text_cell(cell) or DEFAULT_METER."""
    assert meter_of(stored) == "default"


def test_null_blank_and_default_rows_are_one_meter_in_the_matcher():
    """The column is NOT NULL, so a NULL is fed to the reader directly: NULL holds 00-07,
    "" 08-15, "default" 16-23. One meter, every hour."""
    def row(i, point, hour):
        return SimpleNamespace(id=i, metering_point=point, entity_id=None, hour_start=hour,
                               kwh=1.0, grid_region="GB", estimated_kwh=None)
    rows = [row(i, (None, "", "default")[i // 8], h) for i, h in enumerate(H)]
    db = SimpleNamespace(query=lambda _m: SimpleNamespace(
        filter=lambda *_a: SimpleNamespace(all=lambda: rows)))
    _loads, points, unreadable, _q, ambiguous, held = _load_by_hour(db, 1, *DAY)
    assert (points, unreadable, ambiguous) == ({"default"}, [], {})
    assert held == {("default", None): set(H)}
    (only,) = meter_coverage(_hours_between(*DAY), held, ambiguous)
    assert (only["metering_point"], only["hours_present"], only["complete"]) == (
        "default", 24, True)


def test_blank_and_default_rows_complete_the_unnamed_meter_through_the_report(env):
    client, hdr, period, _ = env
    _residual_all_day()
    _csv(client, hdr, [("A", h, 100) for h in H])
    _plant(*[("", h, 100.0) for h in H[:12]], *[("default", h, 100.0) for h in H[12:]])
    body = _report(client, hdr, period)
    cov = body["hour_coverage"]
    assert cov["metering_points"] == ["A", "default"]
    assert [(m["metering_point"], m["hours_present"]) for m in cov["meters"]] == [
        ("A", 24), ("default", 24)]
    assert cov["complete"] is True
    assert body["emissions"]["hourly_market_based_kg_co2e"] == 2400.0


def test_an_hour_held_as_blank_and_as_default_is_one_meter_held_twice(env):
    """One meter-hour under two spellings is stored twice: withheld, with both
    spellings named, never summed."""
    client, hdr, period, _ = env
    _residual_all_day()
    _plant(*[("default", h, 100.0) for h in H], ("", H[3], 100.0))
    body = _report(client, hdr, period)
    cov = body["hour_coverage"]
    assert cov["ambiguous_hours"] == 1 and cov["complete"] is False
    (entry,) = cov["ambiguous_load"]
    assert (entry["hour"], entry["metering_point"], entry["kwh"]) == (
        H[3], "default", [100.0, 100.0])
    assert sorted(entry["metering_points_as_stored"]) == ["", "default"]
    # The meter holds every hour, but the withheld one is not present: it is not scored.
    (meter,) = cov["meters"]
    assert (meter["metering_point"], meter["hours_present"],
            meter["hours_withheld_as_ambiguous"], meter["hours_without_load_data"],
            meter["complete"]) == ("default", 23, 1, 0, False)
    assert body["emissions"]["hourly_market_based_kg_co2e"] is None


# --- the limits of what can be expected ----------------------------------------------------

def test_a_meter_with_no_row_in_the_period_is_not_expected_in_it(env):
    """Meter C reports only on 2 January. Nothing in 1 January's data names it, so the
    day is complete over A: a meter that never reports in a period is invisible to it."""
    client, hdr, period, _ = env
    _residual_all_day()
    _csv(client, hdr, [("A", h, 100) for h in H]
         + [("C", f"2027-01-02T{h:02d}:00:00", 100) for h in range(24)])
    body = _report(client, hdr, period)
    assert [m["metering_point"] for m in body["hour_coverage"]["meters"]] == ["A"]
    assert body["hour_coverage"]["complete"] is True
    assert body["emissions"]["hourly_market_based_kg_co2e"] == 1200.0


def test_the_breakdown_and_the_reason_are_capped():
    hours = _hours_between(*DAY)
    held = {("C", 7): set(H[::2]), **{(f"M{i:02d}", None): {H[0]} for i in range(60)}}
    meters = meter_coverage(hours, held, {})
    assert len(meters) == 61 and len(listed(meters)) == 50
    # Every meter is short; the shortest come first.
    assert [m["metering_point"] for m in meters[:2]] == ["M00", "M01"]
    c = next(m for m in meters if m["metering_point"] == "C")
    assert (c["hours_present"], c["hours_without_load_data"]) == (12, 12)
    assert (len(c["runs_without_load_data"]), c["runs_without_load_data_count"]) == (10, 12)
    reason = coverage_reason([c], 24, {}, [])
    assert ("meter 'C' (entity 7) has none in 12 of 24 hours: 2027-01-01T01:00:00 to "
            "2027-01-01T01:00:00 (1 h), 2027-01-01T03:00:00 to 2027-01-01T03:00:00 "
            "(1 h), 2027-01-01T05:00:00 to 2027-01-01T05:00:00 (1 h), and 9 more "
            "run(s)") in reason
    assert "and 58 more meter(s)" in coverage_reason(meters, 24, {}, [])

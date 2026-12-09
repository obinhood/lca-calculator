"""The meter register: a meter that sent NOTHING in a period is still seen.

Hourly coverage (#128) withholds the period's total unless every meter has load in every
hour, but it learned of a meter only from that meter's own load rows. Reproduced on main
through the API on a fresh database: meter A has 100 kWh in every hour of 2027-01-02,
meter B has rows on 2027-01-01 and none on the 2nd. The report for the 2nd published
`hourly_market_based_kg_co2e` 1200.0 with `hour_coverage.complete: true`, coverage listed
only A, and B appeared nowhere in the payload: a whole site's consumption left out of a
total presented as complete.

Hand-worked figures: residual 0.5 kg/kWh every hour, no certificates, so a full day of
meter A is 24 x 100 x 0.5 = 1200.0, and meter C's 10 kWh an hour adds 24 x 10 x 0.5 =
120.0. A 0 kWh row adds nothing.
"""
import pytest

from app.models import HourlyGridIntensity
from tests.meter_register_util import (
    D1, D2, PART, api, blocks_stating_completeness, csv_upload, register, report,
    retire, rows_for,
)

FULL_A = 1200.0
# The register's statuses, spelled out rather than imported, so this file collects (and
# fails, rather than erroring) on a tree without the register.
NOT_VERIFIED, REGISTER_INCOMPLETE, VERIFIED = (
    "not_verified", "register_incomplete", "verified_against_register")


@pytest.fixture
def env():
    yield from api()


def _intensity(env, hours):
    with env["Session"]() as s:
        s.add_all(HourlyGridIntensity(grid_region="GB", hour_start=h, source="T",
                                      kg_co2e_per_kwh_average=0.4,
                                      kg_co2e_per_kwh_residual=0.5) for h in hours)
        s.commit()


def _a_full_b_earlier(env):
    """The reproduction: A in every hour of D2, B only on D1."""
    csv_upload(env, rows_for("A", D2, 100) + rows_for("B", D1, 50))
    _intensity(env, D1 + D2)


# --- with no register: nothing changes, and nothing claims to be verified ----------------

def test_with_no_register_the_figures_are_unchanged_and_say_not_verified(env):
    """POSITIVE CONTROL, pinned to what main published: the same total, the same
    `complete`, the same meter entry, no reason and no warning. Only the label is new,
    and it says `not_verified` beside every statement of completeness."""
    _a_full_b_earlier(env)
    body = report(env, env["d2"])
    em, cov = body["emissions"], body["hour_coverage"]
    assert em["hourly_market_based_kg_co2e"] == FULL_A
    assert em["coverage_reason"] is None and cov["warning"] is None
    assert cov["complete"] is True and body["cfe"]["covers_the_whole_period"] is True
    assert em["hours_with_load_data"]["sum_is_the_period_total"] is True
    assert cov["meters"] == [{
        "metering_point": "A", "entity_id": None, "hours_present": 24,
        "hours_expected": 24, "hours_without_load_data": 0,
        "hours_withheld_as_ambiguous": 0, "runs_without_load_data": [],
        "runs_without_load_data_count": 0, "complete": True}]
    assert cov["metering_points"] == ["A"] and cov["meters_total"] == 1

    for where, block in blocks_stating_completeness(body):
        assert block.get("meter_set") == NOT_VERIFIED, where
        assert block["meter_set_note"].startswith("not verified: this organisation has "
                                                  "no meter register"), where
    reg = cov["meter_register"]
    assert (reg["status"], reg["registered_meters"], reg["expected_in_period"]) == (
        NOT_VERIFIED, 0, 0)
    assert "a meter with no load row in this period cannot be detected" in reg["note"]
    assert "POST /hourly/meters" in reg["note"]


# --- with a register: the silent meter is expected, named, and withholds the total -------

def test_a_registered_meter_with_no_rows_is_named_and_withholds_the_total(env):
    _a_full_b_earlier(env)
    register(env, "A", active_from="2027-01-01")
    b = register(env, "B", active_from="2027-01-01", label="Warehouse")
    body = report(env, env["d2"])
    em, cov = body["emissions"], body["hour_coverage"]

    assert em["hourly_market_based_kg_co2e"] is None
    assert cov["complete"] is False and (cov["meters_total"], cov["meters_short"]) == (2, 1)
    assert cov["meters"][0] == {
        "metering_point": "B", "entity_id": None, "hours_present": 0,
        "hours_expected": 24, "hours_without_load_data": 24,
        "hours_withheld_as_ambiguous": 0,
        "runs_without_load_data": [{"from": D2[0], "to": D2[23], "hours": 24}],
        "runs_without_load_data_count": 1, "complete": False, "register": "expected"}
    assert cov["meters"][1]["register"] == "expected"
    assert (cov["meter_hours_with_load_data"], cov["meter_hours_expected"]) == (24, 48)
    reason = em["coverage_reason"]
    assert reason.startswith(
        "The hourly emissions total is withheld because hour coverage is incomplete. "
        "1 of the 2 registered meter(s) active during the period have no load data in "
        f"it at all: meter 'B' (register id {b['id']}, 'Warehouse', active 2027-01-01 "
        f"to no end)")
    assert "and every registered meter active during it, is expected" in reason
    assert "meter 'B' (register id" in cov["warning"]
    reg = cov["meter_register"]
    assert reg["status"] == VERIFIED
    assert [m["id"] for m in reg["expected_without_load_data"]] == [b["id"]]
    for where, block in blocks_stating_completeness(body):
        assert block["meter_set"] == VERIFIED, where
    assert body["cfe"]["covers_the_whole_period"] is False


def test_zero_rows_for_the_silent_meter_publish_the_total(env):
    """The remedy is data, as for any short meter: 0 kWh rows say it drew nothing."""
    _a_full_b_earlier(env)
    register(env, "A")
    register(env, "B")
    csv_upload(env, rows_for("B", D2, 0))
    body = report(env, env["d2"])
    assert body["emissions"]["hourly_market_based_kg_co2e"] == FULL_A
    assert body["hour_coverage"]["complete"] is True
    assert body["hour_coverage"]["meter_register"]["status"] == VERIFIED
    assert body["emissions"]["coverage_reason"] is None


# --- a meter with load that the register does not know -----------------------------------

def test_an_unregistered_meter_with_load_is_counted_and_flagged(env):
    """Its load is real, so it is in the total. But the register evidently lacks a meter,
    so it may lack others that sent nothing: never `verified_against_register`."""
    _a_full_b_earlier(env)
    csv_upload(env, rows_for("C", D2, 10))
    register(env, "A")
    body = report(env, env["d2"])
    em, cov = body["emissions"], body["hour_coverage"]
    assert em["hourly_market_based_kg_co2e"] == FULL_A + 120.0
    assert [(m["metering_point"], m["register"]) for m in cov["meters"]] == [
        ("A", "expected"), ("C", "not_registered")]
    reg = cov["meter_register"]
    assert reg["status"] == REGISTER_INCOMPLETE
    assert reg["with_load_not_in_register"] == [
        {"metering_point": "C", "entity_id": None, "register": "not_registered"}]
    assert ("1 meter(s) with load in this period are not in the meter register for it: "
            "meter 'C' (not_registered)") in cov["warning"]
    for where, block in blocks_stating_completeness(body):
        assert block["meter_set"] == REGISTER_INCOMPLETE, where
        assert block["meter_set_note"].startswith("not verified"), where


def test_load_from_a_meter_registered_for_other_dates_is_flagged(env):
    """Registered, but retired before the period: its load in the period contradicts the
    register, so it is flagged with the registration it contradicts."""
    _a_full_b_earlier(env)
    csv_upload(env, rows_for("C", D2, 10))
    register(env, "A")
    c = register(env, "C", active_to="2027-01-01")
    reg = report(env, env["d2"])["hour_coverage"]["meter_register"]
    assert reg["status"] == REGISTER_INCOMPLETE
    [flag] = reg["with_load_not_in_register"]
    assert (flag["register"], flag["registered_as"]["id"]) == (
        "registered_for_other_dates", c["id"])


# --- when a registered meter is expected ---------------------------------------------------

def test_a_retired_meter_is_expected_up_to_its_active_to_and_not_after(env):
    """B never sends a row. Its last active day is inclusive: on D1 it is expected and
    withholds D1's total; on D2 it is not, and D2 publishes, verified."""
    csv_upload(env, rows_for("A", D1, 100) + rows_for("A", D2, 100))
    _intensity(env, D1 + D2)
    register(env, "A")
    b = register(env, "B")
    assert retire(env, b["id"], "2027-01-02")["active_to"] == "2027-01-02"
    assert report(env, env["d2"])["emissions"]["hourly_market_based_kg_co2e"] is None

    moved = retire(env, b["id"], "2027-01-01")
    assert (moved["active_to"], moved["previous_active_to"]) == ("2027-01-01", "2027-01-02")
    d1, d2 = report(env, env["d1"]), report(env, env["d2"])
    assert d1["emissions"]["hourly_market_based_kg_co2e"] is None
    assert [m["metering_point"] for m in d1["hour_coverage"]["meters"]] == ["B", "A"]
    assert d2["emissions"]["hourly_market_based_kg_co2e"] == FULL_A
    assert [m["metering_point"] for m in d2["hour_coverage"]["meters"]] == ["A"]
    assert d2["hour_coverage"]["meter_register"]["status"] == VERIFIED
    # Never deleted: the register still lists B.
    listed = env["client"].get("/hourly/meters", headers=env["hdr"]).json()["items"]
    assert {m["metering_point"] for m in listed} == {"A", "B"}


def test_a_meter_active_for_part_of_the_period_is_expected_in_all_of_it(env):
    """PART is 2027-01-01..03 (72 hours). B starts on the 2nd and reports from then: it
    is expected in every hour of the period, as a meter commissioned mid-period always
    was, so its first day is a gap until 0 kWh rows say it drew nothing. A meter starting
    after the period, and one retired before it, are not expected at all."""
    hours = PART
    csv_upload(env, rows_for("A", hours, 100) + rows_for("B", hours[24:], 100))
    _intensity(env, hours)
    register(env, "A")
    register(env, "B", active_from="2027-01-02")
    register(env, "LATER", active_from="2027-01-04")
    register(env, "EARLIER", active_from="2026-01-01", active_to="2026-12-31")
    body = report(env, env["part"])
    cov = body["hour_coverage"]
    assert body["emissions"]["hourly_market_based_kg_co2e"] is None
    assert [(m["metering_point"], m["hours_present"]) for m in cov["meters"]] == [
        ("B", 48), ("A", 72)]
    assert cov["meters"][0]["runs_without_load_data"] == [
        {"from": hours[0], "to": hours[23], "hours": 24}]
    assert cov["meter_register"]["expected_in_period"] == 2

    csv_upload(env, rows_for("B", hours[:24], 0))
    body = report(env, env["part"])
    assert body["emissions"]["hourly_market_based_kg_co2e"] == 3 * FULL_A + 2 * FULL_A
    assert body["hour_coverage"]["meter_register"]["status"] == VERIFIED


def test_a_meter_starting_on_the_periods_last_day_is_expected(env):
    """Boundaries are inclusive days: active_from on the period's only day counts."""
    csv_upload(env, rows_for("A", D2, 100))
    _intensity(env, D2)
    register(env, "A")
    register(env, "NEW", active_from="2027-01-02")
    cov = report(env, env["d2"])["hour_coverage"]
    assert [m["metering_point"] for m in cov["meters"]] == ["NEW", "A"]

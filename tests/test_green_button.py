"""Green Button (NAESB ESPI) interval parsing: every rule is a way to get a wrong number.

These run against the parser alone. tests/test_green_button_api.py drives the endpoint,
the database and the matching report. Every expected kWh below is worked by hand from
the literal Wh values in the test — never by calling the parser and checking it agrees
with itself.
"""
import time

import pytest

from app.services.green_button import GreenButtonError, parse_green_button
from app.services.green_button_import import nothing_imported_reason
from tests.green_button_util import CUSTOMER, T0, feed, hourly, reading, usage_point

H00, H01, H02 = "2027-01-01T00:00:00", "2027-01-01T01:00:00", "2027-01-01T02:00:00"


def _parse(*readings, kind=0, **kw):
    return parse_green_button(feed(usage_point("UP1", list(readings), kind=kind)), **kw)


def _kwh(parsed):
    return {r["hour_start"]: r["kwh"] for r in parsed["rows"]}


# --- units ------------------------------------------------------------------------------

@pytest.mark.parametrize("mult, expected_kwh", [
    (-3, 0.0015),     # 1500 mWh = 1.5 Wh = 0.0015 kWh
    (0, 1.5),         # 1500 Wh = 1.5 kWh
    (3, 1500.0),      # 1500 kWh
])
def test_power_of_ten_multiplier_scales_the_wh_value(mult, expected_kwh):
    parsed = _parse(reading("01", hourly([1500]), powerOfTenMultiplier=mult))
    assert _kwh(parsed) == {H00: expected_kwh}


@pytest.mark.parametrize("uom", [38, 73, 71, 169, None])
def test_a_non_energy_uom_is_refused_not_read_as_kwh(uom):
    """38 is W: demand, a RATE. 2000 W held for an hour is 2 kWh, but 2000 W sampled at
    15 minutes is not 2 kWh per quarter — reading it as energy is wrong by the interval
    length, and VArh/VAh/therms are not purchased active electricity at all."""
    parsed = _parse(reading("01", hourly([2000, 2000]), uom=uom))
    assert parsed["rows"] == []
    assert parsed["readings"][0]["status"] == "refused"
    assert "not real energy in Wh" in parsed["readings"][0]["reason"]


@pytest.mark.parametrize("mult", [None, 4, "k"])
def test_an_absent_or_undefined_multiplier_is_refused_not_defaulted(mult):
    """Defaulting a missing multiplier to 0 is a guess that is wrong by 1,000 when the
    utility meant kWh."""
    parsed = _parse(reading("01", hourly([1500]), powerOfTenMultiplier=mult))
    assert parsed["rows"] == []
    assert "scale of every value is unknown" in parsed["readings"][0]["reason"]


# --- accumulation -----------------------------------------------------------------------

@pytest.mark.parametrize("acc", [1, 3, 9])
def test_cumulative_register_reads_are_refused_not_summed_as_deltas(acc):
    """Register reads 10000, 11250, 12230 Wh. Summed as deltas: 33.48 kWh. The energy
    actually used between the reads: 2.23 kWh. Neither is stored."""
    parsed = _parse(reading("01", hourly([10000, 11250, 12230]), accumulationBehaviour=acc))
    assert parsed["rows"] == []
    assert "register reads" in parsed["readings"][0]["reason"]


@pytest.mark.parametrize("acc", [None, 0, 12])
def test_any_accumulation_other_than_delta_data_is_refused(acc):
    parsed = _parse(reading("01", hourly([1000]), accumulationBehaviour=acc))
    assert parsed["rows"] == []
    assert "only deltaData (4)" in parsed["readings"][0]["reason"]


# --- direction --------------------------------------------------------------------------

def test_reverse_flow_is_never_netted_against_consumption():
    """Delivered 2000 Wh in each hour; exported 500 then 2500. Netted, hour 00 would be
    1.5 kWh and hour 01 would go NEGATIVE. Consumption is 2.0 and 2.0."""
    parsed = _parse(reading("01", hourly([2000, 2000])),
                    reading("02", hourly([500, 2500]), flowDirection=19))
    assert _kwh(parsed) == {H00: 2.0, H01: 2.0}
    status = {r["meter_reading"].rsplit("/", 1)[-1]: r["status"] for r in parsed["readings"]}
    assert status == {"01": "imported", "02": "not_consumption"}


def test_a_file_with_only_reverse_flow_imports_nothing_and_says_why():
    parsed = _parse(reading("02", hourly([500, 2500]), flowDirection=19))
    assert parsed["rows"] == []
    assert "only reverse-flow (19)" in nothing_imported_reason(parsed)


def test_net_flow_is_refused():
    """Net (4) is delivered minus received: 2000 delivered and 500 exported reads 1500,
    an understatement of the 2000 the site consumed."""
    parsed = _parse(reading("01", hourly([1500]), flowDirection=4))
    assert parsed["rows"] == []
    assert "net flow (4)" in parsed["readings"][0]["reason"]
    assert "net flow (4)" in nothing_imported_reason(parsed)


@pytest.mark.parametrize("flow", [None, 0, 2, 20])
def test_any_direction_other_than_forward_is_refused(flow):
    parsed = _parse(reading("01", hourly([1500]), flowDirection=flow))
    assert parsed["rows"] == []
    assert "only forward (1)" in parsed["readings"][0]["reason"]


# --- what the values are, and of what ---------------------------------------------------

@pytest.mark.parametrize("qualifier", [2, 8, 9])
def test_a_statistic_of_the_energy_is_refused(qualifier):
    """average (2), maximum (8), minimum (9): not the energy delivered in the interval."""
    parsed = _parse(reading("01", hourly([1500]), dataQualifier=qualifier))
    assert parsed["rows"] == []
    assert "statistic of the energy" in parsed["readings"][0]["reason"]


def test_an_absent_data_qualifier_is_the_plain_value():
    assert _kwh(_parse(reading("01", hourly([1500]), dataQualifier=None))) == {H00: 1.5}


def test_a_gas_usage_point_is_refused_even_in_wh():
    parsed = _parse(reading("01", hourly([1500]), commodity=None), kind=1)
    assert parsed["rows"] == []
    assert "not electricity" in parsed["readings"][0]["reason"]


def test_a_meter_nothing_identifies_as_electricity_is_refused():
    parsed = _parse(reading("01", hourly([1500]), commodity=None), kind=None)
    assert parsed["rows"] == []
    assert "identifies this as electricity" in parsed["readings"][0]["reason"]


# --- assembling hours -------------------------------------------------------------------

def test_fifteen_minute_intervals_are_summed_into_their_hour():
    """250 + 300 + 275 + 425 Wh = 1250 Wh = 1.25 kWh."""
    parsed = _parse(reading("01", hourly([250, 300, 275, 425], step=900)))
    assert _kwh(parsed) == {H00: 1.25}
    assert parsed["rows"][0]["intervals"] == 4


def test_a_partly_covered_hour_is_rejected_not_stored_short():
    """Three quarters, 750 Wh: storing 0.75 kWh for an hour that drew more would make
    matching look better than it is."""
    parsed = _parse(reading("01", hourly([250, 250, 250], step=900)))
    assert parsed["rows"] == []
    [rej] = parsed["rejected_hours"]
    assert (rej["hour_start"], rej["seconds_covered"]) == (H00, 2700)
    assert rej["reason"].startswith("partial hour")


def test_overlapping_intervals_are_refused_even_when_their_seconds_sum_to_an_hour():
    """[00:00, 00:30) and [00:15, 00:45): 1800 + 1800 = 3600 seconds, so a coverage check
    alone passes it — but 00:45-01:00 is unmetered and 00:15-00:30 is counted twice."""
    parsed = _parse(reading("01", [(T0, 1800, 600, []), (T0 + 900, 1800, 600, [])]))
    assert parsed["rows"] == []
    assert parsed["rejected_hours"][0]["reason"].startswith("overlapping or duplicate")


def test_a_duplicated_block_is_refused_not_double_counted():
    block = hourly([1000])
    parsed = _parse(reading("01", blocks=[block, block]))
    assert parsed["rows"] == []                       # never 2.0
    assert parsed["rejected_hours"][0]["reason"].startswith("overlapping or duplicate")


def test_two_readings_of_one_meter_covering_the_same_hour_are_refused():
    parsed = _parse(reading("01", hourly([1000])),
                    reading("02", hourly([250, 250, 250, 250], step=900)))
    assert parsed["rows"] == []
    assert parsed["rejected_hours"][0]["intervals"] == 5


def test_an_interval_longer_than_an_hour_is_refused_not_split():
    parsed = _parse(reading("01", [(T0, 7200, 2000, [])]))
    assert parsed["rows"] == []
    assert "longer than an hour" in parsed["refused_intervals"][0]["reason"]


def test_an_interval_straddling_an_hour_boundary_is_refused_not_split():
    """[00:30, 01:30) holds 1000 Wh. Assigning it to 00:00 — the hour it starts in —
    would store a complete-looking hour that is half of another hour."""
    parsed = _parse(reading("01", [(T0 + 1800, 3600, 1000, [])]))
    assert parsed["rows"] == []
    assert "straddles an hour boundary" in parsed["refused_intervals"][0]["reason"]


def test_a_refused_interval_takes_the_hours_it_claims_with_it():
    """The reading says 1000 Wh for 00:00 and 01:00 AND 500 Wh for 00:30-01:30. Which
    is right is unknowable, so both hours go; 02:00 is untouched."""
    parsed = _parse(reading("01", hourly([1000, 1000, 1000]) + [(T0 + 1800, 3600, 500, [])]))
    assert _kwh(parsed) == {H02: 1.0}
    assert {r["hour_start"] for r in parsed["rejected_hours"]} == {H00, H01}


def test_a_refused_daily_reading_does_not_take_another_readings_hours():
    """A daily total beside the hourly series is refused as a whole (it cannot be split)
    and so cannot double count; the hourly series it summarises is still imported."""
    parsed = _parse(reading("01", hourly([1000])), reading("02", [(T0, 86400, 24000, [])]))
    assert _kwh(parsed) == {H00: 1.0}


@pytest.mark.parametrize("start", [T0 * 1000, -3600])
def test_a_start_that_is_not_epoch_seconds_is_refused(start):
    """Epoch MILLISECONDS read as seconds is the year 58970."""
    parsed = _parse(reading("01", [(start, 3600, 1000, [])]))
    assert parsed["rows"] == []
    assert "between 1970 and 2100" in parsed["refused_intervals"][0]["reason"]


def test_an_integer_no_espi_field_could_hold_is_refused_without_crashing():
    """int() of a 5,000-digit string raises; the parser must refuse, not 500."""
    parsed = _parse(reading("01", [(T0, "9" * 5000, 1000, [])]))
    assert parsed["rows"] == []
    assert "not an integer" in parsed["refused_intervals"][0]["reason"]


@pytest.mark.parametrize("value, reason", [(-250, "negative value"),
                                           ("", "value missing")])
def test_a_negative_or_missing_value_is_refused(value, reason):
    parsed = _parse(reading("01", hourly([250, value, 250, 250], step=900)))
    assert parsed["rows"] == []
    assert reason in parsed["refused_intervals"][0]["reason"]


# --- reading quality ---------------------------------------------------------------------

def test_estimated_readings_are_imported_and_their_estimated_kwh_carried():
    """Quarters of 250, 300 (estimated, 8), 275 (estimated, 9), 425 Wh: the hour is 1.25
    kWh, of which 0.575 kWh was estimated by the utility."""
    parsed = _parse(reading("01", [(T0, 900, 250, [17]), (T0 + 900, 900, 300, [8]),
                                   (T0 + 1800, 900, 275, [9]), (T0 + 2700, 900, 425, [])]))
    [row] = parsed["rows"]
    assert (row["kwh"], row["estimated_kwh"]) == (1.25, 0.575)
    assert parsed["quality"] == {"estimated_linear_interpolation": 1,
                                 "estimated_reference_day": 1, "not_reported": 1,
                                 "validated": 1}


@pytest.mark.parametrize("quality, reason", [
    (12, "projected (12)"), (15, "normalized for weather (15)"),
    (99, "not a defined QualityOfReading"), ("x", "not a defined QualityOfReading")])
def test_values_that_are_not_delivered_energy_are_refused(quality, reason):
    parsed = _parse(reading("01", hourly([1000], quality=[quality])))
    assert parsed["rows"] == []
    assert reason in parsed["refused_intervals"][0]["reason"]


# --- linkage and metering points --------------------------------------------------------

def test_an_interval_block_tied_to_no_meter_reading_is_not_imported():
    parsed = _parse(reading("01", hourly([1000]), link_block=False))
    assert parsed["rows"] == [] and parsed["unlinked_interval_blocks"] == 1


def test_a_meter_reading_without_a_reading_type_is_refused():
    parsed = _parse(reading("01", hourly([1000]), link_reading_type=False))
    assert parsed["rows"] == []
    assert "unit and direction are unknown" in parsed["readings"][0]["reason"]


def test_each_usage_point_is_its_own_metering_point():
    parsed = parse_green_button(feed(usage_point("UPA", [reading("01", hourly([1000]))]),
                                     usage_point("UPB", [reading("01", hourly([3000]))])))
    host_path = CUSTOMER.split("://", 1)[1]           # the href, host kept, scheme dropped
    assert sorted((r["metering_point"], r["kwh"]) for r in parsed["rows"]) == [
        (f"{host_path}/UsagePoint/UPA", 1.0), (f"{host_path}/UsagePoint/UPB", 3.0)]


def test_one_metering_point_name_for_two_usage_points_is_refused():
    """Two meters under one name would be summed by the matcher or overwrite each other."""
    xml = feed(usage_point("UPA", [reading("01", hourly([1000]))]),
               usage_point("UPB", [reading("01", hourly([3000]))]))
    with pytest.raises(GreenButtonError, match="2 usage points would be stored"):
        parse_green_button(xml, metering_point="site-1")


# --- hostile XML ---------------------------------------------------------------------------

def _fixture(name):
    with open(f"tests/fixtures/green_button/{name}", "rb") as fh:
        return fh.read()


def test_billion_laughs_is_refused_before_a_single_entity_is_declared():
    began = time.monotonic()
    with pytest.raises(GreenButtonError, match=r"declares a DTD \(<!DOCTYPE>\)"):
        parse_green_button(_fixture("billion_laughs.xml"))
    assert time.monotonic() - began < 1.0


def test_an_external_entity_is_refused():
    xxe = feed(prolog='<!DOCTYPE feed [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>')
    xxe = xxe.replace(b"<title>Green Button Usage Feed</title>", b"<title>&xxe;</title>")
    with pytest.raises(GreenButtonError, match=r"declares a DTD \(<!DOCTYPE>\)"):
        parse_green_button(xxe)


@pytest.mark.parametrize("raw, message", [
    (b"<feed><entry>", "not well-formed XML"),
    (b"", "not well-formed XML"),
    (b'<rss version="2.0"><channel/></rss>', "not an Atom <feed>"),
])
def test_what_is_not_a_green_button_feed_is_refused(raw, message):
    with pytest.raises(GreenButtonError, match=message):
        parse_green_button(raw)

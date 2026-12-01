"""Green Button fields that change what a value means, and files that say a thing twice.

Each case here was reproduced by execution in review of PR #116 before it was fixed:
a defaultQuality the parser never read, an exponent that overflowed into a 500, a TOU
bucket imported as the whole meter, and duplicate definitions resolved by whichever
copy happened to be read last. Expected kWh are worked by hand from the literals.
"""
import pytest

from app.services import safe_xml
from app.services.green_button import GreenButtonError, parse_green_button
from app.services.green_button_import import nothing_imported_reason
from tests.green_button_util import (
    BASE, T0, _entry, api_env, feed, hourly, post, reading, usage_point,
)

H00, H01 = "2027-01-01T00:00:00", "2027-01-01T01:00:00"
ESPI_NS = 'xmlns="http://naesb.org/espi"'


def _parse(*readings, **kw):
    return parse_green_button(feed(usage_point("UP1", list(readings))), **kw)


def _rows(parsed):
    return {r["hour_start"]: (r["kwh"], r["estimated_kwh"]) for r in parsed["rows"]}


# --- ReadingType.defaultQuality ----------------------------------------------------------

def test_default_quality_estimated_marks_every_unflagged_reading_estimated():
    """1500 Wh in each hour, the series' defaultQuality 8: all 1.5 kWh is estimated."""
    parsed = _parse(reading("01", hourly([1500, 1500]), defaultQuality=8))
    assert _rows(parsed) == {H00: (1.5, 1.5), H01: (1.5, 1.5)}
    assert parsed["quality"] == {"estimated_reference_day": 2}


def test_default_quality_projected_is_refused_like_a_projected_reading():
    parsed = _parse(reading("01", hourly([1500]), defaultQuality=12))
    assert parsed["rows"] == []
    assert "projected (12)" in parsed["refused_intervals"][0]["reason"]


def test_a_readings_own_quality_overrides_the_default():
    """Default 8, but the 01:00 reading says 17 (validated): only 00:00 is estimated."""
    parsed = _parse(reading("01", [(T0, 3600, 1500, []), (T0 + 3600, 3600, 1500, [17])],
                            defaultQuality=8))
    assert _rows(parsed) == {H00: (1.5, 1.5), H01: (1.5, 0.0)}


def test_an_unreadable_default_quality_is_refused_not_ignored():
    parsed = _parse(reading("01", hourly([1500]), defaultQuality="x"))
    assert parsed["rows"] == []
    assert "not a defined QualityOfReading" in parsed["refused_intervals"][0]["reason"]


# --- values that are not plain numbers ---------------------------------------------------

@pytest.mark.parametrize("value", ["1E999999999", "1e3", "1" + "0" * 300, "Infinity"])
def test_a_value_that_is_not_a_plain_bounded_decimal_is_refused(value):
    """1E999999999 is FINITE to Decimal and overflows the first scaleb: it was a 500."""
    parsed = _parse(reading("01", hourly([value])))
    assert parsed["rows"] == []
    assert "not a plain decimal number" in parsed["refused_intervals"][0]["reason"]


def test_an_exponent_value_is_a_refusal_over_http_not_a_500():
    gen = api_env()
    client, hdr, _, rows = next(gen)
    try:
        r = post(client, hdr, feed(usage_point("UP1", [reading("01", hourly(["1E999999999"]))])))
        assert r.status_code == 422
        assert rows() == {}
    finally:
        next(gen, None)


# --- a part of the meter is not the meter --------------------------------------------------

@pytest.mark.parametrize("field", ["tou", "cpp", "consumptionTier"])
def test_a_reading_type_that_is_one_bucket_of_the_meter_is_refused(field):
    """An on-peak series reads 0, 0, 1500 Wh: imported as the meter, two hours of 0.0
    kWh would score as perfectly matched while the site drew power all night."""
    parsed = _parse(reading("01", hourly([0, 0, 1500]), **{field: 1}))
    assert parsed["rows"] == []
    assert f"one {field} bucket" in parsed["readings"][0]["reason"]


@pytest.mark.parametrize("field", ["tou", "cpp", "consumptionTier"])
def test_a_zero_bucket_means_not_a_subset(field):
    assert _rows(_parse(reading("01", hourly([1500]), **{field: 0}))) == {H00: (1.5, 0.0)}


@pytest.mark.parametrize("field", ["tou", "cpp", "consumptionTier"])
def test_an_interval_marked_as_a_bucket_is_refused(field):
    raw = feed(usage_point("UP1", [reading("01", hourly([1500]))])).replace(
        b"<value>1500</value>", f"<value>1500</value><{field}>2</{field}>".encode())
    parsed = parse_green_button(raw)
    assert parsed["rows"] == []
    assert f"marked {field}" in parsed["refused_intervals"][0]["reason"]


@pytest.mark.parametrize("kind, imported", [(8, False), (37, False), ("x", False),
                                            (12, True), (0, True), (None, True)])
def test_only_an_energy_reading_kind_is_read_as_energy(kind, imported):
    """kind 8 is demand and 37 is power: Wh on either is not consumption."""
    parsed = _parse(reading("01", hourly([1500]), kind=kind))
    assert bool(parsed["rows"]) is imported
    if not imported:
        assert "is not energy (12)" in parsed["readings"][0]["reason"]


# --- a thing said twice ------------------------------------------------------------------

def _with_extra_entry(raw: bytes, entry: str) -> bytes:
    return raw.replace(b"</feed>", entry.encode() + b"</feed>")


def test_a_reading_type_defined_twice_is_refused_not_resolved_last_wins():
    """Wh then kWh under one href: last-wins read 1500 Wh as 1500 kWh — 1000x."""
    rt_href = f"{BASE}/ReadingType/UP1-01"
    second = _entry(rt_href, f"{BASE}/ReadingType",
                    f"<ReadingType {ESPI_NS}><accumulationBehaviour>4</accumulationBehaviour>"
                    "<commodity>1</commodity><flowDirection>1</flowDirection>"
                    "<powerOfTenMultiplier>3</powerOfTenMultiplier><uom>72</uom>"
                    "</ReadingType>")
    raw = _with_extra_entry(feed(usage_point("UP1", [reading("01", hourly([1500]))])), second)
    with pytest.raises(GreenButtonError, match="defined by 2 entries"):
        parse_green_button(raw)


@pytest.mark.parametrize("resource, href", [
    ("MeterReading", "/UsagePoint/UP1/MeterReading/01"),
    ("UsagePoint", "/UsagePoint/UP1"),
])
def test_a_meter_reading_or_usage_point_defined_twice_is_refused(resource, href):
    from tests.green_button_util import CUSTOMER
    raw = _with_extra_entry(feed(usage_point("UP1", [reading("01", hourly([1500]))])),
                            _entry(CUSTOMER + href, "", f"<{resource} {ESPI_NS}/>"))
    with pytest.raises(GreenButtonError, match="defined by 2 entries"):
        parse_green_button(raw)


def test_hrefs_differing_only_by_query_string_are_the_same_resource():
    rt_href = f"{BASE}/ReadingType/UP1-01"
    raw = feed(usage_point("UP1", [reading("01", hourly([1500]))]))
    raw = _with_extra_entry(raw.replace(rt_href.encode() + b'" rel="self"',
                                        rt_href.encode() + b'?v=1" rel="self"'),
                            _entry(rt_href + "?v=2", "", f"<ReadingType {ESPI_NS}/>"))
    with pytest.raises(GreenButtonError, match="defined by 2 entries"):
        parse_green_button(raw)


@pytest.mark.parametrize("tag, first, second", [
    ("powerOfTenMultiplier", 0, 3), ("uom", 72, 38), ("flowDirection", 1, 19)])
def test_a_reading_type_field_given_twice_is_refused_not_first_wins(tag, first, second):
    raw = feed(usage_point("UP1", [reading("01", hourly([1500]))])).replace(
        f"<{tag}>{first}</{tag}>".encode(),
        f"<{tag}>{first}</{tag}><{tag}>{second}</{tag}>".encode())
    parsed = parse_green_button(raw)
    assert parsed["rows"] == []
    assert f"gives {tag} more than once" in parsed["readings"][0]["reason"]


@pytest.mark.parametrize("old, new, tag", [
    (b"<value>1500</value>", b"<value>1500</value><value>9000</value>", "value"),
    (b"<duration>3600</duration>", b"<duration>3600</duration><duration>1800</duration>",
     "duration"),
])
def test_an_interval_field_given_twice_is_refused(old, new, tag):
    raw = feed(usage_point("UP1", [reading("01", hourly([1500]))])).replace(old, new)
    parsed = parse_green_button(raw)
    assert parsed["rows"] == []
    assert f"gives {tag} more than once" in parsed["refused_intervals"][0]["reason"]


def test_a_usage_point_naming_two_services_is_refused():
    raw = feed(usage_point("UP1", [reading("01", hourly([1500]), commodity=None)])).replace(
        b"<ServiceCategory><kind>0</kind></ServiceCategory>",
        b"<ServiceCategory><kind>1</kind></ServiceCategory>"
        b"<ServiceCategory><kind>0</kind></ServiceCategory>")
    parsed = parse_green_button(raw)
    assert parsed["rows"] == []
    assert "UsagePoint repeats a field" in parsed["readings"][0]["reason"]


# --- saying why, and bounding the parse ----------------------------------------------------

def test_nothing_imported_names_unlinked_blocks_when_that_is_the_reason():
    parsed = _parse(reading("01", hourly([1500]), link_block=False))
    reason = nothing_imported_reason(parsed)
    assert "unlinked_interval_blocks" in reason and reason.startswith("1 IntervalBlock")


def test_the_element_count_is_capped(monkeypatch):
    monkeypatch.setattr(safe_xml, "MAX_ELEMENTS", 50)
    with pytest.raises(GreenButtonError, match="more than 50 elements"):
        parse_green_button(feed(usage_point("UP1", [reading("01", hourly([1500] * 10))])))


def test_nesting_depth_is_capped():
    """Genuine ESPI is 7 deep. 20 MB of nested <a> was ~476 MB of tree before this."""
    raw = (b'<feed xmlns="http://www.w3.org/2005/Atom">' + b"<a>" * 40 + b"</a>" * 40
           + b"</feed>")
    with pytest.raises(GreenButtonError, match="nests elements more than 32 deep"):
        parse_green_button(raw)


def test_a_genuine_feed_is_within_both_caps():
    assert _rows(_parse(reading("01", hourly([1500])))) == {H00: (1.5, 0.0)}

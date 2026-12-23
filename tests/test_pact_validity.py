"""The instant arithmetic behind the PACT date filters (services/pact_validity.py).

tests/test_pact_date_filters.py pins, through both paths, which footprints the filters match.
These pin the reading underneath: the day count past the year 9999 `datetime` stops at, the
default period's 29 February, a fraction compared exactly at any precision, which stored
texts name an instant and which do not, and that a filter is never compared as text.
"""
from datetime import date

import pytest

from app.services import pact_validity as V


def _stored(start=None, end=None, ref_end="2027-01-01T00:00:00Z"):
    class Row:
        validity_period_start, validity_period_end, reference_period_end = start, end, ref_end
    return Row


def _at(text):
    return V.filter_instant("t", text)


def test_the_day_count_agrees_with_the_calendar_and_runs_past_9999():
    epoch = date(1970, 1, 1).toordinal()
    for d in (date(1, 1, 1), date(1600, 2, 29), date(1970, 1, 1), date(2000, 3, 1),
              date(2024, 2, 29), date(2100, 3, 1), date(9999, 12, 31)):
        assert V._days_from_civil(d.year, d.month, d.day) == d.toordinal() - epoch, d
    assert V._days_from_civil(10002, 12, 31) - V._days_from_civil(9999, 12, 31) == \
        3 * 365 + 1                                       # 10000 is a leap year


def test_a_reference_period_ending_in_9999_is_valid_into_10002_and_answers():
    row = _stored(ref_end="9999-12-31T00:00:00Z")
    assert V.valid_for(row, valid_on=_at("9999-12-31T12:00:00Z")) is True
    assert V.valid_for(row, valid_before=_at("9999-12-31T12:00:00Z")) is False


def test_29_february_is_valid_three_years_on_to_the_28th():
    row = _stored(ref_end="2024-02-29T00:00:00Z")
    assert V.validity_period(row)[1] == _at("2027-02-28T00:00:00Z")


def test_the_fraction_is_compared_exactly_at_any_precision():
    row = _stored(start="2027-01-01T00:00:00.1Z", end="2028-01-01T00:00:00Z")
    assert V.valid_for(row, valid_after=_at("2027-01-01T00:00:00.099999999999999999Z"))
    assert not V.valid_for(row, valid_after=_at("2027-01-01T00:00:00.100000000000000000Z"))
    assert V.valid_for(row, valid_on=_at("2027-01-01T00:00:00.1" + "0" * 5000 + "Z"))


@pytest.mark.parametrize("stored,instant", [
    ("2027-01-01T02:00:00+02:00", "2027-01-01T00:00:00Z"),
    ("2027-01-01T02:00:00+0200", "2027-01-01T00:00:00Z"),
    ("2027-01-01T02:00:00+02", "2027-01-01T00:00:00Z"),
    ("2026-12-31t22:30:00-01:30", "2027-01-01T00:00:00Z"),
    ("2027-01-01T00:00:00.000z", "2027-01-01T00:00:00Z"),
])
def test_a_stored_bound_is_read_whenever_its_text_names_an_instant(stored, instant):
    assert V.validity_period(_stored(start=stored))[0] == _at(instant)


@pytest.mark.parametrize("stored", ["2027-01-01T00:00:00", "2027-01-01", "", "soon", "5",
                                    "2027-13-01T00:00:00Z"])
def test_a_stored_bound_that_names_no_instant_is_undetermined_not_defaulted(stored):
    start, end = V.validity_period(_stored(start=stored))
    assert start is None and end == _at("2030-01-01T00:00:00Z")


def test_a_filter_that_was_not_read_as_an_instant_is_never_compared_as_text():
    with pytest.raises(TypeError):
        V.valid_for(_stored(), valid_on="2028-01-01T00:00:00Z")

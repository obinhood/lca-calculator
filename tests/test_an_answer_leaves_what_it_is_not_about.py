"""What the reader says of one removal leaves the others as they were, and each text that is
followed word for word leads to the right figure.

A guess from a record's fields was written down as if it had been said, and came back once it
was taken back; a copy voided on the text's own instruction counted as "there is none". Each
lost a filed removal without a word: 4 t for 8 t. Both databases.
"""
import re

import pytest

from tests.credit_register_util import message
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_record_says_which_filed_one_it_stands_for import answered, stands
from tests.test_a_restated_year_keeps_its_credits import year_of
from tests.test_a_restated_year_says_which_removals_it_lacks import VOID, warned
from tests.test_a_void_settles_what_it_was_about import third_of, told, told_to_void, void
from tests.test_activity_void_races import _client, live  # noqa: F401  (fixture, both databases)
from tests.test_an_answer_is_taken_back import back
from tests.test_pact_withdrawn_concurrency import before_first
from tests.test_removals_carried_to_a_restated_year import (LAND, burnt, carry, held, removal,
                                                            stated)
from tests.test_the_last_answer_counts import alike, says
from tests.test_the_year_that_every_text_leads_to import copies, filed, filed_with, plot


def taken_back(o, period, note, tie, of, source):
    """The answer to the call that a void prints for the `tie`, (record, the one it was said to
    be, its period)."""
    call = (f"POST /removals/carry?from_reporting_period_id={source}&reporting_period_id={period}"
            f"&stands_for={of}:{of}&instead=true")
    assert "ecord {} was said to be record {} of reporting period {}: the void leaves".format(
        *tie) in note and f"If it was wrong, take it back by {call}," in note, note
    return o.ok(answered(o, period, (of, of), source=source, instead=True))


# --- a guess beside an answer ------------------------------------------------------------------

@pytest.mark.parametrize("how", ["as it is recorded", "by the carry"])
def test_what_is_said_of_a_record_goes_before_what_its_fields_say(live, how):  # noqa: F811
    """4 t filed. The second year was filed with another, 5 t; that is 4 t too, so its fields
    say the first year's. The first year's is asked for still: 8 t."""
    o = alike(live, (4,))
    (four,), = o.records
    five = removal(o, o.second, 5)
    third = third_of(o)
    if how == "by the carry":
        now = removal(o, third, 4)
        assert "as well" not in o.ok(answered(o, third, (five, now), source=o.second))["note"]
    else:
        now = removal(o, third, 4, stands_for_record_id=five)
    assert stands(o, four, five, now) == [None, None, five]
    text = warned(o, o.run(third))
    assert f"period {o.p}, which is frozen and holds 1 removal of 4.0 t that" in text, text
    assert set(copies(o, third)) == {four}
    says(o, third, 8000)


def test_a_guess_that_was_taken_back_does_not_come_back(live):  # noqa: F811
    """5 t filed, and another alike in every field in the second year. 4 t is the first alone."""
    o = alike(live, (5,))
    (five,), = o.records
    since = removal(o, o.second, 5)
    third = third_of(o)
    four = removal(o, third, 4)
    assert f"record {since} of period {o.second} as well" in o.ok(
        answered(o, third, (five, four)))["note"]
    note = o.ok(answered(o, third, (five, four), instead=True))["note"]
    assert back(since, five) in note, note
    assert stands(o, since, four) == [since, five]
    assert set(copies(o, third, o.second)) == {since}
    says(o, third, 9000)


def test_one_joined_by_the_way_in_is_told_and_taken_back(live):  # noqa: F811
    """Both 5 t were recorded while the first year was open, so no note told of the guess."""
    o = year_of(live)
    o.second = o.period("FY25 second book")
    five, other = removal(o, o.p, 5), removal(o, o.second, 5)
    o.runs = [filed(o, o.p)]
    o.screen(o.second)
    third = third_of(o)
    out = o.ok(o.post("/removals", **{**LAND, "quantity_tco2e": 4, "reporting_period_id": third,
                                      "stands_for_record_id": five}))
    call = (f"POST /removals/carry?from_reporting_period_id={o.p}&reporting_period_id={third}"
            f"&stands_for={five}:{out['id']}&instead=true")
    assert f"record {other} of period {o.second} as well" in out["note"] and (
        f"say so by {call}," in out["note"]), out["note"]
    o.ok(answered(o, third, (five, out["id"]), instead=True))
    assert set(copies(o, third, o.second)) == {other}
    says(o, third, 9000)


# --- an answer taken back ----------------------------------------------------------------------

def test_an_answer_about_another_record_is_named_when_it_goes(live):  # noqa: F811
    """3 t less 1 t is 4 t in the second year and 5 t now; the other 3 t had its date put right.
    The 5 t is said to be that other one, and then to be the first alone."""
    o = year_of(live)
    a, b = removal(o, o.p, 3), removal(o, o.p, 3, as_of_date="2025-10-02")
    burnt(o, o.p, a, 1)
    o.runs = [filed(o, o.p)]
    o.second = o.period("FY25 restated")
    o.screen(o.second)
    a2, b2 = (removal(o, o.second, t, stands_for_record_id=r) for t, r in ((4, a), (3, b)))
    copies(o, o.second)
    third = third_of(o)
    now = removal(o, third, 5, stands_for_record_id=a2)
    o.ok(answered(o, third, (b2, now), source=o.second))
    note = o.ok(answered(o, third, (a2, now), source=o.second, instead=True))["note"]
    assert f"that record {b2} is record {b}" in note, note
    assert f"that record {a2} is record {a}" in note, note
    for pair in ((b, b2), (a, now)):
        told(o, message(answered(o, third, pair)))              # the copy of the first year's
        o.ok(answered(o, third, pair))
    copies(o, third, o.second)
    says(o, third, 8000, 1000)


def test_two_filed_records_can_be_said_to_be_one_in_one_call(live):  # noqa: F811
    """The year was filed with the 5 t and with the 4 t it should have been: both are 4.5 t."""
    o = filed_with(live, 5, 4, 2)
    five, four, two = o.records
    o.screen(o.second)
    now = removal(o, o.second, 4.5, **plot(0))
    out = o.ok(answered(o, o.second, (five, now), (four, now)))
    assert [c["filed_id"] for c in out["carried"]] == [two] and "as well" not in out["note"], out
    says(o, o.second, 6500)


# --- a void the text asked for -----------------------------------------------------------------

def test_the_same_figure_typed_in_again_is_not_voided_away(live):  # noqa: F811
    """4 t and 3 t filed; the second year typed the 4 t in again and left out the 3 t, which the
    4 t is said to be: the copy of the 4 t states what the filed years hold last, and stays."""
    o = alike(live, (4,), (3,))
    (four,), (three,) = o.records
    again = removal(o, o.second, 4)
    third = third_of(o)
    o.ok(answered(o, third, (three, again)))
    r = answered(o, third, (four, again), instead=True)
    if told_to_void(message(r) if r.status_code == 409 else ""):
        pytest.fail(message(r))
    o.ok(r)
    copies(o, third, o.second)
    says(o, third, 7000)


def test_the_other_way_round_leads_to_the_figure(live):  # noqa: F811
    """5 t filed, 4 t in the second year, which nobody said is that, and the third was carried
    from the first alone. The text is followed: the 4 t is copied."""
    o = filed_with(live, 5)
    five, = o.records
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    copies(o, third)
    o.runs.append(filed(o, third))
    fourth = o.period("FY25 restated a third time")
    o.screen(fourth)
    [copy] = copies(o, fourth, third).values()
    text = warned(o, o.run(fourth))
    found = re.search(rf"if instead record {four} is record {five} of period {o.p} put right, of "
                      rf"which record {copy} is a copy, void that copy first by POST /removals/"
                      rf"(\d+)/void, and send this without stands_for\)", text)
    assert found and int(found[1]) == copy, text
    void(o, copy)
    assert set(copies(o, fourth, o.second)) == {four}
    says(o, fourth, 4000)


def test_one_voided_that_never_was_the_removal_is_recorded_again(live):  # noqa: F811
    """3 t filed; the second year was filed with another, 4 t. That is 4.5 t, is said to be the
    3 t, and is voided: the note says how the 3 t is asked for again."""
    o = alike(live, (3,))
    (three,), = o.records
    other = removal(o, o.second, 4)
    third = third_of(o)
    wrong = removal(o, third, 4.5)
    o.ok(answered(o, third, (three, wrong)))
    note = void(o, wrong)["note"]
    out = taken_back(o, third, note, (wrong, three, o.p), three, o.p)
    assert [c["filed_id"] for c in out["carried"]] == [three] and out["stands_for"] == [], out
    o.ok(answered(o, third, (other, removal(o, third, 4.5)), source=o.second))
    says(o, third, 7500)


def test_a_void_names_what_was_said_of_the_filed_record(live):  # noqa: F811
    """The same, of the 4 t typed in as it was filed: the answer made the second year's 4 t the
    3 t, and the void of the one typed in leaves that so."""
    o = alike(live, (3,))
    (three,), = o.records
    other = removal(o, o.second, 4)
    third = third_of(o)
    wrong = removal(o, third, 4)
    assert "By their fields alone" not in o.ok(answered(o, third, (three, wrong)))["note"]
    note = void(o, wrong)["note"]
    removal(o, third, 4, as_of_date="2025-11-30")
    out = taken_back(o, third, note, (other, three, o.p), other, o.second)
    assert back(other, three) in out["note"], out
    assert set(copies(o, third)) == {three}
    void(o, out["carried"][0]["id"])                # the 4 t as filed, whose date is put right
    says(o, third, 7000)


def test_a_filed_record_said_to_be_another_does_not_take_it_along(live):  # noqa: F811
    """2 t less 1 t, and 4 t since that is said to be it and is none: the void of the copy says
    that the 2 t is none too, and names it."""
    o = filed_with(live, 2, lost=1)
    two, lost = o.records
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    [copy] = o.ok(answered(o, third, (two, four), source=o.second))["carried"]
    assert set(copies(o, third)) == {lost}
    note = void(o, copy["id"])["note"]
    out = taken_back(o, third, note, (four, two, o.p), four, o.second)
    void(o, out["carried"][0]["id"])
    assert set(copies(o, third)) == {two, lost}
    says(o, third, 2000, 1000)


def test_a_record_is_said_to_be_its_own_only_with_instead(live):  # noqa: F811
    o = filed_with(live, 5)
    five, = o.records
    o.screen(o.second)
    r = answered(o, o.second, (five, five))
    assert r.status_code == 409 and "is another record of" in message(r), r.text
    out = o.ok(answered(o, o.second, (five, five), instead=True))
    assert "Taken back" not in out["note"] and stands(o, five) == [None], out
    says(o, o.second, 5000)


def test_a_loss_goes_with_the_copy_it_was_not_recorded_of(live):  # noqa: F811
    """5 t less 1 t, and 4 t since. The loss is copied from the first year before the 4 t is,
    so it names the filed record: it goes with the copy of the 4 t, or 1 t is lost of nothing."""
    o = filed_with(live, 5, lost=1)
    five, _ = o.records
    removal(o, o.second, 4, stands_for_record_id=five, **plot(0))
    third = third_of(o)
    [loss] = o.ok(carry(o, third))["carried"]
    [copy] = o.ok(carry(o, third, o.second))["carried"]
    assert loss["reverses_record_id"] == five
    out = o.ok(o.post(f"/removals/{copy['id']}/void", VOID, with_reversals=True))
    assert out["voided_with_it"] == [loss["id"]], out
    assert held(o, third) == {}
    assert stated(o, o.run(third))[1:3] == (None, None)


def test_a_year_filed_since_keeps_the_last_word(live):  # noqa: F811
    """5 t filed, 4 t in the second year, and the 5 t copied into the third and the fourth. The
    4 t is said to be the 5 t: the fourth goes on as the third was filed, and is told so."""
    o = filed_with(live, 5)
    five, = o.records
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    since = copies(o, third)[five]
    o.runs.append(filed(o, third))
    fourth = o.period("FY25 restated a third time")
    o.screen(fourth)
    copy = copies(o, fourth, third)[since]
    note = o.ok(answered(o, fourth, (five, four)))["note"]
    assert (f"Record {copy} of the period stays and states 5.0 t, as record {since} of period "
            f"{third} does, which was filed after record {four}. If that is not what it should "
            f"be, void it (POST /removals/{copy}/void) and record it there as it is (POST "
            f"/removals).") in note, note
    says(o, fourth, 5000)
    told(o, note)
    removal(o, fourth, 4, **plot(1))
    says(o, fourth, 4000)


def test_what_was_voided_for_the_one_before_is_wanted_again(live):  # noqa: F811
    """The year held one removal twice, as 2 t less 0.5 t and as 3 t: it is 5 t. Another 2 t is
    said to be the 3 t, wrongly: the first 2 t, whose copy was voided for the 5 t, is wanted."""
    o = year_of(live)
    two, three = removal(o, o.p, 2, **plot(0)), removal(o, o.p, 3, **plot(1))
    lost = burnt(o, o.p, two, .5, **plot(0))
    o.runs = [filed(o, o.p)]
    o.second = o.period("FY25 restated")
    o.screen(o.second)
    there = copies(o, o.second)
    now = removal(o, o.second, 5, **plot(2))
    for was in (three, two):
        void(o, there[was])
        o.ok(answered(o, o.second, (was, now)))
    says(o, o.second, 5000, 500)
    other = removal(o, o.second, 2, **plot(3))
    out = o.ok(answered(o, o.second, (three, other), instead=True))
    assert {c["filed_id"] for c in out["carried"]} == {two, lost}, out


@pytest.mark.parametrize("first", ["the 4 t", "the 5 t"])
def test_one_that_is_its_own_can_be_said_to_be_another_since(live, first):  # noqa: F811
    """The second year's 5 t is not the first year's, alike in every field: it is its own. Then
    it is the 4 t beside it, whichever of the two was recorded first."""
    o = alike(live, (5,))
    (five,), = o.records
    four, since = ((removal(o, o.second, t) for t in (4, 5)) if first == "the 4 t" else
                   reversed([removal(o, o.second, t) for t in (5, 4)]))
    third = third_of(o)
    o.ok(answered(o, third, (since, since), instead=True))
    assert stands(o, since) == [since]
    pair = (since, four) if first == "the 4 t" else (four, since)
    out = o.ok(answered(o, third, pair, source=o.second))
    assert stands(o, *pair) == ([since, since] if first == "the 4 t" else [None, four])
    assert [c["filed_id"] for c in out["carried"]] == [pair[1]], out
    says(o, third, 9000 if first == "the 4 t" else 10000)


def test_the_other_way_round_asks_for_no_void_of_the_same_figure(live):  # noqa: F811
    """The second year's 5 t was said to be its own, and is the first year's after all."""
    o = alike(live, (5,))
    (five,), = o.records
    since = removal(o, o.second, 5)
    third = third_of(o)
    [copy] = o.ok(answered(o, third, (since, since), instead=True))["carried"]
    text = warned(o, o.run(third))
    assert (f"if instead record {since} is record {five} of period {o.p} put right, of which "
            f"record {copy['id']} is a copy, send &stands_for={five}:{since})") in text, text
    o.ok(answered(o, third, (five, since), source=o.p))
    says(o, third, 5000)


def test_no_text_names_a_filed_record_that_was_voided(live):  # noqa: F811
    """4 t filed; the second year's 5 t was voided there, and the third holds another 3 t. A 5 t
    in the fourth year states what was voided, and is a copy of nothing."""
    o = alike(live, (4,))
    (four,), = o.records
    gone = removal(o, o.second, 5, stands_for_record_id=four)
    void(o, gone)
    third = third_of(o)
    removal(o, third, 3)
    o.runs.append(filed(o, third))
    fourth = o.period("FY25 restated a third time")
    o.screen(fourth)
    removal(o, fourth, 5)
    text = warned(o, o.run(fourth))
    assert "3.0 t that" in text and "if instead" not in text and str(gone) not in re.findall(
        r"record (\d+)", text), text


def test_a_copy_is_no_answer_that_a_void_leaves(live):  # noqa: F811
    o = filed_with(live, 5)
    copies(o, o.second)
    third = third_of(o)
    [copy] = copies(o, third, o.second).values()
    assert "was said to be" not in void(o, copy)["note"]


def test_a_loss_stays_with_the_other_copy_of_its_removal(live):  # noqa: F811
    """Two restatements are open, and the first holds the 5 t less 1 t and the 4 t. In the other
    the 4 t is said to be the 5 t: voiding the 4 t in the first leaves the 5 t less 1 t."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    copies(o, third)
    [copy] = copies(o, third, o.second).values()
    beside = o.period("FY25 restated beside")
    o.screen(beside)
    o.ok(answered(o, beside, (five, four)))
    out = o.ok(o.post(f"/removals/{copy}/void", VOID))
    assert out["voided_with_it"] == [], out
    assert sorted(r["quantity_tco2e"] for r in held(o, third).values()) == [1, 5]


# --- a void beside another call ----------------------------------------------------------------

def test_a_loss_recorded_as_its_removal_is_voided_goes_with_it(live):  # noqa: F811
    o = filed_with(live, 5)
    five, = o.records
    o.screen(o.second)
    copy = copies(o, o.second)[five]
    body = {**LAND, **plot(0), "record_kind": "reversal", "reverses_record_id": copy,
            "quantity_tco2e": 1, "reporting_period_id": o.second}
    with before_first(live.engine, "UPDATE REMOVAL_RECORDS SET", lambda: _client().post(
            "/removals", headers=o.h, params=body)) as fired:
        out = o.ok(o.post(f"/removals/{copy}/void", VOID, with_reversals=True))
    assert fired[0].status_code == 200, fired[0].text
    assert out["voided_with_it"] == [fired[0].json()["id"]] and held(o, o.second) == {}


def test_a_loss_voided_as_its_removal_is_voided_is_no_trouble(live):  # noqa: F811
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    with before_first(live.engine, "UPDATE REMOVAL_RECORDS SET", lambda: _client().post(
            f"/removals/{there[lost]}/void", headers=o.h, json=VOID)) as fired:
        out = o.ok(o.post(f"/removals/{there[five]}/void", VOID, with_reversals=True))
    assert fired[0].status_code == 200 and out["voided_with_it"] == [], out
    assert held(o, o.second) == {}


def test_a_loss_is_not_recorded_of_one_voided_meanwhile(live):  # noqa: F811
    """The void lands between the check of the record named and the write."""
    o = filed_with(live, 5)
    five, = o.records
    o.screen(o.second)
    copy = copies(o, o.second)[five]
    with before_first(live.engine, "INSERT INTO REMOVAL_RECORDS", lambda: _client().post(
            f"/removals/{copy}/void", headers=o.h, json=VOID)) as fired:
        r = o.post("/removals", **{**LAND, **plot(0), "record_kind": "reversal",
                                   "reverses_record_id": copy, "quantity_tco2e": 1,
                                   "reporting_period_id": o.second})
    assert fired[0].status_code == 200, fired[0].text
    assert r.status_code == 409 and "was voided at 20" in message(r), r.text
    assert held(o, o.second) == {}

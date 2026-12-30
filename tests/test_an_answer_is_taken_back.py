"""An answer about a restated removal that was wrong is taken back by `instead`, with what
followed from it in every year.

One answer used to replace the one before without a word, and where both were right the first
year's loss was gone: 4 t for 3.5 t. Added without a word instead, a wrong first answer lost a
removal: 10 t for 15 t. The reader is told what an answer joins, and says which it is.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh is 18.316 t. Both databases.
"""
import re

import pytest

from tests.credit_register_util import message
from tests.refusal_cases_util import names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_record_says_which_filed_one_it_stands_for import answered, stands
from tests.test_a_restated_year_says_which_removals_it_lacks import warned
from tests.test_a_void_settles_what_it_was_about import third_of, told, told_to_void, void
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_removals_carried_to_a_restated_year import (LAND, burnt, carry, held, removal,
                                                            stated)
from tests.test_the_last_answer_counts import alike, says
from tests.test_the_year_that_every_text_leads_to import copies, figures, filed, filed_with, plot


def as_well(here, last, *others):
    """The sentence on what an answer joins, of (record, period) each."""
    return (f"Record {here} is " + " and ".join(f"record {i} of period {p}" for i, p in others)
            + f" as well, so {'that' if len(others) == 1 else 'those'} and record {last[0]} of "
              f"period {last[1]} are one removal from now on. If record {here} is only the last "
              f"of these, send this again with &instead=true, which takes back what was said of "
              f"it before; if it is only another of them, with that one's id in place of "
              f"{last[0]} too.")


def back(record, *was):
    """The sentence on what is taken back: that `record` is each of `was`."""
    return "Taken back: " + ", ".join(f"that record {record} is record {i}" for i in was)


def test_what_followed_from_it_is_taken_back_in_every_year(live):  # noqa: F811
    """3 t less 1 t and 4 t less 0.5 t, filed twice. 3.5 t is the 4 t put right, and is said to
    be the 3 t: the 1 t is copied as a loss of it, and the first year's two are one."""
    o = alike(live, (3, 1), (4, .5))
    (three, one), (four, half) = o.records
    there = copies(o, o.second)
    third = third_of(o)
    now = removal(o, third, 3.5)
    was = [stated(o, r) for r in o.runs]
    out = o.ok(answered(o, third, (there[three], now), source=o.second))
    [wrong] = [c["id"] for c in out["carried"] if c["filed_id"] == there[one]]
    assert "as well" not in out["note"], out["note"]
    r = answered(o, third, (there[four], now), source=o.second)
    assert r.status_code == 409 and "instead" not in message(r), r.text      # a copy: void it
    told(o, message(r))
    out = o.ok(answered(o, third, (there[four], now), source=o.second))
    assert as_well(now, (there[four], o.second), (three, o.p)) in out["note"], out["note"]
    says(o, third, 3500, 1500)

    out = o.ok(answered(o, third, (there[four], now), source=o.second, instead=True))
    assert {c["filed_id"] for c in out["carried"]} == {there[three], there[one]}
    assert (f"Voided, as copied of another removal's record: record {wrong}. What that was lost "
            f"of is asked for again where it is lacking.") in out["note"], out["note"]
    # The answer about the year's own record was kept on the first year's.
    assert back(three, four) in out["note"], out["note"]
    new = {c["filed_id"]: c for c in out["carried"]}
    assert new[there[one]]["reverses_record_id"] == new[there[three]]["id"]
    assert stands(o, three, four, there[three], there[four], now) == [None, None, three, four,
                                                                      there[four]]
    says(o, third, 6500, 1500)
    ledger = {r["id"]: r for r in o.ok(o.get("/removals", limit=200))["items"]}
    assert ledger[wrong]["void_reason"].startswith("copied as a reversal of another removal's")
    assert [stated(o, r) for r in o.runs] == was


def test_one_taken_for_another_when_it_was_filed_is_named(live):  # noqa: F811
    """The second year was filed with 5 t alone, the first of two by its fields. The third
    year's 4.5 t is said to be that, and then the other: so all three are one."""
    o = filed_with(live, 5, 4)
    first, other = o.records
    since = removal(o, o.second, 5, **plot(0))
    third = third_of(o)
    now = removal(o, third, 4.5, **plot(0))
    copies(o, third, stands_for=f"{first}:{now}")
    told(o, message(answered(o, third, (other, now))))
    note = o.ok(answered(o, third, (other, now)))["note"]
    assert as_well(now, (other, o.p), (first, o.p), (since, o.second)) in note, note
    out = o.ok(answered(o, third, (other, now), instead=True))
    assert stands(o, now) == [other] and out["carried"] == []
    assert not re.search(rf"Taken back[^.]*\b{since}\b", out["note"]), out["note"]
    text = warned(o, o.run(third))
    assert f"period {o.second}, which is frozen and holds 1 removal of 5.0 t that" in text, text
    assert set(copies(o, third, o.second)) == {since}
    says(o, third, 9500)


def test_the_record_in_its_place_is_told_to_be_another(live):  # noqa: F811
    """4 t is said to be the filed 5 t, and is the 2 t; the 5 t is 4.5 t, sent as that."""
    o = filed_with(live, 5, 2)
    five, two = o.records
    o.screen(o.second)
    four = removal(o, o.second, 4, stands_for_record_id=five, **plot(0))
    body = {**LAND, **plot(1), "quantity_tco2e": 4.5, "reporting_period_id": o.second}
    r = o.post("/removals", stands_for_record_id=five, **body)
    said = message(r)
    names_only_routes(said)
    call = (f"POST /removals/carry?from_reporting_period_id={o.p}&reporting_period_id={o.second}"
            f"&stands_for={five}:<its id>&instead=true")
    assert r.status_code == 409 and said == (
        f"removal record {four} of reporting period {o.second} stands for record {five} already: "
        f"one does. If it is the wrong one of the two, void it (POST /removals/{four}/void) and "
        f"send this again; if it is another removal, record this one without "
        f"stands_for_record_id and say which it is by {call}. Nothing was changed"), said
    new = o.ok(o.post("/removals", **body))["id"]
    out = o.ok(answered(o, o.second, (five, new), instead=True))
    assert [c["filed_id"] for c in out["carried"]] == [two]
    assert (f"{back(four, five)}. Each is a removal of its own until it is said which it is."
            ) in out["note"], out["note"]
    assert stands(o, four, new) == [None, five]
    void(o, out["carried"][0]["id"])
    assert o.ok(answered(o, o.second, (two, four)))["carried"] == []
    says(o, o.second, 8500)


def test_one_taken_for_it_by_its_fields_is_told_to_be_another(live):  # noqa: F811
    """A new 5 t, alike the filed 5 t, beside the 4 t that the filed one is."""
    o = alike(live, (5,))
    (five,), = o.records
    new, four = removal(o, o.second, 5), removal(o, o.second, 4)
    text = message(answered(o, o.second, (five, four)))
    assert (f"removal record {new} of reporting period {o.second} states what record {five} does, "
            f"and is taken for it: one does. If it is the wrong one of the two, void it (POST "
            f"/removals/{new}/void) and send this again; if it is another removal, send this "
            f"again with &instead=true, which takes back what was said of it") in text, text
    out = o.ok(answered(o, o.second, (five, four), instead=True))
    assert out["carried"] == [] and back(new, five) in out["note"], out
    says(o, o.second, 9000)


def test_the_one_said_for_it_in_the_year_filed_since_is_another(live):  # noqa: F811
    """The second year was filed with 4 t, said to be the first's 5 t, and with 3 t: that is."""
    o = filed_with(live, 5)
    five, = o.records
    four = removal(o, o.second, 4, stands_for_record_id=five, **plot(0))
    three = removal(o, o.second, 3, **plot(1))
    third = third_of(o)
    note = o.ok(answered(o, third, (five, three)))["note"]
    assert as_well(three, (five, o.p), (four, o.second)) in note, note
    note = o.ok(answered(o, third, (five, three), instead=True))["note"]
    assert back(four, five) in note, note
    assert set(copies(o, third, o.second)) == {four, three}
    says(o, third, 7000)


def test_what_a_filed_year_held_twice_is_asked_for_by_each_record(live):  # noqa: F811
    """The second year was filed with the 5 t typed in again and with the 4 t that it is: said
    of the first year's record, it is still to be said of the one taken for that."""
    o = alike(live, (5,))
    (five,), = o.records
    typed, four = removal(o, o.second, 5), removal(o, o.second, 4)
    third = third_of(o)
    o.ok(answered(o, third, (five, four)))
    text = warned(o, o.run(third))
    assert f"holds 2 removals of 9.0 t that period {third} does not" in text, text
    out = o.ok(answered(o, third, (typed, four), source=o.second))
    assert [c["filed_id"] for c in out["carried"]] == [four], out
    says(o, third, 4000)


def test_it_takes_an_answer_to_take_one_back(live):  # noqa: F811
    o = filed_with(live, 5)
    five, = o.records
    o.screen(o.second)
    r = answered(o, o.second, instead=True)
    assert r.status_code == 400, r.text
    assert message(r) == ("instead takes back what was said of the records that stands_for "
                          "names, and none was sent. Nothing was changed")
    assert held(o, o.second) == {}


def test_what_was_voided_for_a_wrong_answer_is_wanted_again(live):  # noqa: F811
    """Both were copied. 4 t is said to be the 2 t, whose copy is voided for it, and is the 5 t."""
    o = filed_with(live, 5, 2)
    five, two = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    four = removal(o, o.second, 4, **plot(0))
    for was in (two, five):
        void(o, there[was])
        o.ok(answered(o, o.second, (was, four)))
    out = o.ok(answered(o, o.second, (five, four), instead=True))
    assert [c["filed_id"] for c in out["carried"]] == [two], out
    says(o, o.second, 6000)


def test_what_a_year_before_had_voided_stays_none(live):  # noqa: F811
    """The second year found the 5 t to be none. The third year's 4 t is said to be that, and is
    the 2 t: nothing asks for the 5 t."""
    o = filed_with(live, 5, 2)
    five, two = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    void(o, there[five])
    third = third_of(o)
    four = removal(o, third, 4, stands_for_record_id=five, **plot(0))
    assert "as well" in o.ok(answered(o, third, (there[two], four), source=o.second))["note"]
    out = o.ok(answered(o, third, (there[two], four), source=o.second, instead=True))
    assert out["carried"] == []
    says(o, third, 4000)


def test_the_first_answer_can_take_the_others_place(live):  # noqa: F811
    """`instead` at once, of a filed year's record whose place another holds in its own year."""
    o = filed_with(live, 5)
    five, = o.records
    four = removal(o, o.second, 4, stands_for_record_id=five, **plot(0))
    three = removal(o, o.second, 3, **plot(1))
    third = third_of(o)
    note = o.ok(answered(o, third, (five, three), instead=True))["note"]
    assert back(four, five) in note and "as well" not in note, note
    assert stands(o, four, three) == [None, five]
    assert set(copies(o, third, o.second)) == {four, three}
    says(o, third, 7000)


def test_one_typed_in_now_gives_its_place_to_a_filed_one(live):  # noqa: F811
    """The third year's 6 t is said to be the 5 t, which is the second year's 4 t."""
    o = filed_with(live, 5)
    five, = o.records
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    assert set(copies(o, third, o.second)) == {four}
    six = removal(o, third, 6, stands_for_record_id=five, **plot(2))
    [copy] = [i for i, r in held(o, third).items() if r["quantity_tco2e"] == 4]
    text = message(answered(o, third, (five, four)))
    assert (f"removal record {six} of reporting period {third} stands for record {five} already, "
            f"and record {copy} for record {four}: one does. If it is the wrong one of the two, "
            f"void it (POST /removals/{six}/void), or if record {copy} is, that (POST /removals/"
            f"{copy}/void), and send this again; if it is another removal, send this again with "
            f"&instead=true") in text, text
    out = o.ok(answered(o, third, (five, four), instead=True))
    assert back(six, five) in out["note"], out["note"]
    assert stands(o, four, six) == [five, None] and out["carried"] == []
    says(o, third, 10000)


@pytest.mark.parametrize("named", ["the copy", "the filed one"])
def test_an_answer_about_other_records_is_left(live, named):  # noqa: F811
    """The first year was filed with 5 t and the 6 t it should have been, and the second with
    that and a 4 t that puts it right: `instead` of the 4 t leaves the word on the first two."""
    o = filed_with(live, 5, 6)
    five, six = o.records
    o.screen(o.second)
    there = o.ok(answered(o, o.second, (five, six)))["carried"]
    assert [c["filed_id"] for c in there] == [six]
    four = removal(o, o.second, 4, **plot(2))
    third = third_of(o)
    was = there[0]["id"] if named == "the copy" else six
    out = o.ok(answered(o, third, (was, four), source=o.second, instead=True))
    assert stands(o, six) == [five] and "Taken back" not in out["note"], out
    assert [c["filed_id"] for c in out["carried"]] == [four]
    says(o, third, 4000)


def test_only_what_nobody_said_is_named(live):  # noqa: F811
    """The second year's 5 t was taken for the first's by its fields, so it is named; a record of
    the year restated is not, as that was said of it."""
    o = alike(live, (5,))
    (five,), = o.records
    since = removal(o, o.second, 5)
    third = third_of(o)
    four = removal(o, third, 4)
    note = o.ok(answered(o, third, (five, four)))["note"]
    assert as_well(four, (five, o.p), (since, o.second)) in note, note
    says(o, third, 4000)


def test_the_filed_one_said_to_be_another_takes_the_new_one_along(live):  # noqa: F811
    o = filed_with(live, 5)
    five, = o.records
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    three = removal(o, third, 3, stands_for_record_id=four, **plot(2))
    note = o.ok(answered(o, third, (five, four)))["note"]
    assert "as well" not in note, note
    assert stands(o, four, three) == [five, four]
    says(o, third, 3000)


def test_which_of_two_of_one_year_counts_is_the_last_word(live):  # noqa: F811
    """5 t and 4 t of the second year are one removal. It is 5 t, and then 4 t."""
    o = filed_with(live, 2)
    five, four = (removal(o, o.second, t, **plot(1)) for t in (5, 4))
    third = third_of(o)
    out = o.ok(answered(o, third, (four, five), source=o.second))
    [copy] = [c["id"] for c in out["carried"]]
    assert out["carried"][0]["filed_id"] == five
    text = message(answered(o, third, (five, four), source=o.second))
    assert told_to_void(text) == [(copy, False)], text
    told(o, text)
    out = o.ok(answered(o, third, (five, four), source=o.second))
    assert [c["filed_id"] for c in out["carried"]] == [four]
    assert stands(o, five, four) == [None, five]
    copies(o, third)
    says(o, third, 6000)


def test_a_year_filed_since_with_the_other_keeps_it(live):  # noqa: F811
    """As above, but the third year was filed with the 5 t: that is the last word on it, and no
    call says to void its copy in the fourth, where nothing would take its place."""
    o = filed_with(live, 2)
    five, four = (removal(o, o.second, t, **plot(1)) for t in (5, 4))
    third = third_of(o)
    o.ok(answered(o, third, (four, five), source=o.second))
    copies(o, third)
    o.runs.append(filed(o, third))
    fourth = o.period("FY25 restated a third time")
    o.screen(fourth)
    copies(o, fourth, third)
    out = o.ok(answered(o, fourth, (five, four), source=o.second))
    assert out["carried"] == []
    says(o, fourth, 7000)


def test_a_year_carried_before_the_last_was_filed_is_told(live):  # noqa: F811
    """5 t less 1 t, 2 t and 3 t were carried to the third year while the second was open too,
    and that is filed since with the 5 t as 4 t, and with the 2 t found to be none."""
    o = alike(live, (5, 1), (2,), (3,))
    (five, one), (two,), (three,) = o.records
    third = o.period("FY25 restated again")
    o.screen(third)
    out = o.ok(carry(o, third))
    assert out["note"].endswith(
        f" Period {o.second}, over the same dates, is open too. If one is frozen before this "
        f"one, what it puts right or voids stays here as it was copied: void that copy, with its "
        f"reversals (POST /removals/{{id}}/void?with_reversals=true), and carry over the removals "
        f"of that period."), out["note"]
    names_only_routes(out["note"])
    assert o.ok(carry(o, third))["note"] == "Nothing was left to carry."
    there = {c["filed_id"]: c["id"] for c in out["carried"]}
    four = removal(o, o.second, 4, stands_for_record_id=five)
    void(o, copies(o, o.second)[two])
    o.runs.append(filed(o, o.second))
    text = message(answered(o, third, (five, four)))
    assert (f"record {there[five]} of reporting period {third} is a copy of record {five}, and "
            f"counts there") in text, text
    for was in (five, two):
        void(o, there[was])
    out = o.ok(carry(o, third, o.second))
    assert sorted(c["quantity_tco2e"] for c in out["carried"]) == [1, 4], out
    assert "open too" not in out["note"], out["note"]
    says(o, third, 7000, 1000)


def test_an_answer_that_changes_nothing_voids_nothing(live):  # noqa: F811
    """The second year's 5 t states what the filed one does, and so does the copy of that."""
    o = filed_with(live, 5)
    five, = o.records
    third = o.period("FY25 restated again")
    o.screen(third)
    copies(o, third)
    again = removal(o, o.second, 5, **plot(0))
    o.runs.append(filed(o, o.second))
    assert o.ok(answered(o, third, (five, again)))["carried"] == []
    says(o, third, 5000)


# --- a loss copied as one of another removal -----------------------------------------------------

def loss_of_another(live):  # noqa: F811
    """3 t less 1 t and 4 t. The second year was filed with 3.5 t said to be the 3 t, so with the
    1 t as a loss of it; it is the 4 t, as the third year says."""
    o = alike(live, (3, 1), (4,))
    (three, one), (four,) = o.records
    now = removal(o, o.second, 3.5, stands_for_record_id=three)
    there = copies(o, o.second)
    void(o, there[four])
    o.records = three, one, four, now, there[one]
    o.third = third_of(o)
    out = o.ok(answered(o, o.third, (four, now), instead=True))
    assert [c["filed_id"] for c in out["carried"]] == [three], out
    out = o.ok(carry(o, o.third, o.second))
    assert {c["filed_id"] for c in out["carried"]} == {now, there[one]}
    o.there = {c["filed_id"]: c for c in out["carried"]}
    [o.three] = [i for i, r in held(o, o.third).items() if r["quantity_tco2e"] == 3]
    assert o.there[there[one]]["reverses_record_id"] == o.three
    says(o, o.third, 6500, 1000)
    return o


def test_it_stays_wanted_where_that_other_is_none(live):  # noqa: F811
    o = loss_of_another(live)
    *_, now, one = o.records
    void(o, o.three)
    void(o, o.there[now]["id"])
    three = removal(o, o.third, 3.2)
    o.ok(answered(o, o.third, (o.records[0], three)))
    assert set(copies(o, o.third, o.second)) == {one}
    says(o, o.third, 3200, 1000)


def test_voided_by_itself_it_was_never_lost(live):  # noqa: F811
    o = loss_of_another(live)
    void(o, o.there[o.records[-1]]["id"])
    says(o, o.third, 6500)
    assert copies(o, o.third, o.second) == {}


def test_a_copy_voided_since_its_year_was_filed_says_nothing_either(live):  # noqa: F811
    """The second year was filed with 5 t, 2 t and 4 t. The 4 t is said to be the 5 t, whose copy
    is voided there for it, and is the 2 t."""
    o = filed_with(live, 5, 2)
    five, two = o.records
    there = copies(o, o.second)
    four = removal(o, o.second, 4, **plot(2))
    third = third_of(o)
    void(o, there[five])
    o.ok(answered(o, third, (five, four)))
    out = o.ok(answered(o, third, (there[two], four), source=o.second, instead=True))
    assert [c["filed_id"] for c in out["carried"]] == [four], out
    assert set(copies(o, third)) == {five}
    says(o, third, 9000)


def test_the_last_of_two_voids_is_the_one_listed(live):  # noqa: F811
    o = filed_with(live, 5)
    five, = o.records
    o.screen(o.second)
    void(o, copies(o, o.second)[five])
    again = removal(o, o.second, 5, stands_for_record_id=five, **plot(0))
    void(o, again)
    out = o.ok(carry(o, o.second))
    assert out["voided_there"] == [{"filed_id": five, "voided_id": again}] and not out["carried"]


# --- what the texts name --------------------------------------------------------------------------

def test_a_reversal_voided_already_is_in_no_call(live):  # noqa: F811
    """5 t less 1 t, less 0.5 t of the year after, both voided: nothing goes with the 5 t."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    after = o.period("FY26", "2026-01-01", "2026-12-31")
    since = burnt(o, after, there[five], .5, **{**plot(0), "as_of_date": "2026-03-01"})
    void(o, since)
    void(o, there[lost])
    four = removal(o, o.second, 4, **plot(0))
    text = message(answered(o, o.second, (five, four)))
    assert told_to_void(text) == [(there[five], False)], text
    told(o, text)
    assert o.ok(answered(o, o.second, (five, four)))["carried"] == []
    says(o, o.second, 4000)


def test_more_lost_than_was_removed_counts_what_is_live(live):  # noqa: F811
    """0.1 t and 0.2 t of 0.3 t are all of it, in binary a little more, and so they are beside
    0.25 t that was voided."""
    o = alike(live, (5, .1, .2))
    (five, *_), = o.records
    now = removal(o, o.second, .3)
    void(o, burnt(o, o.second, now, .25))
    out = o.ok(answered(o, o.second, (five, now)))
    assert len(out["carried"]) == 2 and "than was removed" not in out["note"], out["note"]


def test_the_copy_named_is_of_the_record_first_filed(live):  # noqa: F811
    o = filed_with(live, 5)
    five, = o.records
    o.screen(o.second)
    there = copies(o, o.second)[five]
    four = removal(o, o.second, 4, **plot(1))
    third = third_of(o)
    copy = copies(o, third, o.second)[there]
    text = message(answered(o, third, (five, four)))
    assert f"record {copy} of reporting period {third} is a copy of record {five}, and" in text


def test_the_copy_of_more_than_one_older_record_is_named(live):  # noqa: F811
    """The first year was carried before the second, which had been filed without it and with
    two put right: each copy is named with the record it is of."""
    o = filed_with(live, 5, 6)
    five, six = o.records
    four, seven = (removal(o, o.second, t, **plot(n)) for n, t in enumerate((4, 7)))
    third = third_of(o)
    there = copies(o, third)
    text = warned(o, o.run(third))
    assert (f"; if instead one of its records puts right what one of these is only a copy of, "
            f"record {there[five]} of record {five}, {there[six]} of record {six}, void that copy "
            f"first, with its reversals, by POST /removals/{{id}}/void?with_reversals=true, and "
            f"send &stands_for=<the copied record's id>:<its id>)") in text, text
    for was, now in ((five, four), (six, seven)):
        void(o, there[was])
        o.ok(answered(o, third, (was, now)))
    copies(o, third, o.second)
    assert stated(o, o.run(third)) == figures(18316, 11000)
    says(o, third, 11000)

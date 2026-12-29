"""A voided record says "no such removal" only of what it was voided for.

A year that restates another has its removals by copies and by what was typed in, and a wrong
one of either is voided. Every void was read as "the removal is none, and nor is a reversal of
it". Measured on 9064a626, each text obeyed word for word: 4 t less 1 t re-emitted came to 4 t
where the 5 t it puts right had been copied and voided, and again in the year after; a 2 t
removal was lost to a wrong answer taken back; and 5 t and the 4 t that puts it right counted
as 9 t, with no answer the API took. Nothing was said in any of them, and each statement was
ready.

A filed year frozen after the one opened to restate it sent its reader to a run without its
5 t or its credits, as 59c95f48 does.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh is 18.316 t, with a late bill of 20,000 21.9792 t. Both
databases.
"""
import datetime as dt
import re

import pytest

from app.services import calc
from tests.credit_register_util import message
from tests.refusal_cases_util import compute, names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_record_says_which_filed_one_it_stands_for import answered, stands
from tests.test_a_restated_year_keeps_its_credits import claim, freeze, retired, year_of
from tests.test_a_restated_year_says_which_removals_it_lacks import VOID, warned
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_removals_carried_to_a_restated_year import (LATE, burnt, carry, removal, stale,
                                                            stated)
from tests.test_the_year_that_every_text_leads_to import (copies, figures, filed, filed_with,
                                                          plot, voided)


def told_to_void(text):
    """[(the record, whether with its reversals)] of the voids that the text names, in order."""
    return [(int(i), bool(along)) for i, along in re.findall(
        r"POST /removals/(\d+)/void(\?with_reversals=true)?", text)]


def void(o, i, along=True):
    """The answer to a void, `along` with its reversals."""
    return o.ok(o.post(f"/removals/{i}/void", VOID, with_reversals=along))


def told(o, text):
    for i, along in told_to_void(text):
        void(o, i, along)


def third_of(o):
    o.runs.append(filed(o, o.second))
    third = o.period("FY25 restated again")
    o.screen(third)
    return third


# --- a reversal beside a removal that was voided ----------------------------------------------

@pytest.mark.parametrize("lost", [1, None], ids=["filed with it", "lost in the second year"])
def test_a_reversal_the_last_filed_year_counted_is_wanted_in_the_next(live, lost):  # noqa: F811
    """4 t less 1 t as filed the second time, the 1 t recorded as of the first year's 5 t."""
    o = filed_with(live, 5, lost=lost)
    o.screen(o.second)
    voided(o, *reversed(copies(o, o.second).values()))
    removal(o, o.second, 4, **plot(0))
    one = burnt(o, o.second, o.records[0], 1, **plot(0))
    third = third_of(o)
    assert stated(o, o.runs[-1]) == figures(18316, 4000, 1000)
    text = warned(o, o.run(third))
    assert "holds 1 removal of 4.0 t and 1 reversal of 1.0 t that period" in text, text
    assert one in copies(o, third, o.second)
    run = o.run(third)
    assert stated(o, run) == figures(18316, 4000, 1000) and warned(o, run) is None


@pytest.mark.parametrize("by", ["its copy", "itself, recorded as it"])
def test_one_whose_removal_was_voided_later_is_not(live, by):  # noqa: F811
    """The 5 t is none, the second year says; the 1 t of it the first year lost has nothing
    left to re-emit."""
    o = filed_with(live, 5, 2, lost=1)
    five, two, lost = o.records
    o.screen(o.second)
    if by == "its copy":
        there = copies(o, o.second)
        voided(o, there[lost], there[five])
    else:
        voided(o, removal(o, o.second, 5, stands_for_record_id=five, **plot(0)))
        there = copies(o, o.second)
        assert set(there) == {two}
    third = third_of(o)
    assert set(copies(o, third, o.second)) == {there[two]}
    assert copies(o, third) == {}
    run = o.run(third)
    assert stated(o, run) == figures(18316, 2000) and warned(o, run) is None


# --- a copy voided because another record is the removal -----------------------------------------

@pytest.mark.parametrize("told_by", ["the carry", "the refusal", "the void"])
def test_a_copy_beside_what_puts_it_right_is_replaced_with_its_reversal(live, told_by):  # noqa: F811
    """4 t typed in, then the carry without the answer: 5 t and 1 t of it beside the 4 t. Each
    text that says how to take the copy out leads to 4 t less 1 t."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    four = removal(o, o.second, 4, **plot(0))
    out = o.ok(carry(o, o.second))
    there = {c["filed_id"]: c["id"] for c in out["carried"]}
    if told_by == "the refusal":
        r = answered(o, o.second, (five, four))
        assert r.status_code == 409 and told_to_void(message(r)) == [(there[five], True)]
        assert message(r).endswith("and send this again. Nothing was changed"), r.text
    else:
        assert ("void the copy with its reversals (POST /removals/{id}/void?with_reversals=true, "
                "by its id in this answer), and send this again with &stands_for=<the copy's "
                "filed_id>:<the other's id>") in out["note"], out["note"]
    gone = void(o, there[five])
    said = gone["note"]
    assert gone["voided_with_it"] == [there[lost]] and "Reversal record" not in said, said
    if told_by == "the void":
        names_only_routes(said)
        assert (f"It stood for record {five} of reporting period {o.p}, which is frozen: this "
                f"period is asked for neither that nor a reversal of it any more. If another "
                f"record, of this period or of one filed since, is that removal put right, say "
                f"so (POST /removals/carry?from_reporting_period_id={o.p}&reporting_period_id="
                f"{o.second}&stands_for={five}:<its id>): what was lost of it is then carried "
                f"again too.") in said, said
    again = o.ok(answered(o, o.second, (five, four)))
    (copy,) = again["carried"]
    assert (copy["filed_id"], copy["reverses_record_id"]) == (lost, four)
    run = o.run(o.second)
    assert stated(o, run) == figures(18316, 4000, 1000) and warned(o, run) is None
    # And so in the year after.
    third = third_of(o)
    copies(o, third, o.second)
    assert stated(o, o.run(third)) == figures(18316, 4000, 1000)


def test_a_reversal_voided_for_itself_stays_voided(live):  # noqa: F811
    """The 1 t was never lost, whichever record the removal is: the 5 t is found to be 4 t
    after, and what was voided by itself does not come back with it."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    said = o.ok(o.post(f"/removals/{there[lost]}/void", VOID))["note"]
    assert (f"It stood for record {lost} of reporting period {o.p}, which is frozen: this "
            f"period is asked for it no more.") in said, said
    out = o.ok(carry(o, o.second))
    assert (out["carried"], [v["filed_id"] for v in out["voided_there"]]) == ([], [lost])
    said = void(o, there[five])["note"]
    four = removal(o, o.second, 4, **plot(0))
    out = o.ok(answered(o, o.second, (five, four)))
    assert (out["carried"], [v["filed_id"] for v in out["voided_there"]]) == ([], [lost])
    assert "if one is real after all, record it again (POST /removals)" in out["note"]
    run = o.run(o.second)
    assert stated(o, run) == figures(18316, 4000) and warned(o, run) is None


@pytest.mark.parametrize("again", ["with the right answer", "with none"])
def test_a_wrong_answer_taken_back_loses_no_removal(live, again):  # noqa: F811
    """4 t is the 5 t put right, recorded as the 2 t, voided and recorded again: the 2 t is a
    removal still."""
    o = filed_with(live, 5, 2)
    five, two = o.records
    o.screen(o.second)
    voided(o, removal(o, o.second, 4, stands_for_record_id=two, **plot(0)))
    four = removal(o, o.second, 4, **plot(0), **(
        {"stands_for_record_id": five} if again == "with the right answer" else {}))
    text = warned(o, o.run(o.second))
    assert "2.0 t" in text or "7.0 t" in text, text
    out = o.ok(answered(o, o.second, (five, four)))
    assert [c["filed_id"] for c in out["carried"]] == [two]
    run = o.run(o.second)
    assert stated(o, run) == figures(18316, 6000) and warned(o, run) is None


def test_a_reversal_recorded_again_with_its_removal_is_asked_about_and_not_copied(live):  # noqa: F811
    """5 t less 1 t filed; 1.5 t recorded for the 1 t, voided when the 5 t is found to be 4 t,
    and recorded again as lost of that."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    voided(o, burnt(o, o.second, five, 1.5, stands_for_record_id=lost, **plot(0)))
    four = removal(o, o.second, 4, **plot(0))
    more = burnt(o, o.second, four, 1.5, **plot(0))
    text = warned(o, o.run(o.second))
    assert (f"for each of its records {five}, {lost} that one of these puts right: records "
            f"{four}, {more} of period {o.second}") in text, text
    assert o.ok(answered(o, o.second, (five, four), (lost, more)))["carried"] == []
    run = o.run(o.second)
    assert stated(o, run) == figures(18316, 4000, 1500) and warned(o, run) is None


def test_a_void_that_settles_nothing_says_nothing_of_it(live):  # noqa: F811
    """5 t, 4 t since; the third year says 5 t was right and takes it back: 4 t is wanted. And
    in a year that is filed nothing is asked for."""
    o = filed_with(live, 5)
    four = removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    third = third_of(o)
    back = removal(o, third, 5, stands_for_record_id=four, **plot(0))
    said = o.ok(o.post(f"/removals/{back}/void", VOID))["note"]
    assert "It stood for" not in said, said
    assert "1 removal of 4.0 t" in warned(o, o.run(third))
    assert set(copies(o, third, o.second)) == {four}
    assert "It stood for" not in o.ok(o.post(f"/removals/{four}/void", VOID))["note"]


def test_a_record_of_a_year_filed_since_can_be_said_to_be_the_one(live):  # noqa: F811
    """4 t filed the second time, of which no one said that it is the 5 t; the third year voids
    its copy of the 5 t and names the 4 t itself."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    four = removal(o, o.second, 4, **plot(0))
    third = third_of(o)
    there = copies(o, third)
    void(o, there[five])
    o.ok(answered(o, third, (five, four)))
    copies(o, third, o.second)
    run = o.run(third)
    assert stated(o, run) == figures(18316, 4000, 1000) and warned(o, run) is None


def test_one_put_right_and_then_found_to_be_none_is_asked_for_no_more(live):  # noqa: F811
    o = filed_with(live, 5, 2)
    five, two = o.records
    o.screen(o.second)
    voided(o, removal(o, o.second, 4, stands_for_record_id=five, **plot(0)))
    assert set(copies(o, o.second)) == {two}
    run = o.run(o.second)
    assert stated(o, run) == figures(18316, 2000) and warned(o, run) is None


# --- which of the two puts the other right --------------------------------------------------------

@pytest.mark.parametrize("carried", ["the older only", "both"])
def test_the_older_year_carried_first_the_later_record_can_still_be_right(live, carried):  # noqa: F811
    """5 t filed, less 1 t; 4 t filed the second time, which is that put right, and no one said
    so. The third year has a copy of the 5 t before the question is answered."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    four = removal(o, o.second, 4, **plot(0))
    third = third_of(o)
    there = copies(o, third)
    text = warned(o, o.run(third))
    names_only_routes(text)
    assert (f"with &stands_for={four}:{there[five]} if record {there[five]} of period {third} is "
            f"record {four} put right; if instead record {four} is record {five} of period "
            f"{o.p} put right, of which record {there[five]} is a copy, void that copy first by "
            f"POST /removals/{there[five]}/void?with_reversals=true, and send &stands_for={five}:"
            f"{four}") in text, text
    if carried == "both":
        copies(o, third, o.second)
    r = answered(o, third, (five, four), source=o.second)      # before the copy is voided
    assert r.status_code == 409, r.text
    assert (f"record {there[five]} of reporting period {third} is a copy of record {five}, and "
            f"counts there") in message(r), r.text
    assert told_to_void(message(r)) == [(there[five], True)]
    told(o, message(r))
    o.ok(answered(o, third, (five, four), source=o.second))
    copies(o, third)                                           # the 1 t, of the first year
    run = o.run(third)
    assert stated(o, run) == figures(18316, 4000, 1000) and warned(o, run) is None


def test_an_older_record_is_not_said_to_put_a_later_one_right(live):  # noqa: F811
    o = filed_with(live, 5)
    removal(o, o.second, 4, **plot(0))
    third = third_of(o)
    (copy,) = copies(o, third, o.second).values()
    text = warned(o, o.run(third))
    assert f"&stands_for={o.records[0]}:{copy} if record {copy} " in text, text
    assert "if instead" not in text, text


def test_or_the_older_record_was_right_after_all(live):  # noqa: F811
    """The same year, the 5 t right: the copy stands for the 4 t, and the first year's 5 t is
    not copied a second time."""
    o = filed_with(live, 5)
    four = removal(o, o.second, 4, **plot(0))
    third = third_of(o)
    (copy,) = copies(o, third).values()
    assert o.ok(answered(o, third, (four, copy), source=o.second))["carried"] == []
    assert stands(o, four, copy) == [o.records[0]] * 2
    assert o.ok(carry(o, third))["carried"] == []
    run = o.run(third)
    assert stated(o, run) == figures(18316, 5000) and warned(o, run) is None


def test_said_of_a_copy_of_a_copy_it_is_known_of_the_first(live):  # noqa: F811
    """5 t; 4 t in the second year; the 5 t again in the third; in the fourth the 4 t, said to
    stand for the third year's copy."""
    o = filed_with(live, 5)
    four = removal(o, o.second, 4, **plot(0))
    third = third_of(o)
    (five_again,) = copies(o, third).values()
    o.runs.append(filed(o, third))
    fourth = o.period("FY25 a fourth time")
    o.screen(fourth)
    (four_again,) = copies(o, fourth, o.second).values()
    o.ok(answered(o, fourth, (five_again, four_again), source=third))
    assert stands(o, four, four_again) == [o.records[0], four]
    run = o.run(fourth)
    assert stated(o, run) == figures(18316, 4000) and warned(o, run) is None


# --- how it is asked, and what a copy is told ----------------------------------------------------

@pytest.mark.parametrize("filed_t, typed, says", [
    ((5,), (4, 3), "with &stands_for={a}:<the other's id> if one of these is record {a} put "
                   "right: records {x}, {y} of period {p}"),
    ((5, 2), (4,), "with &stands_for=<its id>:{x} if record {x} of period {p} is one of its "
                   "records {a}, {b} put right")])
def test_the_question_reads_with_one_record_on_either_side(live, filed_t, typed, says):  # noqa: F811
    o = filed_with(live, *filed_t)
    o.screen(o.second)
    new = [removal(o, o.second, t, **plot(9 + n)) for n, t in enumerate(typed)]
    text = warned(o, o.run(o.second))
    said = says.format(a=o.records[0], b=o.records[-1], x=new[0], y=new[-1], p=o.second)
    assert said in text, text


def test_a_carry_that_leaves_more_lost_than_removed_says_so(live):  # noqa: F811
    """4.5 t of the 5 t was lost, and the 5 t was 4 t: the loss is to be put right as well."""
    o = filed_with(live, 5, lost=4.5)
    o.screen(o.second)
    four = removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    note = o.ok(carry(o, o.second))["note"]
    assert (f"Record {four} removed 4.0 t and is reversed by 4.5 t: more than was removed cannot "
            f"be re-emitted, so put right which of them is wrong.") in note, note
    assert "cannot be re-emitted" not in o.ok(carry(o, o.period("FY25 another")))["note"]


# --- a filed year frozen after the one opened to restate it -------------------------------------

def test_a_run_that_restates_nothing_of_it_is_not_offered_in_its_place(live):  # noqa: F811
    o = year_of(live)
    o.screen(o.p)
    removal(o, o.p, 5, **plot(0))
    first = o.run(o.p)
    retired(o, first, 10, "PURO-1")
    o.upload([LATE], "late.csv")
    second = o.period("FY25 restated")
    o.screen(second)
    other = o.run(second)
    freeze(o, second)
    freeze(o, o.p)
    assert stated(o, other)[1:] == (None,) * 4 and claim(o, other)[1] == 0
    for text in (stale(o, first), " ".join(o.report("neutrality", run_id=first)["blockers"])):
        assert f"Run #{other}" not in text and "(POST /reporting_periods)" in text, text
        assert f"arry over the removals of period {o.p} (" in text, text
    third = o.period("FY25 restated again")
    o.screen(third)
    copies(o, third)
    run = compute(o, stale(o, first))
    assert stated(o, run) == figures(21979.2, 5000)
    assert claim(o, run) == pytest.approx((21.9792, 10, 11.9792))
    # That one restates it, and is offered.
    assert f"Run #{run} is a sound, current" in stale(o, first)


def test_two_filed_at_one_instant_are_in_the_order_they_were_filed(live, monkeypatch):  # noqa: F811
    o = year_of(live)
    second, third = o.period("FY25 restated"), o.period("FY25 restated again")
    order = (third, second, o.p)
    runs = {p: o.run(p) for p in order}
    for n, p in enumerate(order):
        retired(o, runs[p], 2 ** n, f"PURO-{n}")
    monkeypatch.setattr(calc, "utcnow",
                        lambda: dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc))
    for p in order:
        freeze(o, p)
    assert [claim(o, runs[p])[1] for p in order] == [1, 3, 7]

"""What the reader says of a restated removal goes before what its fields say; answers add up,
which the caller is told, and one that was wrong is taken back by `instead`.

A record typed in was told by its fields first, and those cannot know. Measured on f9a75b28,
each text obeyed word for word and each statement ready: with 5 t less 1 t and 4 t filed, the
4 t that the 5 t should have been was taken for the filed 4 t and the answer refused, 9 t less
1 for 8; a new 5 t was taken for the filed 5 t that is 4 t since, 5 t for 9; a second
correction in one year lost what was re-emitted; and one wrong answer could not be put right.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh is 18.316 t. Both databases.
"""
import re

import pytest

from tests.credit_register_util import message
from tests.refusal_cases_util import names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_record_says_which_filed_one_it_stands_for import answered, stands
from tests.test_a_restated_year_keeps_its_credits import year_of
from tests.test_a_restated_year_says_which_removals_it_lacks import warned
from tests.test_a_void_settles_what_it_was_about import third_of, told, told_to_void, void
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_removals_carried_to_a_restated_year import (LAND, burnt, carry, held, removal,
                                                            stated)
from tests.test_the_year_that_every_text_leads_to import copies, figures, filed, filed_with, plot


def alike(live, *rows):  # noqa: F811
    """A year filed with (tonnes, *tonnes of it lost) each, alike in every other field."""
    o = year_of(live)
    o.records = []
    for tonnes, *lost in rows:
        r = removal(o, o.p, tonnes)
        o.records.append((r, *(burnt(o, o.p, r, t) for t in lost)))
    o.runs = [filed(o, o.p)]
    o.second = o.period("FY25 restated")
    o.screen(o.second)
    return o


def says(o, period, *is_, source=None):
    """The statement of the period, whose removals ask for nothing more."""
    run = o.run(period)
    assert stated(o, run) == figures(18316, *is_) and warned(o, run) is None, warned(o, run)


CALL = re.compile(r"from_reporting_period_id=(\d+)&reporting_period_id=(\d+)&stands_for=(\d+)"
                  r":<its id>\)")


def replaced(o, copy, by):
    """The void of `copy` with its reversals and the call it prints, for the record `by`."""
    said = void(o, copy)["note"]
    names_only_routes(said)
    source, target, was = map(int, CALL.search(said).groups())
    assert target == o.second
    return o.ok(answered(o, target, (was, by), source=source))


# --- the reader before the fields ------------------------------------------------------------

@pytest.mark.parametrize("told_as", ["it is recorded", "the text asks", "after the carry"])
def test_a_quantity_filed_for_another_removal_is_what_it_is_said_to_be(live, told_as):  # noqa: F811
    """5 t less 1 t and 4 t filed; the 5 t is 4 t too."""
    o = alike(live, (5, 1), (4,))
    (five, lost), (other,) = o.records
    mine = removal(o, o.second, 4,
                   **({"stands_for_record_id": five} if told_as == "it is recorded" else {}))
    if told_as == "the text asks":
        text = warned(o, o.run(o.second))
        assert (f"with &stands_for={five}:{mine} if record {mine} of period {o.second} is record "
                f"{five} put right") in text, text
        o.ok(answered(o, o.second, (five, mine)))
    if told_as == "after the carry":
        there = copies(o, o.second)
        assert set(there) == {five, lost}
        r = answered(o, o.second, (five, mine))
        assert r.status_code == 409 and told_to_void(message(r)) == [(there[five], True)]
        told(o, message(r))
        o.ok(answered(o, o.second, (five, mine)))
    copies(o, o.second)
    assert stands(o, mine) == [five]
    assert {r["stands_for_record_id"] for r in held(o, o.second).values()} == {five, lost, other}
    says(o, o.second, 8000, 1000)


def test_one_typed_in_again_as_it_was_is_not_asked_about(live):  # noqa: F811
    """What tells two filed removals apart by more than one field tells the copies apart."""
    o = filed_with(live, 5, 4)
    o.screen(o.second)
    removal(o, o.second, 4, **plot(1))
    text = warned(o, o.run(o.second))
    assert "1 removal of 5.0 t" in text and "stands_for" not in text, text


def test_and_a_reversal_of_a_quantity_that_was_filed_for_another(live):  # noqa: F811
    """8 t less 2 t and 1 t filed; the 1 t is 2 t too."""
    o = alike(live, (8, 2, 1))
    (eight, two, one), = o.records
    more = burnt(o, o.second, eight, 2, stands_for_record_id=one)
    copies(o, o.second)
    assert stands(o, more) == [one]
    says(o, o.second, 8000, 4000)


def test_one_taken_for_a_filed_one_by_its_fields_is_told_so(live):  # noqa: F811
    """A second 5 t, typed in before the filed one is carried: nothing asks for that then, so
    the answer says what it was taken for, and how to record another."""
    o = alike(live, (5,))
    (five,), = o.records
    r = o.ok(o.post("/removals", **{**LAND, "quantity_tco2e": 5, "reporting_period_id": o.second}))
    names_only_routes(r["note"])
    assert (f"It states what record {five} of reporting period {o.p} does, so it is taken for "
            f"that removal, which is not carried then. If it is another, void it (POST /removals/"
            f"{r['id']}/void) and record it with what tells the two apart (its as_of_date, "
            f"entity_id or storage_medium).") in r["note"], r["note"]
    assert o.ok(carry(o, o.second))["carried"] == []
    void(o, r["id"])
    for kw in (plot(1), dict(stands_for_record_id=five, quantity_tco2e=4)):
        said = o.ok(o.post("/removals", **{**LAND, "quantity_tco2e": 5, **kw,
                                           "reporting_period_id": o.second}))["note"]
        assert "taken for" not in said, said
    says(o, o.second, 9000)


@pytest.mark.parametrize("voided_when", ["it is open", "it was filed"])
def test_a_void_of_one_only_taken_for_it_says_nothing_of_the_filed_one(
        live, voided_when):  # noqa: F811
    """A second 5 t, void and recorded again with what tells it apart as its answer asks: the
    filed 5 t, less 1 t, is asked for still, 10 t less 1 t. The filed year that counted the
    record as the filed 5 t says there was none."""
    o = alike(live, (5, 1))
    (five, lost), = o.records
    r = o.ok(o.post("/removals", **{**LAND, "quantity_tco2e": 5, "reporting_period_id": o.second}))
    assert "taken for that removal" in r["note"], r["note"]
    if voided_when == "it was filed":
        o.runs.append(filed(o, o.second))
        void(o, r["id"])
        third = o.period("FY25 restated again")
        o.screen(third)
        run = o.run(third)
        assert warned(o, run) is None and not stated(o, run)[1]
        return
    said = void(o, r["id"])["note"]
    names_only_routes(said)
    assert (f"It was taken for record {five} of reporting period {o.p} by its fields alone, so "
            f"this says nothing of that one, which this period is asked for. If that is the one "
            f"there was none of, carry it over (POST /removals/carry?from_reporting_period_id="
            f"{o.p}&reporting_period_id={o.second}) and void the copy.") in said, said
    assert "It stood for" not in said, said
    removal(o, o.second, 5, **plot(1))
    text = warned(o, o.run(o.second))
    assert "holds 1 removal of 5.0 t and 1 reversal of 1.0 t that period" in text, text
    there = copies(o, o.second)
    says(o, o.second, 10000, 1000)
    # And where that one is none.
    assert "It stood for record" in void(o, there[five])["note"]
    says(o, o.second, 5000)


def test_the_carry_says_which_it_took_for_which(live):  # noqa: F811
    """What it did not copy as a record there states the same, and what to do if it is not it."""
    o = alike(live, (5,), (4,))
    (five,), (four,) = o.records
    typed = removal(o, o.second, 5)
    out = o.ok(carry(o, o.second))
    assert [c["filed_id"] for c in out["carried"]] == [four]
    assert (f"By their fields alone, record {typed} is taken for record {five}. Where one is "
            f"another removal, void it (POST /removals/{{id}}/void) and record it with what tells "
            f"the two apart (its as_of_date, entity_id or storage_medium), and send this again."
            ) in out["note"], out["note"]
    void(o, typed)
    removal(o, o.second, 5, **plot(1))
    assert "By their fields" not in o.ok(carry(o, o.second))["note"]
    says(o, o.second, 14000)


def test_a_void_names_the_look_alike_that_takes_its_place(live):  # noqa: F811
    """3 t less 1 t and 4 t less 2 t. The second is 3 t, and then 4 t after all, and the first is
    4 t: the void of the 3 t was silent, as the first's 4 t was taken for the filed 4 t."""
    o = alike(live, (3, 1), (4, 2))
    (three, one), (four, two) = o.records
    first = removal(o, o.second, 3)
    there = copies(o, o.second)
    second = removal(o, o.second, 3, **plot(1))
    second_copy = there[four]
    replaced(o, second_copy, second)
    like = removal(o, o.second, 4)
    again = removal(o, o.second, 4, **plot(2))
    said = void(o, second)["note"]
    names_only_routes(said)
    assert (f"It stood for record {four} of reporting period {o.p}, which is frozen: record "
            f"{like}, which states the same as that, is taken for it now. If another record, of "
            f"this period or of one filed since, is that removal put right, say so") in said, said
    text = message(answered(o, o.second, (four, again)))
    assert (f"removal record {like} of reporting period {o.second} states what record {four} "
            f"does, and is taken for it: one does. If it is the wrong one of the two, void it "
            f"(POST /removals/{like}/void) and send this again; if it is another removal, send "
            f"this again with &instead=true") in text, text
    text = message(answered(o, o.second, (three, like), (four, again)))
    assert told_to_void(text) == [(first, True)], text
    told(o, text)
    o.ok(answered(o, o.second, (three, like), (four, again)))
    copies(o, o.second)
    assert (stands(o, like), stands(o, again)) == ([three], [four])
    says(o, o.second, 8000, 3000)


# --- a year that held a removal twice --------------------------------------------------------

@pytest.mark.parametrize("said_of", ["the copy", "the filed one"])
@pytest.mark.parametrize("held_twice", ["the first year", "the second"])
def test_the_one_filed_beside_it_can_be_the_one(live, held_twice, said_of):  # noqa: F811
    """The 5 t less 1 t, and the 4 t it should have been, both counted: 4 t less 1 t is true.
    The 5 t is voided in the year restated, and the call that prints is for the 4 t."""
    if held_twice == "the first year":
        o = alike(live, (5, 1), (4,))
        (five, lost), (four,) = o.records
        source = o.p
    else:
        o = alike(live, (5, 1))
        (five, lost), = o.records
        four = removal(o, o.second, 4)
        copies(o, o.second)
        o.runs.append(filed(o, o.second))
        assert stated(o, o.runs[-1]) == figures(18316, 9000, 1000)
        source, o.second = o.second, o.period("FY25 restated again")
        o.screen(o.second)
    was = [stated(o, r) for r in o.runs]
    there = copies(o, o.second, source)
    [copy] = [i for i, r in held(o, o.second).items() if r["quantity_tco2e"] == 5]
    out = replaced(o, copy, there[four] if said_of == "the copy" else four)
    assert [c["quantity_tco2e"] for c in out["carried"]] == [1]
    assert out["carried"][0]["reverses_record_id"] == there[four]
    says(o, o.second, 4000, 1000)
    assert [stated(o, r) for r in o.runs] == was
    # And the year after it.
    after = third_of(o)
    copies(o, after, o.second)
    says(o, after, 4000, 1000)
    assert o.ok(carry(o, after))["carried"] == []


# --- a new one is not the one it is as large as ----------------------------------------------

@pytest.mark.parametrize("like", ["what was put right", "a typo that was voided"])
def test_a_new_removal_is_not_one_that_was_put_right(live, like):  # noqa: F811
    """5 t filed and 4 t for it in the second year, with a 6 t typed and voided before. A new
    removal of either quantity, alike in all else, is another."""
    o = alike(live, (5,))
    (five,), = o.records
    void(o, removal(o, o.second, 6, stands_for_record_id=five))
    four = removal(o, o.second, 4, stands_for_record_id=five)
    third = third_of(o)
    t = 5 if like == "what was put right" else 6
    new = removal(o, third, t)
    text = warned(o, o.run(third))
    assert "holds 1 removal of 4.0 t that period" in text, text
    assert f"with &stands_for={four}:{new} if record {new} " in text, text
    assert set(copies(o, third, o.second)) == {four}
    says(o, third, 4000 + 1000 * t)


# --- the last answer -------------------------------------------------------------------------

@pytest.mark.parametrize("of", ["the year restated", "a year filed since"])
def test_a_wrong_answer_is_put_right_by_the_right_one(live, of):  # noqa: F811
    """5 t less 1 t and 2 t; 4 t is the 5 put right, and is said to be the 2."""
    o = filed_with(live, 5, 2, lost=1)
    five, two, lost = o.records
    four, target = removal(o, o.second, 4, **plot(0)), o.second
    if of == "a year filed since":
        target = third_of(o)
    else:
        o.screen(o.second)
    assert set(copies(o, target, stands_for=f"{two}:{four}")) == {five, lost}
    assert stands(o, four) == [two]
    r = answered(o, target, (five, four))
    assert r.status_code == 409, r.text                        # the 5 t was copied meanwhile
    told(o, message(r))
    note = o.ok(answered(o, target, (five, four)))["note"]
    assert (f"Record {four} is record {two} of period {o.p} as well, so that and record {five} "
            f"of period {o.p} are one removal from now on. If record {four} is only the last of "
            f"these, send this again with &instead=true") in note, note
    out = o.ok(answered(o, target, (five, four), instead=True))
    assert {c["filed_id"] for c in out["carried"]} == {two} and stands(o, four) == [five]
    if of == "a year filed since":
        copies(o, target, o.second)
    says(o, target, 6000, 1000)
    # Said once more, it changes nothing.
    ledger = o.ok(o.get("/removals", limit=200))
    assert o.ok(answered(o, target, (five, four)))["carried"] == []
    assert o.ok(o.get("/removals", limit=200)) == ledger


@pytest.mark.parametrize("times", [2, 3])
def test_what_is_put_right_again_in_the_same_year_keeps_what_was_lost(live, times):  # noqa: F811
    """5 t less 1 t and 2 t: the 5 t is 4 t, and then 3 t, and then 3.5 t."""
    o = filed_with(live, 5, 2, lost=1)
    five, two, lost = o.records
    o.screen(o.second)
    now = copies(o, o.second)[five]
    for t in (4, 3, 3.5)[:times]:
        new = removal(o, o.second, t, **plot(0))
        out = replaced(o, now, new)
        assert [(c["filed_id"], c["reverses_record_id"]) for c in out["carried"]] == [(lost, new)]
        now = new
    says(o, o.second, 1000 * t + 2000, 1000)


def test_what_is_put_right_back_to_what_it_was_keeps_what_was_lost(live):  # noqa: F811
    """3 t less 1 t, typed in again before the carry; 5 t in the second year, 2 t in the third,
    and 3 t after all in the fourth, alike the first year's."""
    o = alike(live, (3, 1))
    (three, lost), = o.records
    now, source = removal(o, o.second, 3), o.p
    copies(o, o.second)
    void(o, now)
    five = removal(o, o.second, 5)
    o.ok(answered(o, o.second, (three, five)))
    for t in (5, 2, 3):
        if t != 5:
            now = next(iter(copies(o, o.second, source).values()))
            replaced(o, now, removal(o, o.second, t))
        says(o, o.second, 1000 * t, 1000)
        o.runs.append(filed(o, o.second))
        source, o.second = o.second, o.period(f"FY25 restated after {t}")
        o.screen(o.second)


def test_two_answers_that_changed_places_are_judged_together(live):  # noqa: F811
    """5 t and 2 t are 4 t and 3 t; each is said to be the other, and then itself."""
    o = filed_with(live, 5, 2)
    five, two = o.records
    o.screen(o.second)
    four, three = removal(o, o.second, 4, **plot(0)), removal(o, o.second, 3, **plot(1))
    o.ok(answered(o, o.second, (five, three), (two, four)))
    text = message(answered(o, o.second, (five, four), (two, three)))
    assert f"removal record {three} of reporting period {o.second} stands for record {five} al" \
        in text and text.endswith("; if it is another removal, send this again with &instead=true"
                                  ", which takes back what was said of it. Nothing was changed")
    out = o.ok(answered(o, o.second, (five, four), (two, three), instead=True))
    assert out["carried"] == [] and "Taken back" not in out["note"], out
    assert (stands(o, four), stands(o, three)) == ([five], [two])
    says(o, o.second, 7000)


# --- a void beside others --------------------------------------------------------------------

@pytest.mark.parametrize("other", ["filed so", "put right too"])
def test_a_reversal_voided_for_itself_is_not_asked_for_as_another_is_as_large(
        live, other):  # noqa: F811
    """5 t less 1 t, and 3 t less 1.5 t (or 1 t, put right). The 1 t is 1.5 t, and then none."""
    o = alike(live, (5, 1), (3, 1.5 if other == "filed so" else 1))
    (five, lost), (three, more) = o.records
    typed = burnt(o, o.second, five, 1.5, stands_for_record_id=lost)
    if other == "put right too":
        burnt(o, o.second, three, 1.5, stands_for_record_id=more)
    assert lost not in copies(o, o.second)
    assert "is asked for it no more" in void(o, typed)["note"]
    says(o, o.second, 8000, 1500)


def test_a_reversal_put_right_is_named_to_be_recorded_again(live):  # noqa: F811
    """1.5 t recorded for the filed 1 t, and 0.5 t more; then the 5 t is 4 t. The carry knows of
    the 1 t only, so the void names the two others, with what each is to be sent with."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    void(o, there[lost])
    more = burnt(o, o.second, there[five], 1.5, stands_for_record_id=lost, **plot(0))
    new = burnt(o, o.second, there[five], .5, **plot(0))
    out = void(o, there[five])
    assert out["voided_with_it"] == [more, new]
    names_only_routes(out["note"])
    again = dict(re.findall(r"Reversal record (\d+) was voided with it and re-emits nothing now: "
                            r"if another record takes the place of this one and lost the same, "
                            r"record it again as of that \(POST /removals with every field it "
                            r"had, but reverses_record_id=<that record's id>([^)]*)\)",
                            out["note"]))
    assert again == {str(more): f"&stands_for_record_id={lost}", str(new): ""}, out["note"]
    four = removal(o, o.second, 4, **plot(0))
    burnt(o, o.second, four, 1.5, stands_for_record_id=lost, **plot(0))
    burnt(o, o.second, four, .5, **plot(0))
    assert o.ok(answered(o, o.second, (five, four)))["carried"] == []
    says(o, o.second, 4000, 2000)


def test_a_loss_of_the_next_year_is_recorded_again_of_the_new_record(live):  # noqa: F811
    """1 t of the restated year's 5 t re-emitted in 2026: the refusal named one call, which was
    refused for that too, and then the year after lost it."""
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    there = copies(o, o.second)
    after = o.period("FY26", "2026-01-01", "2026-12-31")
    o.screen(after)
    o.upload([("2026-06-01", "gas", "", "Boiler", 100_000, "kWh", "GB")], "26.csv")
    lost_since = burnt(o, after, there[five], 1.5, **{**plot(0), "as_of_date": "2026-03-01"})
    four = removal(o, o.second, 4, **plot(0))
    text = message(answered(o, o.second, (five, four)))
    assert told_to_void(text) == [(lost_since, False), (there[five], True)], text
    r = o.post(f"/removals/{there[five]}/void", {"reason": "It is 4 t."}, with_reversals=True)
    assert r.status_code == 409, r.text
    said = message(r)
    names_only_routes(said)
    assert (f"Record {lost_since} is of reporting period {after}: void it first (POST /removals/"
            f"{lost_since}/void) and, if that loss is real, record it again as of the record that "
            f"takes the place of this one (POST /removals with every field it had, but "
            f"reverses_record_id=<that record's id>). Then void the removal with its reversals "
            f"(POST /removals/{there[five]}/void?with_reversals=true)") in said, said
    assert there[lost] in held(o, o.second) and lost_since in held(o, after)
    told(o, text)
    burnt(o, after, four, 1.5, **{**plot(0), "as_of_date": "2026-03-01"})
    o.ok(answered(o, o.second, (five, four)))
    says(o, o.second, 4000, 1000)
    assert stated(o, o.run(after))[2] == 1500


def test_what_was_lost_of_an_older_years_removal_is_counted_once(live):  # noqa: F811
    """2 t of 5 t of 2024, re-emitted in 2025, over three filings of 2025: 2 t, not 6."""
    o = year_of(live)
    older = o.period("FY24", "2024-01-01", "2024-12-31")
    five = removal(o, older, 5, as_of_date="2024-12-31")
    burnt(o, o.p, five, 2)
    o.runs, source = [filed(o, o.p)], o.p
    for n in range(2):
        o.second = o.period(f"FY25 restated {n}")
        o.screen(o.second)
        out = o.ok(carry(o, o.second, source))
        assert [c["reverses_record_id"] for c in out["carried"]] == [five]
        assert "more than was removed" not in out["note"], out["note"]
        source = o.second
        o.runs.append(filed(o, o.second))


def test_a_record_that_was_never_made_is_not_named(live):  # noqa: F811
    o = filed_with(live, 5, lost=1)
    five, lost = o.records
    o.screen(o.second)
    (copy, _) = copies(o, o.second).values()
    top = max(r["id"] for r in o.ok(o.get("/removals", limit=200))["items"])
    for period, filed_id in ((o.second, five), (o.second, lost), (o.p, five)):
        r = o.post("/removals", **{**LAND, **plot(0), "quantity_tco2e": 4,
                                   "reporting_period_id": period, "stands_for_record_id": filed_id})
        assert r.status_code == 409, r.text
        assert {int(i) for i in re.findall(r"record (\d+)", message(r))} <= {five, lost, copy}
        assert not re.search(rf"\b{top + 1}\b", message(r)), r.text

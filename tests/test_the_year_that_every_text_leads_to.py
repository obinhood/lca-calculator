"""Whichever run is asked, what it tells a reader to do about removals gives one year.

A filed 5 t recorded as 4 t in the period that restates it equals it in no comparison of
fields. Measured on a7d08f05, each text obeyed word for word: a third year came to 5 t or 9 t
after its refusal and to 4 t after another's; the 5 t left out, its reversal of 1 t came to 9 t
less 1, or was lost; a warning over 5 t named a call that copied 15; what the second year had
voided was ordered back into the third; and the question came again in the next report. The
record says now which one it stands for (services/removal_years.py).

The reader of these tests (`obeyed`) does each sentence in turn with what the text itself
gives, and knows one thing the ledger does not say: records of one plot are one removal.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh and a late bill of 20,000 are 21.9792 t, and 10,000 more
are 23.8108 t. Both databases.
"""
import re

import pytest

from tests.credit_register_util import message
from tests.refusal_cases_util import compute, names_only_routes, numbered
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import freeze, year_of
from tests.test_a_restated_year_says_which_removals_it_lacks import VOID, warned
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_removals_carried_to_a_restated_year import (CARRY, LATE, burnt, carry, held,
                                                            removal, stale, stated)

LATER = ("2025-12-01", "gas", "", "Boiler", 10_000, "kWh", "GB")
CALL = re.compile(CARRY + r"([^)]*)\)")


def figures(gross, removed, reversed_=0):
    net = removed - reversed_
    return pytest.approx((gross, removed, reversed_, net, gross - net))


def plot(n):
    return dict(storage_medium=f"plot {n}")


def filed(o, period):
    o.screen(period)
    run = o.run(period)
    freeze(o, period)
    return run


def filed_with(live, *tonnes, lost=None):  # noqa: F811
    """A year filed with a removal of each quantity, plot by plot, and `lost` t of the first
    re-emitted; then a period for the year restated, `o.second`."""
    o = year_of(live)
    o.records = [removal(o, o.p, t, **plot(n)) for n, t in enumerate(tonnes)]
    if lost:
        o.records.append(burnt(o, o.p, o.records[0], lost, **plot(0)))
    o.runs = [filed(o, o.p)]
    o.second = o.period("FY25 restated")
    return o


def voided(o, *ids):
    for i in ids:
        o.ok(o.post(f"/removals/{i}/void", VOID))


def copies(o, to, source=None, **kw):
    return {c["filed_id"]: c["id"] for c in o.ok(o.post(
        "/removals/carry", from_reporting_period_id=source or o.p, reporting_period_id=to,
        **kw))["carried"]}


def answers(o, said):
    """The `stands_for` of the reader who knows the plots, of the records the call names."""
    if "stands_for" not in said:
        return []
    ledger = {r["id"]: r for r in o.ok(o.get("/removals", limit=200))["items"]}
    said = said.split("; if instead")[0]
    of, by = re.search(r"stands_for=(\d+|<its id>):(\d+|<the other's id>) ", said).groups()
    if of == "<its id>":
        of = re.search(r"of its records? ([\d, ]+)", said)[1]
    if by == "<the other's id>":
        by = " ".join(re.findall(r"records? ([\d, ]+) of period", said.split("right: ")[1]))
    pairs = [(int(a), int(b)) for a in re.findall(r"\d+", of) for b in re.findall(r"\d+", by)]

    def of(i):
        return ledger[i]["record_kind"], ledger[i]["storage_medium"]
    return [f"{a}:{b}" for a, b in pairs if of(a) == of(b)]


def obeyed(o, text):
    """The run of a reader who does what the text says, sentence by sentence."""
    names_only_routes(text)
    new = {}
    if "(POST /reporting_periods)" in text:
        new["reporting_period_id"] = o.period("FY25 restated again")
        o.screen(new["reporting_period_id"])
    for source, target, said in CALL.findall(text):
        target = new["reporting_period_id"] if target == " the new" else int(target)
        copies(o, target, int(source), stands_for=answers(o, said))
    if "POST /calculate/run with" not in text:
        return int(re.search(r"Run #(\d+) is a sound, current", text)[1])
    return compute(o, text, **new)


# --- the years ---------------------------------------------------------------------------------
# Each files one year or two and says what the next is, net of what a text may do wrong.

def put_right_where_it_is_restated(live):  # noqa: F811
    o = filed_with(live, 5)
    o.screen(o.second)
    removal(o, o.second, 4, **plot(0))
    return o, (4000,)


def put_right_and_filed(live):  # noqa: F811
    o = filed_with(live, 5)
    removal(o, o.second, 4, **plot(0))
    o.runs.append(filed(o, o.second))
    return o, (4000,)


def put_right_and_typed_in_once_more(live):  # noqa: F811
    o, was = put_right_and_filed(live)
    third = o.period("FY25 restated again")
    o.screen(third)
    removal(o, third, 4, **plot(0))
    return o, was


def put_right_and_its_reversal_stays(live):  # noqa: F811
    """5 t less 1 t re-emitted, and it was 4 t: 3 t net."""
    o = filed_with(live, 5, lost=1)
    o.screen(o.second)
    removal(o, o.second, 4, **plot(0))
    return o, (4000, 1000)


def one_of_several_put_right(live):  # noqa: F811
    """5, 2 and 1 t, and the 2 t is 3: 9 t, and 11 t with the wrong one."""
    o = filed_with(live, 5, 2, 1)
    removal(o, o.second, 3, **plot(1))
    o.runs.append(filed(o, o.second))
    return o, (9000,)


def one_more_that_stands_for_none(live):  # noqa: F811
    """0.5 t more, 0.25 t of it re-emitted."""
    o = filed_with(live, 5)
    o.screen(o.second)
    more = removal(o, o.second, 0.5, **plot(7))
    burnt(o, o.second, more, 0.25, **plot(7))
    return o, (5500, 250)


def one_voided_with_its_reversal(live):  # noqa: F811
    """5 t with 1 t re-emitted, and 2 t. The second year was filed with the 2 t alone."""
    o = filed_with(live, 5, 2, lost=1)
    there = copies(o, o.second)
    voided(o, there[o.records[2]], there[o.records[0]])
    o.runs.append(filed(o, o.second))
    return o, (2000,)


def one_voided_and_one_never_there(live):  # noqa: F811
    """10 t, recorded again and voided, and 5 t the second year was filed without."""
    o = filed_with(live, 10, 5)
    voided(o, removal(o, o.second, 10, stands_for_record_id=o.records[0], **plot(0)))
    o.runs.append(filed(o, o.second))
    return o, (5000,)


def put_right_and_then_voided(live):  # noqa: F811
    """The 5 t was put right as 4 t, and then found to be no removal at all; 2 t stands."""
    o = filed_with(live, 5, 2)
    right = removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    copies(o, o.second)
    voided(o, right)
    o.runs.append(filed(o, o.second))
    return o, (2000,)


def a_reversal_typed_in_of_the_first_years(live):  # noqa: F811
    """5 t and 2 t, 1 t of the 5 re-emitted, all carried and filed. In the third year the
    reversal was typed in again, naming the first year's 5 t and not the second's."""
    o = filed_with(live, 5, 2, lost=1)
    copies(o, o.second)
    o.runs.append(filed(o, o.second))
    third = o.period("FY25 restated again")
    o.screen(third)
    burnt(o, third, o.records[0], 1, **plot(0))
    return o, (7000, 1000)


def carried_after_the_run_that_was_filed(live):  # noqa: F811
    """5 t. The second year holds it, and was filed with a run of before that."""
    o = filed_with(live, 5)
    o.screen(o.second)
    o.runs.append(o.run(o.second))
    copies(o, o.second)
    freeze(o, o.second)
    return o, (5000,)


YEARS = [put_right_where_it_is_restated, put_right_and_filed, put_right_and_typed_in_once_more,
         put_right_and_its_reversal_stays, one_of_several_put_right,
         one_more_that_stands_for_none, one_voided_with_its_reversal,
         one_voided_and_one_never_there, put_right_and_then_voided,
         a_reversal_typed_in_of_the_first_years, carried_after_the_run_that_was_filed]


def asks_nothing(o, runs):
    """No report of any of them names a removal to carry, or asks which stands for which."""
    for run in runs:
        said = [b for b in o.report("removals", run_id=run)["blockers"] if "STALE" in b]
        for text in filter(None, [*said, warned(o, run)]):
            assert "/removals/carry" not in text and "stands_for" not in text, text


@pytest.mark.parametrize("asked", ["the first filed", "the last filed", "its statement"])
@pytest.mark.parametrize("year", YEARS, ids=lambda y: y.__name__)
def test_every_text_leads_to_the_same_year(live, year, asked):  # noqa: F811
    o, removed = year(live)
    o.upload([LATE], "late.csv")
    text = {"the first filed": lambda: stale(o, o.runs[0]),
            "the last filed": lambda: stale(o, o.runs[-1]),
            "its statement": lambda: warned(o, o.runs[-1]) or stale(o, o.runs[-1])}[asked]()
    run = obeyed(o, text)
    assert stated(o, run) == figures(21979.2, *removed), text
    asks_nothing(o, [*o.runs, run])
    # Filed too, and restated once more: the first year's refusal leads to the same again.
    freeze(o, o.ok(o.get("/results/summary", run_id=run))["run"]["reporting_period_id"])
    o.upload([LATER], "later.csv")
    text = stale(o, o.runs[0])
    again = obeyed(o, text)
    assert stated(o, again) == figures(23810.8, *removed), text
    asks_nothing(o, [*o.runs, run, again])


# --- how it is said ------------------------------------------------------------------------------

def test_the_question_names_the_two_records_and_is_part_of_the_call(live):  # noqa: F811
    o, _ = put_right_where_it_is_restated(live)
    o.upload([LATE], "late.csv")
    (right,) = held(o, o.second)
    text = stale(o, o.runs[0])
    assert (f"&reporting_period_id={o.second}, with &stands_for={o.records[0]}:{right} if record "
            f"{right} of period {o.second} is record {o.records[0]} put right). After that, "
            f"compute a run (") in text, text
    # A run computed there without the answer is offered with the same step, and says it too.
    run = o.run(o.second)
    for text in (stale(o, o.runs[0]), warned(o, run)):
        assert f"with &stands_for={o.records[0]}:{right} if record {right} " in text, text
    text = stale(o, o.runs[0])
    assert f"Run #{run} is a sound, current" in text
    assert stated(o, obeyed(o, text)) == figures(21979.2, 4000), text
    asks_nothing(o, [*o.runs, run])


@pytest.mark.parametrize("why", ["nothing there", "the same", "voided", "of another kind"])
def test_with_none_that_may_be_one_of_them_nothing_is_asked(live, why):  # noqa: F811
    o = filed_with(live, 5, 2)
    o.screen(o.second)
    if why == "the same":
        removal(o, o.second, 5, **plot(0))
    if why == "voided":
        voided(o, removal(o, o.second, 4, **plot(0)))
    if why == "of another kind":                    # 1 t of the 5, lost in the restated year
        burnt(o, o.second, o.records[0], 1, **plot(0))
    o.upload([LATE], "late.csv")
    text = stale(o, o.runs[0])
    assert "stands_for" not in text and "). After that, compute a run (" in text, text
    assert stated(o, obeyed(o, text)) == figures(21979.2, 7000, 1000 * (why == "of another kind"))


def test_the_last_filed_comes_first_and_an_older_one_has_its_own_sentence(live):  # noqa: F811
    """5 t filed; 3 t of another plot filed in the second year, without the 5."""
    o = filed_with(live, 5)
    removal(o, o.second, 3, **plot(1))
    o.runs.append(filed(o, o.second))
    third = o.period("FY25 restated again")
    o.screen(third)
    text = warned(o, o.run(third))
    assert f"holds 1 removal of 3.0 t that period {third} does not; and period {o.p}, " in text
    said = [s for s in re.split(r"(?<=\))\. ", text.split("restated year, ")[1])]
    assert [len(re.findall(r"\((?:POST|GET) ", s)) for s in said] == [1, 1, 1], said
    assert said[0].startswith(f"carry over the removals of period {o.second} (")
    assert said[1].startswith(f"If record {o.records[0]} of period {o.p}, which period "
                              f"{o.second} was filed without, belongs in the year, carry it over "
                              f"too (")
    assert said[2].startswith("After that, recompute the run (")
    o.upload([LATE], "late.csv")
    assert stated(o, obeyed(o, text)) == figures(21979.2, 8000), text


def test_a_long_list_of_them_is_cut_short(live):  # noqa: F811
    o = filed_with(live, 5)
    more = [removal(o, o.second, 1, storage_medium=f"new plot {n}") for n in range(12)]
    o.upload([LATE], "late.csv")
    text = stale(o, o.runs[0])
    assert numbered(text, "put right: records") == more[:10], text
    assert f"{more[9]} and 2 more of period {o.second}). " in text, text


@pytest.mark.parametrize("opened", ["not yet", "with it", "with it all"])
def test_a_carry_into_a_filed_year_is_sent_on_the_same_way(live, opened):  # noqa: F811
    """Sent to the second year once that is filed: to one to be opened, one that holds the 4 t
    typed in, and one that lacks nothing."""
    o, _ = put_right_and_filed(live)
    if opened != "not yet":
        third = o.period("FY25 restated again")
        o.screen(third)
        right = removal(o, third, 4, **plot(0))
        if opened == "with it all":
            copies(o, third, stands_for=[f"{o.records[0]}:{right}"])
    said = message(carry(o, o.second))
    assert "is frozen and takes no new run" in said and "nothing was carried" in said
    if opened == "with it all":
        assert "/removals/carry" not in said and "lacks none of" in said, said
        return
    assert "&stands_for=" in said, said
    if opened == "not yet":
        assert "Open another over the same dates (POST /reporting_periods). Carry over " in said
    o.upload([LATE], "late.csv")
    third = third if opened == "with it" else None
    if third is None:
        third = o.period("FY25 restated again")
        o.screen(third)
    for source, target, asked in CALL.findall(said):
        copies(o, third, int(source), stands_for=answers(o, asked))
    assert stated(o, o.run(third)) == figures(21979.2, 4000), said

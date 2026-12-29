"""The step that carries a filed year's removals asks first whether one was put right there.

A removal recorded in the restated year in place of a filed one, with the right quantity or
day, equals it in no comparison of fields. Measured on 0eb3a47f: a filed year of 5 t, recorded
as 4 t in the period that restates it, was told by its refusal to "carry over the removals of
period 1 ... and compute a run", and done word for word that gave 9 t. The step now names the
records that may stand for what it carries; with none, it is the plain order it was.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh and a late bill of 20,000 are 21.9792 t. Both databases.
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

STEP = re.compile(CARRY + r"[^)]*\)(, unless (.*?) stands? for them)?")
SOME = "(if for some only, void the copies of those: POST /removals/{id}/void)"


def figures(gross, removed, reversed_=0):
    net = removed - reversed_
    return pytest.approx((gross, removed, reversed_, net, gross - net))


def filed_with(live, *tonnes):  # noqa: F811
    """A year filed with a removal of each quantity, and a bill that came in after."""
    o = year_of(live)
    o.screen(o.p)
    o.records = [removal(o, o.p, t, storage_medium=f"plot {n}") for n, t in enumerate(tonnes)]
    o.filed = o.run(o.p)
    freeze(o, o.p)
    o.upload([LATE], "late.csv")
    return o


def obeyed(o, text, right, into=None):
    """The run of a reader who does what the text says word for word, and knows what was put
    right: {the record that does: the filed ones it stands for}. `into` is the period opened."""
    names_only_routes(text)
    for source, target, unless, named in STEP.findall(text):
        target = into if target == " the new" else int(target)
        records = [int(i) for part in re.findall(r"records? ([\d, ]+) of period", named)
                   for i in part.replace(",", " ").split()]
        stood_for = {f for r in records for f in right.get(r, ())}
        theirs = {i for i, r in held(o, int(source)).items()}
        if unless and theirs <= stood_for:
            continue
        for c in o.ok(carry(o, target, int(source)))["carried"]:
            if c["filed_id"] in stood_for:
                assert SOME in text, text
                o.ok(o.post(f"/removals/{c['id']}/void", VOID))
    if into:
        return o.run(into)
    return compute(o, text)


def test_a_removal_put_right_is_not_counted_beside_the_wrong_one(live):  # noqa: F811
    o = filed_with(live, 5)
    second = o.period("FY25 restated")
    o.screen(second)
    right = removal(o, second, 4, storage_medium="plot 0")
    text = stale(o, o.filed)
    run = obeyed(o, text, {right: o.records})
    assert stated(o, run) == figures(21979.2, 4000), text
    assert f"), unless record {right} of period {second} stands for them, and compute" in text
    # With a run there, the same step stands in the text that offers it, and in the statement's.
    offered, warning = stale(o, o.filed), warned(o, run)
    assert f"Run #{run} is a sound, current" in offered
    for text in (offered, warning):
        assert f"), unless record {right} of period {second} stands for them, and " in text, text
        assert stated(o, obeyed(o, text, {right: o.records})) == figures(21979.2, 4000), text


def test_where_one_of_several_was_put_right_the_others_are_carried(live):  # noqa: F811
    """5 t, 2 t and 1 t filed; the 2 t is 3 t: 5 + 3 + 1 = 9 t, and 11 t with the wrong one."""
    o = filed_with(live, 5, 2, 1)
    second = o.period("FY25 restated")
    o.screen(second)
    right = removal(o, second, 3, storage_medium="plot 1")
    text = stale(o, o.filed)
    run = obeyed(o, text, {right: o.records[1:2]})
    assert stated(o, run) == figures(21979.2, 9000), text
    assert f"unless record {right} of period {second} stands for them {SOME}, and " in text
    # The copy voided is not asked for again.
    assert "/removals/carry" not in stale(o, o.filed) and warned(o, run) is None


def test_one_that_stands_for_none_of_them_is_carried_beside(live):  # noqa: F811
    """0.5 t more, and a reversal of it: named, and all is carried. 5 + 0.5 less 0.25 t."""
    o = filed_with(live, 5)
    second = o.period("FY25 restated")
    o.screen(second)
    more = removal(o, second, 0.5, method="biochar")
    lost = burnt(o, second, more, 0.25)
    text = stale(o, o.filed)
    assert numbered(text, "unless records") == [more, lost], text
    assert f"of period {second} stand for them, and " in text, text
    assert stated(o, obeyed(o, text, {})) == figures(21979.2, 5500, 250)


def test_a_long_list_of_them_is_cut_short(live):  # noqa: F811
    o = filed_with(live, 5)
    second = o.period("FY25 restated")
    more = [removal(o, second, 1, storage_medium=f"new plot {n}") for n in range(12)]
    text = stale(o, o.filed)
    assert numbered(text, "unless records") == more[:10], text
    assert f"{more[9]} and 2 more of period {second} stand for them, and " in text, text


@pytest.mark.parametrize("why", ["nothing there", "the same", "voided"])
def test_with_none_of_its_own_there_it_is_the_plain_order(live, why):  # noqa: F811
    o = filed_with(live, 5, 2)
    second = o.period("FY25 restated")
    o.screen(second)
    if why == "the same":
        removal(o, second, 5, storage_medium="plot 0")
    if why == "voided":
        o.ok(o.post(f"/removals/{removal(o, second, 4)}/void", VOID))
    text = stale(o, o.filed)
    assert "unless" not in text and ") and compute a run (" in text, text
    assert stated(o, obeyed(o, text, {})) == figures(21979.2, 7000)


def test_one_put_right_in_the_second_year_stands_in_the_third(live):  # noqa: F811
    """5 t filed, 4 t in the second year, filed too. The third holds nothing yet, and then the
    4 t: the step for the first year's 5 t names the record that stands for it, both times."""
    o = filed_with(live, 5)
    second = o.period("FY25 restated")
    o.screen(second)
    right = removal(o, second, 4, storage_medium="plot 0")
    run = o.run(second)
    freeze(o, second)
    before = warned(o, run)
    third = o.period("FY25 restated again")
    o.screen(third)
    last = obeyed(o, before, {right: o.records}, into=third)
    assert stated(o, last) == figures(21979.2, 4000), before
    assert f"unless record {right} of period {second} stands for them, and compute it" in before
    (copy,) = held(o, third)
    text = warned(o, last)
    assert f"unless record {copy} of period {third} stands for them, and " in text, text
    assert stated(o, obeyed(o, text, {copy: o.records})) == figures(21979.2, 4000)


def test_the_call_itself_says_which_of_the_two_to_void(live):  # noqa: F811
    """Sent all the same, it names the record beside the copy and not as the one to void: here
    the copy is wrong. Sent to a period filed since, it is sent on with the same condition."""
    o = filed_with(live, 5)
    second = o.period("FY25 restated")
    right = removal(o, second, 4, storage_medium="plot 0")
    out = o.ok(carry(o, second))
    (copy,) = [c["id"] for c in out["carried"]]
    assert (f"void the wrong one of the two, with a reason: it (POST /removals/{right}/void) or "
            f"its copy (POST /removals/{{id}}/void, by the copy's id in this answer)"
            ) in out["note"], out["note"]
    o.ok(o.post(f"/removals/{copy}/void", VOID))
    assert stated(o, o.run(second)) == figures(21979.2, 4000)
    freeze(o, second)
    third = o.period("FY25 restated again")
    right = removal(o, third, 4, storage_medium="plot 0")
    said = message(carry(o, second))
    assert f"unless record {right} of period {third} stands for them" in said, said

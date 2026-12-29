"""A removal of a restated year names the filed year's record it stands for.

4 t typed in where 5 t was filed is that removal put right, or another one, and no field says
which. The caller does, in the carry or as the record is made; it is kept, asked once, refused
where it cannot be so, and moves nothing that was filed. Measured on a7d08f05, where it was
stored nowhere: 9 t carried and stated for 4 t, and the reversal of the 5 t lost with it.

Voiding a filed removal that a later year goes on counting said nothing of the later year.
Both databases.
"""
import pytest

from app.models import RemovalRecord
from tests.credit_register_util import message
from tests.refusal_cases_util import names_only_routes, pack
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import freeze
from tests.test_a_restated_year_says_which_removals_it_lacks import VOID, warned
from tests.test_activity_void_races import _client, live  # noqa: F401  (live: both databases)
from tests.test_pact_withdrawn_concurrency import before_first
from tests.test_removals_carried_to_a_restated_year import (LAND, _aside, carry, held,
                                                            removal, stated)
from tests.test_the_year_that_every_text_leads_to import (copies, figures, filed, filed_with, plot,
                                                          put_right_and_filed, voided)


def stands(o, *ids):
    """What each of the records stands for, as GET /removals lists it."""
    ledger = {r["id"]: r for r in o.ok(o.get("/removals", limit=200))["items"]}
    return [ledger[i]["stands_for_record_id"] for i in ids]


def answered(o, to, *pairs, source=None, **instead):
    return o.post("/removals/carry", from_reporting_period_id=source or o.p,
                  reporting_period_id=to, stands_for=[f"{a}:{b}" for a, b in pairs], **instead)


def test_a_copy_names_its_record_and_one_typed_in_the_one_it_is_said_to(live):  # noqa: F811
    """5 t less 1 t re-emitted and 2 t; the 5 t is 4 t. 4 + 2 less 1 is 5 t net."""
    o = filed_with(live, 5, 2, lost=1)
    five, two, lost = o.records
    o.screen(o.second)
    four = removal(o, o.second, 4, **plot(0))
    out = o.ok(answered(o, o.second, (five, four)))
    assert out["stands_for"] == [{"filed_id": five, "id": four}]
    assert out["already_there"] == [{"filed_id": five, "id": four}]
    there = {c["filed_id"]: c for c in out["carried"]}
    assert set(there) == {two, lost} and out["others_there"] == []
    assert there[lost]["reverses_record_id"] == four
    assert stands(o, four, there[two]["id"], there[lost]["id"]) == [five, two, lost]
    assert stands(o, *o.records) == [None] * 3
    run = o.run(o.second)
    assert stated(o, run) == figures(18316, 6000, 1000) and warned(o, run) is None
    # Sent again, with the answer or without, it changes nothing.
    ledger = held(o, o.second)
    for pairs in ([(five, four)], []):
        assert o.ok(answered(o, o.second, *pairs))["carried"] == []
    assert held(o, o.second) == ledger


def test_it_is_said_as_the_record_is_made(live):  # noqa: F811
    o = filed_with(live, 5, lost=1)
    o.screen(o.second)
    four = removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    assert stands(o, four) == [o.records[0]]
    out = o.ok(carry(o, o.second))
    assert [(c["filed_id"], c["reverses_record_id"]) for c in out["carried"]] == [
        (o.records[1], four)]
    assert stated(o, o.run(o.second)) == figures(18316, 4000, 1000)


@pytest.mark.parametrize("of", ["the year between", "its copy", "typed in again"])
def test_said_in_the_third_year_it_is_known_in_the_second_too(live, of):  # noqa: F811
    """5 t filed, then 4 t, filed. That the 4 t is the 5 put right is said of the second year's
    record, of the third's copy of it, or of the 4 t typed in there again: every year knows it,
    and the second as filed moves by nothing but the warning that asked."""
    o, _ = put_right_and_filed(live)
    (five,), (four,) = o.records, held(o, o.second)
    was = (pack(o, o.runs[1])["pack"]["content_hash"], stated(o, o.runs[1]))
    assert f"&stands_for={five}:{four} if" in warned(o, o.runs[1])
    third = o.period("FY25 restated again")
    o.screen(third)
    if of == "its copy":
        here = copies(o, third, o.second)[four]
    elif of == "typed in again":
        here = removal(o, third, 4, **plot(0))
    else:
        here = four
    o.ok(answered(o, third, (five, here)))
    copies(o, third, o.second)
    assert stated(o, o.run(third)) == figures(18316, 4000)
    assert [warned(o, r) for r in [*o.runs, o.run(third)]] == [None] * 3
    assert stands(o, four) == [five]
    assert (pack(o, o.runs[1])["pack"]["content_hash"], stated(o, o.runs[1])) == was
    # And in a fourth, with nothing said there.
    freeze(o, third)
    fourth = o.period("FY25 restated a third time")
    o.screen(fourth)
    assert len(copies(o, fourth, third)) == 1
    for source in (o.p, o.second):
        out = o.ok(carry(o, fourth, source))
        assert out["carried"] == [] and len(out["already_there"]) == 1
    assert stated(o, o.run(fourth)) == figures(18316, 4000)


def test_what_a_later_filed_year_judged_is_listed_and_not_copied(live):  # noqa: F811
    """10 t recorded again and voided in the second year, 5 t held there, 2 t never there."""
    o = filed_with(live, 10, 5, 2)
    ten, five = (removal(o, o.second, t, stands_for_record_id=o.records[n], **plot(n))
                 for n, t in enumerate((10, 5)))
    voided(o, ten)
    filed(o, o.second)
    third = o.period("FY25 restated again")
    o.screen(third)
    out = o.ok(carry(o, third))
    assert [c["filed_id"] for c in out["carried"]] == o.records[2:]
    assert out["judged_later"] == [
        {"filed_id": o.records[0], "id": ten, "voided": True, "reporting_period_id": o.second},
        {"filed_id": o.records[1], "id": five, "voided": False, "reporting_period_id": o.second}]
    assert (f"Not copied from here: {o.records[1]}, which period {o.second}, filed later, holds: "
            f"they are carried from there (POST /removals/carry?from_reporting_period_id="
            f"{o.second}&reporting_period_id={third})") in out["note"], out["note"]
    assert f"{o.records[0]}, which period {o.second}, filed later, had voided" in out["note"]
    copies(o, third, o.second)
    assert stated(o, o.run(third)) == figures(18316, 7000)


def test_sent_without_the_answer_it_can_still_be_put_right(live):  # noqa: F811
    """The copy of the 5 t is there, and is told to be voided; sent again with the answer, it
    is refused until it is, and accepted then."""
    o = filed_with(live, 5)
    o.screen(o.second)
    four = removal(o, o.second, 4, **plot(0))
    out = o.ok(carry(o, o.second))
    (copy,) = [c["id"] for c in out["carried"]]
    assert f"Removals {four} of the period count beside the copies" in out["note"]
    assert "void the copy with its reversals (POST /removals/{id}/void?with_" in out["note"]
    r = answered(o, o.second, (o.records[0], four))
    assert r.status_code == 409 and message(r).startswith(
        f"removal record {copy} of reporting period {o.second} stands for record {o.records[0]} "
        f"already"), r.text
    assert f"(POST /removals/{copy}/void) and send this again" in message(r)
    voided(o, copy)
    assert o.ok(answered(o, o.second, (o.records[0], four)))["carried"] == []
    assert stands(o, four) == [o.records[0]]
    assert stated(o, o.run(o.second)) == figures(18316, 4000)


# --- what cannot be so -----------------------------------------------------------------------

def cases(o):
    """{what is wrong: (the pair, status, what is said)}: 5, 2 and 1 t lost of the 5 filed; 4 t
    and 3 t in the second year, a removal of no period and one of another year."""
    five, two, lost = o.records
    four, three = (removal(o, o.second, t, **plot(0)) for t in (4, 3))
    gone = removal(o, o.second, 6)
    voided(o, gone)
    loose = o.ok(o.post("/removals", quantity_tco2e=4, **LAND))["id"]
    other = removal(o, o.period("FY24", "2024-01-01", "2024-12-31"), 4, as_of_date="2024-12-31")
    return four, {
        "a reversal for a removal": ((lost, four), 409, "is a reversal and record"),
        "of a year not restated": ((other, four), 409, "does not restate"),
        "of its own period": ((three, four), 409, "does not restate"),
        "for itself": ((five, five), 409, "is another record of reporting period"),
        "of the year before": ((four, five), 409, "does not restate"),
        "one of no period": ((five, loose), 409, "is of no reporting period"),
        "for one of no period": ((loose, four), 409, "is of no reporting period"),
        "a voided one": ((five, gone), 409, "it stands for nothing"),
        "one that is nowhere": ((five, 10 ** 9), 404, "removal record not found"),
        "for one that is nowhere": ((10 ** 30, four), 400, "does not read")}


CASES = ["a reversal for a removal", "of a year not restated", "of its own period",
         "for itself", "of the year before", "one of no period", "for one of no period", "a voided one",
         "one that is nowhere", "for one that is nowhere"]


@pytest.mark.parametrize("why", CASES)
def test_what_cannot_stand_for_it_is_refused_and_nothing_is_written(live, why):  # noqa: F811
    o = filed_with(live, 5, 2, lost=1)
    four, wrong = cases(o)
    assert set(wrong) == set(CASES)
    pair, status, says = wrong[why]
    before = o.ok(o.get("/removals", limit=200))
    # After an answer that is right, which is not kept either: all or none.
    r = answered(o, o.second, (o.records[0], four), pair)
    assert (r.status_code, says in message(r)) == (status, True), r.text
    assert o.ok(o.get("/removals", limit=200)) == before


def test_one_filed_record_is_stood_for_once_and_a_record_stands_for_one(live):  # noqa: F811
    o = filed_with(live, 5, 2)
    four, three = (removal(o, o.second, t, **plot(0)) for t in (4, 3))
    before = o.ok(o.get("/removals", limit=200))
    r = answered(o, o.second, (o.records[0], four), (o.records[0], three))
    assert (r.status_code, message(r).startswith(f"removal record {four} of ")) == (409, True)
    r = answered(o, o.second, (o.records[0], four), (o.records[1], four))
    assert r.status_code == 409 and message(r) == (
        f"removal record {four} is said to stand for record {o.records[0]} and for record "
        f"{o.records[1]}: it stands for one. Nothing was changed"), r.text
    assert o.ok(o.get("/removals", limit=200)) == before


def test_a_voided_filed_record_is_stood_for_by_none(live):  # noqa: F811
    o = filed_with(live, 5)
    four = removal(o, o.second, 4)
    voided(o, *o.records)
    r = answered(o, o.second, (o.records[0], four))
    assert r.status_code == 409 and "so nothing stands for it" in message(r), r.text


@pytest.mark.parametrize("text", ["5", "5:", ":7", "5:7:9", "five:7", "-5:7", "5:7,5:8", ""])
def test_an_answer_that_does_not_read_is_refused(live, text):  # noqa: F811
    o = filed_with(live, 5)
    r = o.post("/removals/carry", from_reporting_period_id=o.p, reporting_period_id=o.second,
               stands_for=text)
    assert r.status_code == 400 and "stands_for=5:7" in message(r), r.text
    assert held(o, o.second) == {}


def test_a_record_that_cannot_stand_for_the_one_named_is_not_made(live):  # noqa: F811
    o = filed_with(live, 5, lost=1)
    removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    before = o.ok(o.get("/removals", limit=200))

    def made(**kw):
        return o.post("/removals", **{**LAND, "quantity_tco2e": 3,
                                      "stands_for_record_id": o.records[0], **kw})
    for kw, status, says in (
            (dict(reporting_period_id=o.second), 409, "stands for record"),
            (dict(reporting_period_id=o.second, stands_for_record_id=o.records[1]), 409,
             "is a reversal and the removal sent a removal"),
            (dict(reporting_period_id=o.p), 409, "does not restate"),
            (dict(), 400, "needs the reporting_period_id")):
        r = made(**kw)
        assert (r.status_code, says in message(r)) == (status, True), r.text
    assert o.ok(o.get("/removals", limit=200)) == before


@pytest.mark.parametrize("theirs", ["the filed one", "the other"])
def test_another_organisations_record_is_not_found(live, theirs):  # noqa: F811
    o, other = filed_with(live, 5), None
    four = removal(o, o.second, 4)
    other = live.org("Other")
    p = other.period()
    foreign = removal(other, p, 5)

    def pair(i):
        return (i, four) if theirs == "the filed one" else (o.records[0], i)
    r, missing = (answered(o, o.second, pair(i)) for i in (foreign, 10 ** 9))
    assert (r.status_code, message(r)) == (missing.status_code, message(missing))
    assert r.status_code == 404 and stands(o, four) == [None]


def test_a_carry_sent_meanwhile_finds_what_is_being_said(live):  # noqa: F811
    """4 t is being recorded for the 5 t as the 5 t is carried: one of the two is there."""
    o = filed_with(live, 5)
    o.screen(o.second)

    def sent():
        return _client().post("/removals/carry", headers=o.h, params=dict(
            from_reporting_period_id=o.p, reporting_period_id=o.second))
    with before_first(live.engine, "UPDATE REMOVAL_RECORDS", lambda: _aside(sent)) as fired:
        four = removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    (thread, out, waited), = fired
    thread.join(60)
    assert waited and out[0].status_code == 200, out[0].text
    assert set(held(o, o.second)) == {four}
    assert stated(o, o.run(o.second)) == figures(18316, 4000)


# --- what is voided in the filed year ------------------------------------------------------------

def void(o, i):
    return o.ok(o.post(f"/removals/{i}/void", VOID))


def test_voiding_a_filed_removal_says_where_it_still_counts(live):  # noqa: F811
    """5 t less 1 t and 2 t, carried into two years more, the first of them filed. Each void
    names the records that still count what it was, and the calls are taken as printed."""
    o = filed_with(live, 5, 2, lost=1)
    five, two, lost = o.records
    second = copies(o, o.second)
    filed(o, o.second)
    third = o.period("FY25 restated again")
    there = copies(o, third, o.second)
    out = void(o, lost)
    assert out["still_counted"] == [
        {"reporting_period_id": o.second, "id": second[lost], "reversed_by": []},
        {"reporting_period_id": third, "id": there[second[lost]], "reversed_by": []}]
    out = void(o, five)
    assert [(c["reporting_period_id"], c["id"], c["reversed_by"]) for c in out[
        "still_counted"]] == [(o.second, second[five], [second[lost]]),
                              (third, there[second[five]], [there[second[lost]]])]
    names_only_routes(out["note"])
    for p, mine in ((o.second, second[five]), (third, there[second[five]])):
        assert (f"Reporting period {p} restates this one and still counts it, as record {mine}: "
                f"if it is no removal there either, void that record too (POST /removals/{mine}"
                f"/void?with_reversals=true).") in out["note"], out["note"]
    for i in (second[lost], second[five]):
        assert [c["reporting_period_id"] for c in void(o, i)["still_counted"]] == [third]
    for i in (there[second[lost]], there[second[five]]):
        out = void(o, i)
        assert out["still_counted"] == [] and "still counts it" not in out["note"]
    assert set(held(o, third)) == {there[second[two]]}


@pytest.mark.parametrize("why", ["not carried", "voided there", "not filed", "of no period",
                                 "another plot's"])
def test_with_none_that_counts_it_the_void_says_nothing_more(live, why):  # noqa: F811
    o = filed_with(live, 5)
    i = o.records[0]
    if why == "voided there":
        voided(o, *copies(o, o.second).values())
    if why == "not filed":
        i = removal(o, o.second, 5, **plot(0))
    if why == "of no period":
        i = o.ok(o.post("/removals", quantity_tco2e=4, **LAND))["id"]
    if why == "another plot's":
        removal(o, o.second, 5, **plot(1))
    out = void(o, i)
    assert out["still_counted"] == [] and "still counts it" not in out["note"]


def test_one_put_right_there_is_named_as_well(live):  # noqa: F811
    o = filed_with(live, 5)
    four = removal(o, o.second, 4, stands_for_record_id=o.records[0], **plot(0))
    assert [c["id"] for c in void(o, o.records[0])["still_counted"]] == [four]


def test_the_index_holds_one_live_record_to_a_filed_one(live):  # noqa: F811
    """Under every check above: two of one period cannot both be written."""
    from sqlalchemy.exc import IntegrityError
    o = filed_with(live, 5)
    ids = [removal(o, o.second, t, **plot(0)) for t in (4, 3)]
    with live.Session() as db, pytest.raises(IntegrityError):
        db.query(RemovalRecord).filter(RemovalRecord.id.in_(ids)).update(
            {"stands_for_record_id": o.records[0]}, synchronize_session=False)
        db.commit()

"""A filed year's removals are carried into the period that restates it, by one call.

A removal belongs to a reporting period, and a filed year is restated in another over the
same dates. Measured on 59c95f48: a year of 18.316 t with 7 t removed and 1 t of it re-emitted
states 12.316 t after removals as filed; restated, its statement was ready with no removal in
it, until each record was typed in again. A reversal typed in again could name the filed
year's removal as well as the new one: carried beside it, the same tonne is re-emitted twice.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh is 18.316 t. Removals of 5 t and 2 t, of which 1 t is
re-emitted, are 6 t net, and 12.316 t is left. Both databases.
"""
import re
import threading

import pytest

from app.models import RemovalRecord, ReportingPeriod
from app.services import restated_removals
from tests.credit_register_util import message
from tests.refusal_cases_util import compute, edit, names_only_routes, pack
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import claim, freeze, retired, year_of
from tests.test_activity_void_races import _client, live  # noqa: F401  (live: both databases)
from tests.test_pact_withdrawn_concurrency import before_first

LAND = dict(removal_category="land_based", method="afforestation", scope="1",
            quantification_method="stock_difference", expected_durability_years=40,
            monitoring_method="Annual plots, remeasured by the forester.",
            reversal_accounting="A buffer of a tenth, and a survey after each fire.",
            as_of_date="2025-12-31")
KG = ("gross_emissions_kg", "inventory_removals_kg", "reversed_kg", "net_removals_kg",
      "net_emissions_after_removals_kg")
NET = pytest.approx((18316, 7000, 1000, 6000, 12316))


def removal(o, period, tonnes, **kw):
    return o.ok(o.post("/removals", reporting_period_id=period, quantity_tco2e=tonnes,
                       **{**LAND, **kw}))["id"]


def burnt(o, period, removal_id, tonnes=1, **kw):
    return removal(o, period, tonnes, record_kind="reversal", reverses_record_id=removal_id, **kw)


def filed_year(live, *rows, name="Restated", serial="PURO-1"):  # noqa: F811
    """A filed year holding removals of 5 t and 2 t, 1 t of the first re-emitted, and 10 t of
    credits retired for it."""
    o = year_of(live, *rows, name=name)
    o.screen(o.p)
    first = removal(o, o.p, 5)
    o.records = [first, removal(o, o.p, 2, method="biochar"), burnt(o, o.p, first)]
    o.filed = o.run(o.p)
    retired(o, o.filed, 10, serial)
    freeze(o, o.p)
    return o


def two_alike(live, o, **kw):  # noqa: F811
    """Two removals of 5 t in period `o.p`, alike in every field, as rows stored before a
    second submission was refused may be."""
    first, alike = removal(o, o.p, 5, **kw), removal(o, o.p, 4, **kw)
    edit(live, lambda db: db.query(RemovalRecord).filter_by(id=alike).update(
        {"quantity_tco2e": 5.0, "submission_hash": None}))
    return first, alike


def carry(o, to, source=None):
    return o.post("/removals/carry", from_reporting_period_id=source or o.p,
                  reporting_period_id=to)


def held(o, period):
    """{id: record} of the period's live removals."""
    return {r["id"]: r for r in o.ok(o.get("/removals", limit=200))["items"]
            if r["reporting_period_id"] == period and r["voided_at"] is None}


def stated(o, run):
    r = o.report("removals", run_id=run)
    return tuple(r[k] for k in KG)


def test_a_restated_year_is_the_filed_one_with_its_credits_and_removals(live):  # noqa: F811
    o = filed_year(live)
    was = (pack(o, o.filed)["pack"]["content_hash"], o.report("removals", run_id=o.filed),
           o.report("neutrality", run_id=o.filed))
    assert stated(o, o.filed) == NET
    assert claim(o, o.filed) == pytest.approx((18.316, 10.0, 8.316))
    ledger = held(o, o.p)

    second = o.period("FY25 restated")
    o.screen(second)
    out = o.ok(carry(o, second))
    assert [c["filed_id"] for c in out["carried"]] == o.records
    assert (out["already_there"], out["voided_there"], out["others_there"]) == ([], [], [])
    a, b, reversal = (c["id"] for c in out["carried"])
    # The copy of the reversal re-emits the copy of the removal, not the filed year's.
    assert held(o, second)[reversal]["reverses_record_id"] == a
    assert set(held(o, second)) == {a, b, reversal}

    restated = o.run(second)
    r = o.report("removals", run_id=restated)
    assert (r["disclosure_ready"], stated(o, restated)) == (True, NET), r["blockers"]
    assert claim(o, restated) == pytest.approx((18.316, 10.0, 8.316))
    # The filed year is as it was filed.
    assert held(o, o.p) == ledger
    assert (pack(o, o.filed)["pack"]["content_hash"], o.report("removals", run_id=o.filed),
            o.report("neutrality", run_id=o.filed)) == was

    # Sent again, it changes nothing: the run still holds what the ledger does.
    again = o.ok(carry(o, second))
    assert again["carried"] == []
    assert [(x["filed_id"], x["id"]) for x in again["already_there"]] == list(
        zip(o.records, (a, b, reversal)))
    assert (set(held(o, second)), o.report("removals", run_id=restated)) == (
        {a, b, reversal}, r)


def test_a_copy_states_what_the_record_does(live):  # noqa: F811
    """Every column but whose period it is of and which record it stands for, and a sale with
    it: the copy of a removal sold as a credit is that removal, refused as sold in both years,
    and no second sale."""
    o = year_of(live)
    site = o.ok(o.post("/entities", name="Forest", accounting_category="subsidiary",
                       operational_control=True, equity_share_pct=60))["id"]
    sold = removal(o, o.p, 3, entity_id=site, storage_medium="biomass", uncertainty_pct=12.5,
                   monitoring_period_years=30, buffer_pct=10, vintage_year=2025, scope="3",
                   credit_registry="Verra", credit_serial_if_sold="VCS-77")
    filed = o.run(o.p)
    freeze(o, o.p)
    second = o.period("FY25 restated")
    (copy,) = o.ok(carry(o, second))["carried"]
    with live.Session() as db:
        def stands(i):
            row = db.get(RemovalRecord, i)
            return {c.key: getattr(row, c.key) for c in RemovalRecord.__table__.columns
                    if c.key not in ("id", "reporting_period_id", "created_at",
                                     "submission_hash", "stands_for_record_id", "carried")}
        assert stands(copy["id"]) == stands(sold)
        assert stands(sold)["credit_serial_if_sold"] == "VCS-77"
    for run, record in ((filed, sold), (o.run(second), copy["id"])):
        blockers = o.report("removals", run_id=run)["blockers"]
        assert [b for b in blockers if f"removal record {record} " in b and "VCS-77" in b
                and "double claim" in b], blockers
    # The register of credits is asked nothing by it: the serial is the buyer's to hold.
    buyer = live.org("Buyer")
    buyer.ok(buyer.post("/credits", registry="Verra", serial_number="VCS-77",
                        quantity_tco2e=3, credit_type="removal", vintage_year=2025))


@pytest.mark.parametrize("names", ["the new removal", "the filed one"])
def test_what_was_typed_in_again_is_not_counted_twice(live, names):  # noqa: F811
    """The 5 t and its reversal were typed in again, the reversal against either removal: the
    2 t alone is carried. Beside them stands a removal of 0.5 t the filed year does not hold,
    which stays, and is named: 7.5 t less 1 t is 6.5 t net."""
    o = filed_year(live)
    second = o.period("FY25 restated")
    a = removal(o, second, 5, monitoring_method="Plots, remeasured every year.")
    r = burnt(o, second, a if names == "the new removal" else o.records[0])
    extra = removal(o, second, 0.5, method="biochar")
    out = o.ok(carry(o, second))
    assert [c["filed_id"] for c in out["carried"]] == [o.records[1]]
    assert [(x["filed_id"], x["id"]) for x in out["already_there"]] == [
        (o.records[0], a), (o.records[2], r)]
    assert out["others_there"] == [extra]
    assert f"Removals {extra} of the period count beside the copies" in out["note"]
    assert stated(o, o.run(second)) == pytest.approx((18316, 7500, 1000, 6500, 11816))


def test_a_removal_voided_there_is_not_brought_back(live):  # noqa: F811
    """The 5 t was carried and voided as a mistake, its reversal first. Sent again, the call
    leaves both out and says so: 2 t stands. A reversal recorded since of what is voided there
    is left out with it. The record is real after all: it is recorded again by its own call,
    and is there from then on."""
    o = filed_year(live)
    second = o.period("FY25 restated")
    a, b, reversal = (c["id"] for c in o.ok(carry(o, second))["carried"])
    for i in (reversal, a):
        o.ok(o.post(f"/removals/{i}/void", {"reason": "Another landowner's forest."}))
    late = burnt(o, o.p, o.records[0], 0.25)
    out = o.ok(carry(o, second))
    assert out["carried"] == [] and set(held(o, second)) == {b}
    assert [(x["filed_id"], x["voided_id"]) for x in out["voided_there"]] == [
        (o.records[0], a), (o.records[2], reversal), (late, a)]
    assert "POST /removals" in out["note"]
    assert stated(o, o.run(second)) == pytest.approx((18316, 2000, 0, 2000, 16316))
    back = removal(o, second, 5)
    out = o.ok(carry(o, second))
    assert {"filed_id": o.records[0], "id": back} in out["already_there"]


def test_a_reversal_of_an_earlier_years_removal_still_names_it(live):  # noqa: F811
    o = year_of(live)
    before = o.period("FY24", "2024-01-01", "2024-12-31")
    planted = removal(o, before, 5, as_of_date="2024-12-31")
    burnt(o, o.p, planted)
    freeze(o, o.p)
    second = o.period("FY25 restated")
    (copy,) = o.ok(carry(o, second))["carried"]
    assert held(o, second)[copy["id"]]["reverses_record_id"] == planted


def test_two_records_alike_are_carried_as_two(live):  # noqa: F811
    """Two of one submission, stored before a second was refused, both count in the filed year
    (6a0c3e1d9b42 left the later with no submission hash). One is typed in again, and stands
    for one of them: the other is carried, once, and the year still holds 10 t."""
    o = year_of(live)
    first, alike = two_alike(live, o)
    filed = o.run(o.p)
    freeze(o, o.p)
    assert stated(o, filed)[1] == 10000.0
    second = o.period("FY25 restated")
    typed = removal(o, second, 5)
    out = o.ok(carry(o, second))
    assert ([c["filed_id"] for c in out["carried"]], out["already_there"]) == (
        [alike], [{"filed_id": first, "id": typed}])
    assert o.ok(carry(o, second))["carried"] == []
    assert stated(o, o.run(second))[1] == 10000.0


# --- refusals ---------------------------------------------------------------------------

@pytest.mark.parametrize("why, says", [
    ("target frozen", "is frozen and takes no new run"),
    ("source open", "is not frozen"),
    ("other dates", "is not over the same dates"),
    ("undated", "cannot be told to be over the same dates"),
])
def test_what_is_refused_says_why_and_writes_nothing(live, why, says):  # noqa: F811
    o = filed_year(live)
    dates = {"other dates": ("2025-01-01", "2025-12-30"), "undated": (None, None)}.get(
        why, ("2025-01-01", "2025-12-31"))
    second = o.ok(o.post("/reporting_periods", label="Second", **{
        k: v for k, v in zip(("start_date", "end_date"), dates) if v}))["id"]
    source = o.p
    if why == "undated":                    # both of them: two years that say no dates
        edit(live, lambda db: db.query(ReportingPeriod).filter_by(id=o.p).update(
            {"start_date": None, "end_date": None}))
    if why == "target frozen":
        freeze(o, second)
    if why == "source open":
        source, second = second, o.period("Third")
    before = o.ok(o.get("/removals", limit=200))
    r = carry(o, second, source)
    assert r.status_code == 409 and says in message(r), r.text
    assert o.ok(o.get("/removals", limit=200)) == before
    if why == "target frozen":              # and what it says to do, once it is done
        assert "Open another over the same dates (POST /reporting_periods)" in message(r)
        third = o.period("Third")
        source, target = named(message(carry(o, second)))
        assert (source, target) == (str(o.p), str(third))
        assert len(o.ok(carry(o, int(target), int(source)))["carried"]) == 3


@pytest.mark.parametrize("theirs", ["source", "target"])
def test_another_organisations_period_is_not_found(live, theirs):  # noqa: F811
    o = filed_year(live)
    other = filed_year(live, name="Other", serial="PURO-9")
    ids = {"source": o.p, "target": o.period("FY25 restated")}
    ids[theirs] = other.p if theirs == "source" else other.period("FY25 restated")
    r = carry(o, ids["target"], ids["source"])
    missing = carry(o, *((ids["target"], 10 ** 9) if theirs == "source"
                         else (10 ** 9, ids["source"])))
    assert r.status_code == missing.status_code == 404
    assert message(r) == message(missing)
    assert held(o, ids["target"]) == held(other, ids["target"]) == {}


# --- at the same moment -------------------------------------------------------------------

def _aside(call):
    """`call` in a thread of its own, given a moment to finish: (thread, what it answered, and
    whether it was still waiting then)."""
    out = []
    t = threading.Thread(target=lambda: out.append(call()))
    t.start()
    t.join(1)
    return t, out, not out


@pytest.mark.parametrize("meanwhile", ["carried", "typed in", "frozen", "withdrawn"])
def test_one_removal_is_carried_once_whatever_is_sent_meanwhile(live, meanwhile):  # noqa: F811
    """Held before its first write, the carry meets another request: the same carry, one of
    the removals typed in, the freeze of the period, or the withdrawal of the entity they are
    of, their filed records voided first. Two alike among the records, so that the unique
    submission hash alone does not decide it: 5 t twice."""
    o = year_of(live)
    entity = {} if meanwhile != "withdrawn" else {"entity_id": o.ok(o.post(
        "/entities", name="Forest", accounting_category="subsidiary",
        operational_control=True))["id"]}
    records = two_alike(live, o, **entity)
    freeze(o, o.p)
    second = o.period("FY25 restated")

    def post(path, body=None, **params):
        return _client().post(path, headers=o.h, params=params, json=body)

    def withdrawn():
        why = {"reason": "Another landowner's forest."}
        for i in records:
            assert post(f"/removals/{i}/void", why).status_code == 200
        return post(f"/entities/{entity['entity_id']}/withdraw", why)
    calls = {
        "carried": lambda: post("/removals/carry", from_reporting_period_id=o.p,
                                reporting_period_id=second),
        "typed in": lambda: post("/removals", reporting_period_id=second, quantity_tco2e=5,
                                 **LAND),
        "frozen": lambda: post(f"/reporting_periods/{second}/freeze"), "withdrawn": withdrawn}
    with before_first(live.engine, "INSERT INTO REMOVAL_RECORDS",
                      lambda: _aside(calls[meanwhile])) as fired:
        r = carry(o, second)
    (thread, answered, waited), = fired
    thread.join(60)
    assert r.status_code == 200 and not thread.is_alive(), r.text
    # All wait for this one, but a removal typed in on PostgreSQL. The entity then has the
    # copies attributed to it, and is not withdrawn from under them.
    assert waited or meanwhile == "typed in"
    assert answered[0].status_code in {"typed in": (200, 409), "withdrawn": (409,)}.get(
        meanwhile, (200,)), answered[0].text
    assert [x["quantity_tco2e"] for x in held(o, second).values()] == [5.0, 5.0], (
        r.text, answered[0].text)


def test_a_carry_overtaken_every_time_says_to_send_it_again(live, monkeypatch):  # noqa: F811
    """On PostgreSQL alone: on SQLite nothing is written while the carry holds its lock."""
    if live.engine.dialect.name != "postgresql":
        pytest.skip("a write waits for the carry")
    monkeypatch.setattr(restated_removals, "_TRIES", 1)
    o = filed_year(live)
    second = o.period("FY25 restated")
    with before_first(live.engine, "INSERT INTO REMOVAL_RECORDS",
                      lambda: removal(o, second, 5)) as typed:
        r = carry(o, second)
    assert r.status_code == 409 and "send the call again" in message(r), r.text
    assert set(held(o, second)) == set(typed)
    assert len(o.ok(carry(o, second))["carried"]) == 2 and len(held(o, second)) == 3


# --- the texts that send a reader to the new period ------------------------------------------

LATE = ("2025-11-01", "gas", "", "Boiler", 20_000, "kWh", "GB")
CARRY = r"POST /removals/carry\?from_reporting_period_id=(\d+)&reporting_period_id=( the new|\d+)"


def stale(o, run):
    (text,) = [b for b in o.report("removals", run_id=run)["blockers"] if "STALE" in b]
    return text


def named(text):
    """(source, target) of the call to carry removals the text names."""
    assert "POST /removals/carry" in text, text
    names_only_routes(text)
    return re.search(CARRY, text).groups()


def test_a_filed_run_overtaken_by_a_late_bill_says_to_carry_its_removals(live):  # noqa: F811
    """A bill of 20,000 kWh comes in after the year was filed: 21.9792 t, less the 6 t net of
    the filed year's removals, is 15.9792 t. Every id is the text's own."""
    o = filed_year(live)
    o.upload([LATE], "late.csv")
    text = stale(o, o.filed)
    assert named(text) == (str(o.p), " the new"), text
    assert text.index("/scope3/declarations") < text.index("/removals/carry") < text.index(
        "/calculate/run")
    second = o.period("FY25 restated")
    source, target = named(stale(o, o.filed))
    assert (source, target) == (str(o.p), str(second))
    o.screen(int(target))
    assert "/scope3/declarations" not in stale(o, o.filed)
    o.ok(carry(o, int(target), int(source)))
    text = stale(o, o.filed)
    assert "/removals/carry" not in text, text              # it holds them all
    run = compute(o, text)
    assert stated(o, run) == pytest.approx((21979.2, 7000, 1000, 6000, 15979.2))
    assert claim(o, run) == pytest.approx((21.9792, 10.0, 11.9792))
    assert f"Run #{run} is a sound, current" in stale(o, o.filed)
    assert "/removals/carry" not in stale(o, o.filed)


def test_a_restatement_computed_without_them_is_offered_with_the_call(live):  # noqa: F811
    o = filed_year(live)
    o.upload([LATE], "late.csv")
    second = o.period("FY25 restated")
    o.screen(second)
    without = o.run(second)
    text = stale(o, o.filed)
    assert f"Run #{without} is a sound, current" in text
    source, target = named(text)
    o.ok(carry(o, int(target), int(source)))
    run = compute(o, text)
    assert stated(o, run) == pytest.approx((21979.2, 7000, 1000, 6000, 15979.2))
    assert f"Run #{run} is a sound, current" in stale(o, o.filed)


@pytest.mark.parametrize("why", ["no removals", "voided since", "voided there",
                                 "restatement frozen", "no dates"])
def test_the_call_is_named_only_where_there_is_something_to_carry(live, why):  # noqa: F811
    o = year_of(live)
    if why != "no removals":
        kept = removal(o, o.p, 5)
    run = o.run(o.p)
    freeze(o, o.p)
    o.upload([LATE], "late.csv")
    void = {"reason": "Another landowner's forest."}
    if why == "voided since":
        o.ok(o.post(f"/removals/{kept}/void", void))
    if why == "no dates":                   # no period can be over the same: it is refused
        assert "/removals/carry" in stale(o, run)
        edit(live, lambda db: db.query(ReportingPeriod).filter_by(id=o.p).update(
            {"start_date": None}))
    if why in ("no removals", "voided since", "no dates"):
        assert "/removals/carry" not in stale(o, run)       # no period to restate it in yet
    second = o.period("FY25 restated")
    if why == "voided there":
        assert "/removals/carry" in stale(o, run)
        (copy,) = o.ok(carry(o, second))["carried"]
        o.ok(o.post(f"/removals/{copy['id']}/void", void))
    if why == "restatement frozen":     # it takes no removal now, so the call is for a third
        o.run(second)
        freeze(o, second)
        assert named(stale(o, run)) == (str(o.p), " the new")
        return
    assert "/removals/carry" not in stale(o, run)

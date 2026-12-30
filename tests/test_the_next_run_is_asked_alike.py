"""The run a text asks for is the one it replaces, computed again: up to the same day, under one
GWP set, with what was stated under the other, and of the same period.

Measured on 842c86d4, each text followed word for word: the rate asked for was of another year
than the run converts at, and the text came back for ever; a run cut off on 30 June was to be
replaced by one cut off at the year's end, 1,500 kg financed by 3,000; a run under AR5 computed
under AR6 lost its certificate, 3,600 kg for 1,699.72; and the wood's missing CO2 was to be put
right by a computation of no period, which counted last year's electricity as well.
"""
import re

import pytest

from app.models import ActivityRecord, EmissionFactor
from tests.recompute_cases_util import GRID, figure, names_every_computation, remove, said
from tests.recompute_pairs_cases_util import (CUT, G, LAST, REDUCED, esrs, gri, publish, target,
                                              two_years)
from tests.recompute_scope2_cases_util import (MARKET, bound_to, mix, own_rates,
                                               state_our_own)
from tests.refusal_cases_util import (FACTS, ODD, POSITION, POWER, WHY, compute, edit,
                                      names_only_routes, numbered, org)
from tests.report_gates_util import ADMIN, EQUITY, METHOD, seeded  # noqa: F401
from tests.test_a_pair_is_put_right_under_one_set import PRICED, VINTAGE, under
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_recompute_pairs_names_its_calls import at, parts, text_of

AR5 = GRID["AR5"]


def asked(text):
    """The text, whose every call is one the API has, and whose every computation has one."""
    assert text, "the report does not say it"
    names_only_routes(text)
    names_every_computation(text)
    return text


# --- up to the same day -------------------------------------------------------------------

def held(o, *days, **stated):
    """A position of 100 of 1,000 of an investee's 15 t, 1,500 kg, on each of `days`."""
    for day in days:
        o.ok(o.post("/finance/positions", as_of_date=day,
                    **{**POSITION, "investee_name": day, **stated}))


def test_a_rate_is_asked_for_of_the_year_the_run_converts_at(live):  # noqa: F811
    """A year from April 2024, cut off on 31 December: the rate is 2024's, not 2025's."""
    o = org(live, ("2024-08-15", *POWER[1:]))
    p = o.period("Apr-Mar", "2024-04-01", "2025-03-31")
    o.screen(p)
    o.ok(o.post("/scope3/declarations", {"method_description": METHOD}, reporting_period_id=p,
                category=15, status="included", gross_exposure_total=32000,
                gross_exposure_currency="JPY"))
    held(o, "2024-09-30")
    run = o.ok(o.post("/calculate/run", reporting_period_id=p,
                      financed_as_of="2024-12-31"))["run"]["id"]
    text = asked(said(o, run, "scope3_inventory", "no EUR->JPY FX rate"))
    base, quoted, year = re.search(
        r"base_currency=(\w+)&quote_currency=(\w+)&year=(\d+)&rate=\)", text).groups()
    assert (base, quoted, year) == ("EUR", "JPY", "2024"), text
    o.ok(o.c.post("/reference/fx_rates", headers={"X-Admin-Key": ADMIN}, params={
        "base_currency": base, "quote_currency": quoted, "year": year, "rate": 160}))
    again = compute(o, text)
    assert said(o, again, "scope3_inventory", "FX rate") is None
    assert figure(o, again, "financed_co2e") == figure(o, run, "financed_co2e") == 1500


@pytest.mark.parametrize("ask, kept", (
    ({"financed_as_of": "2025-06-30"}, 1500),            # one of the two positions
    ({"financed_include_scope3": False}, 3000)), ids=("another day", "without their Scope 3"))
def test_a_run_asked_otherwise_is_not_offered_in_its_place(live, ask, kept):  # noqa: F811
    """Of 1,500 kg on 30 June and as much on 31 December; with 40 t of Scope 3 each, 4,000 kg
    more. A bill came in late, and the run computed since was asked for neither."""
    o = org(live)
    more = {"investee_scope3_tco2e": 40} if "financed_include_scope3" in ask else {}
    held(o, "2025-06-30", "2025-12-31", **more)
    run = o.ok(o.post("/calculate/run", reporting_period_id=o.p, **ask))["run"]["id"]
    assert figure(o, run, "financed_co2e") == kept
    o.upload([("2025-03-15", "electricity", "", "Late", 100, "kWh", "GB")], name="late.csv")
    whole = o.run(o.p)
    assert figure(o, whole, "financed_co2e") > kept
    text = asked(said(o, run, "scope3_inventory", "run is STALE"))
    assert f"#{whole}" not in text, text
    again = compute(o, text)
    assert figure(o, again, "financed_co2e") == kept
    # That one is asked alike, and is offered from then on; so is the whole for the whole.
    assert f"Run #{again} is a sound" in said(o, run, "scope3_inventory", "run is STALE")
    o.upload([("2025-04-15", "electricity", "", "Later", 100, "kWh", "GB")], name="later.csv")
    assert f"Run #{o.run(o.p)} is a sound" in said(o, whole, "scope3_inventory", "run is STALE")


# --- under one GWP set, with what was stated under the other -------------------------------

def state(o, gwp_set, year=2025, **what):
    return o.ok(o.post("/market_instruments", gwp_set=gwp_set, market="GB", **{
        "start_date": f"{year}-01-01", "end_date": f"{year}-12-31", **what}))["id"]


OUR_RATE = dict(instrument_type="residual_mix", kg_co2e_per_kwh=0.6)
BOUGHT = dict(instrument_type="rec", kg_co2e_per_kwh=0, coverage_kwh=4000)


def test_ar6_is_asked_for_with_what_was_stated_under_ar5(live):  # noqa: F811
    """10,000 kWh, 4,000 of them certified and the rest at 0.60: 3,600 kg under either."""
    o = org(live)
    ids = [state(o, "AR5", **BOUGHT), state(o, "AR5", **OUR_RATE)]
    run = under(o, "AR5", o.p)
    without = o.run(o.p)                                # 1,699.72 kg, and sound
    text = asked(said(o, run, "issb_s2", "expects the latest IPCC GWP"))
    assert f"#{without}" not in text and numbered(text, "tate instruments") == ids, text
    for what in (BOUGHT, OUR_RATE):
        state(o, "AR6", **what)
    again = compute(o, text)
    assert figure(o, again, MARKET) == pytest.approx(3600) == figure(o, run, MARKET)
    now = said(o, run, "issb_s2", "expects the latest IPCC GWP")
    assert f"Run #{again} is a sound" in now and "/market_instruments" not in now, now


@pytest.mark.parametrize("way", (publish, state_our_own), ids=("published", "our own"))
def test_a_rate_of_half_a_year_is_not_asked_for_over_the_whole(live, way):  # noqa: F811
    """9,000 kWh in April at our own 0.60, stated to 30 June, and 10,000 in August at the
    published 0.30, both under AR5: 5,400 and 3,000 kg."""
    o = org(live, ODD, ("2025-08-15", *POWER[1:]))
    ours = {**OUR_RATE, "end_date": "2025-06-30"}
    held_under = state(o, "AR5", **ours)
    mix(o, gwp_set="AR5")
    run = under(o, "AR5", o.p)
    assert figure(o, run, MARKET) == pytest.approx(5400 + 3000)
    text = asked(said(o, run, "issb_s2", "expects the latest IPCC GWP"))
    assert numbered(text, "tate instruments") == [held_under]
    assert [(q["start_date"], q["end_date"]) for q in own_rates(text)] == [
        ("2025-07-01", "2025-12-31")], text
    state(o, "AR6", **ours)
    way(o, text)
    assert figure(o, compute(o, text), MARKET) == pytest.approx(5400 + 3000)


@pytest.mark.parametrize("half", (False, True), ids=("the whole year", "half of it"))
def test_a_rate_to_be_stated_again_is_not_asked_for_twice(live, half):  # noqa: F811
    """2024 is priced at a rate of our own under AR5, 2025 at the grid's under AR6. What 2024
    has is stated again under AR6, and a rate asked for only of the days it has none for."""
    o = two_years(live)
    ours = {**OUR_RATE, **({"end_date": "2024-06-30"} if half else {})}
    held_under = state(o, "AR5", 2024, **ours)
    runs = {"base": under(o, "AR5", o.last), "current": o.run(o.p)}
    todo = parts(asked(text_of(esrs(o, runs), PRICED)), runs)
    assert numbered(todo["base"], "tate instruments") == [held_under]
    state(o, "AR6", 2024, **ours)
    days = [(q["start_date"], q["end_date"]) for q in own_rates(todo["base"])]
    assert days == [("2024-07-01", "2024-12-31")] * half, todo
    for does in todo.values():
        for call in own_rates(does):
            o.ok(o.post("/market_instruments", **{**call, "kg_co2e_per_kwh": 0.6}))
    runs = {which: compute(o, does) for which, does in todo.items()}
    body = gri(o, runs)
    assert (text_of(body, PRICED), text_of(body, VINTAGE)) == (None, None)
    assert at(body, REDUCED) == pytest.approx((8 - 10) * 0.6)


def test_two_runs_of_two_sets_are_told_which_to_compute(live):  # noqa: F811
    """The base run under AR5 has 5,000 of its 8,000 kWh certified."""
    o = two_years(live)
    held_under = state(o, "AR5", 2024, **{**BOUGHT, "coverage_kwh": 5000})
    runs = {"base": under(o, "AR5", o.last), "current": o.run(o.p)}
    todo = parts(asked(text_of(gri(o, runs), VINTAGE)), runs)
    assert set(todo) == {"base"} and "gwp_set=AR6" in todo["base"], todo
    assert numbered(todo["base"], "tate instruments") == [held_under]
    state(o, "AR6", 2024, **{**BOUGHT, "coverage_kwh": 5000})
    was, runs["base"] = dict(runs), compute(o, todo["base"])
    body = gri(o, runs)
    assert text_of(body, VINTAGE) is None
    assert at(body, CUT) == pytest.approx(round((8 - 10) * G, 6))
    assert figure(o, runs["base"], MARKET) == pytest.approx(3000 * G)
    now = parts(text_of(gri(o, was), VINTAGE), was)["base"]
    assert f"Run #{runs['base']} is a sound" in now and f"base_run_id={runs['base']}" in now


@pytest.mark.parametrize("read", (gri, target("1+2")), ids=("gri", "sbti"))
def test_days_that_were_mistyped_are_corrected_for_two_runs_of_one_set(live, read):  # noqa: F811
    """A plant held throughout, stated to have joined in July 2024; 2024 is under AR5, with a
    certificate of its own set."""
    o = two_years(live)
    plant = o.ok(o.post("/entities", name="Plant", accounting_category="subsidiary",
                        **FACTS, effective_from="2024-07-01"))["id"]
    o.ok(o.post("/activities/entity", entity_id=plant, activity_ids=",".join(
        str(a["id"]) for a in o.ok(o.get("/activities"))["items"])))
    held_under = state(o, "AR5", 2024, **BOUGHT)
    runs = {"base": under(o, "AR5", o.last), "current": o.run(o.p)}
    text = asked(text_of(read(o, runs), "joined or left the organisational boundary"))
    way = text[text.index("If they are wrong"):]
    assert numbered(way, "state instruments") == [held_under], way
    asked_of = re.findall(r"with reporting_period_id=(\d+) and gwp_set=(\w+)", way)
    assert asked_of == [(str(o.last), "AR6"), (str(o.p), "AR6")], way
    o.ok(o.post(f"/entities/{plant}/correct", {"reason": WHY, "effective_from": None}))
    state(o, "AR6", 2024, **BOUGHT)
    base, current = (under(o, gwp_set, period) for period, gwp_set in asked_of)
    body = read(o, {"base": base, "current": current})
    assert (text_of(body, "joined or left"), text_of(body, VINTAGE)) == (None, None)
    assert figure(o, base, MARKET) == pytest.approx(4000 * G)


# --- of the same period, over the same rows ------------------------------------------------

WOOD = "bioenergy,wood pellets,kg,0.05,0.05,GB,2025"
PELLETS = ("2025-02-15", "bioenergy", "wood pellets", "wood pellets", 1000, "kg", "GB")
SUMMARY = "biogenic_co2e_separate"


def test_the_pool_is_stated_by_a_run_of_the_same_period(live):  # noqa: F811
    """1,000 kg of pellets at 1.7 kg of biogenic CO2, and 10,000 kWh; 8,000 kWh of 2024 are on
    file too, which a run of no period counts."""
    o = org(live)
    bound_to(o, live, WOOD + "\n", PELLETS)
    o.upload([LAST], name="last.csv")
    run = under(o, "AR5", o.p)
    text = asked(said(o, run, "summary", "so the separately reported pool cannot be stated"))
    pellets = next(a["id"] for a in o.ok(o.get("/activities"))["items"]
                   if a["category"] == "bioenergy")
    assert numbered(text, "bind each of activities") == [pellets]
    pack = o.ok(o.get("/assurance/evidence_pack", run_id=run))
    filed = pack["sections"]["1_inventory_statement"]["biogenic_co2e_reason"]
    assert filed.endswith("then recompute (POST /calculate/run).")      # as it was hashed
    [beside] = [r["remedy"] for r in pack["current_state"]["remedies"] if r["says"] == filed]
    assert text.endswith(beside + ".")

    live.load_factors("category,subcategory,unit,value,kg_co2,geography,year,kg_co2_biogenic\n"
                      + WOOD + ",1.7\n")
    with live.Session() as db:
        new = max(f.id for f in db.query(EmissionFactor).filter_by(subcategory=PELLETS[2]))
    o.ok(o.post(f"/mappings/{pellets}/override", factor_id=new))
    bound = said(o, run, "summary", "so the separately reported pool cannot be stated")
    assert "/mappings/" not in bound, bound              # that is done
    again = compute(o, asked(bound))
    assert figure(o, again, SUMMARY) == pytest.approx(1700)
    assert figure(o, again, "scope2.location_based") == pytest.approx(10000 * AR5)
    for report in ("summary", "secr", "esrs_e1", "gri", "issb_s2", "cdp", "uncertainty"):
        now = said(o, run, report, "so the separately reported pool cannot be stated")
        assert f"Run #{again} is a sound" in now, (report, now)


def test_a_late_removal_is_recorded_again_for_its_entity(live):  # noqa: F811
    """5 t and 10 t of a 40 % venture, the 10 t dated after the year: 6,000 kg once they are
    recorded with their day, and 12,000 where the entity is left out."""
    o = org(live)
    o.consolidate("equity_share", EQUITY)
    jv = o.ok(o.post("/entities", name="JV", accounting_category="associate", **FACTS))["id"]
    remove(o, 5, entity_id=jv)
    late = [remove(o, 10, "2026-02-28", entity_id=jv), remove(o, 1, "2026-02-27")]
    text = asked(said(o, o.run(o.p), "removals", "no run of it counts"))
    assert numbered(text, "oid removals") == late
    assert f"and entity_id={jv} for {late[0]})" in text and "all else it states" in text, text
    for rid in late:
        o.ok(o.post(f"/removals/{rid}/void", {"reason": WHY}))
    remove(o, 10, "2025-12-01", entity_id=jv)
    remove(o, 1, "2025-12-02")
    assert o.report("removals", run_id=compute(o, text))["net_removals_kg"] == 6000 + 1000


def test_an_entity_there_is_not_is_not_declared_again(live):  # noqa: F811
    """An older row names entity 9999, and is in furlongs; its series is still said."""
    o = org(live, POWER, ODD)
    annex = next(a["id"] for a in o.ok(o.get("/activities"))["items"]
                 if a["description"] == ODD[3])
    o.ok(o.post("/activities/series_key", series_key="annex", activity_ids=annex))
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=annex).update(
        {"unit": "furlong", "entity_id": 9999}))
    text = asked(said(o, o.run(o.p), "removals", "run is PARTIAL"))
    assert "9999" not in text and "series_key=annex" in text, text

"""A text that says to compute a run again says how: the call, for that run, and what must be
put right before it.

Measured on 59c95f48 with 10,000 kWh of electricity and 500 kWh no factor was bound to: the
removals statement was refused with "Fix the excluded activities and recompute the run", which
names no activity and no call. A bare POST /calculate/run computes a run of no period, and one
of the period leaves the 500 kWh out again.

Each case below reads its text over HTTP, does what it says with the ids and parameters it
prints and no others, and holds the new run to the figure worked out by hand beside the case.
Over an open period under AR6, and one frozen since under AR5; on SQLite and on PostgreSQL.
"""
import re

import pytest

from app.models import EmissionFactor
from tests import recompute_reports_cases_util as reports
from tests import recompute_scope2_cases_util as scope2
from tests.recompute_cases_util import (COPIED, GRID, INTEGRITY, REMOVALS, figure,
                                         names_every_computation, open_again, said)
from tests.refusal_cases_util import calls, compute, names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

CASES = {**INTEGRITY, **REMOVALS, **scope2.SCOPE_2, **scope2.SCOPES, **reports.ENERGY,
         **reports.COVERAGE}


def refused(live, case, gwp_set="AR6", scoped=True):  # noqa: F811
    o = case.setup(live)
    run = o.ok(o.post("/calculate/run", gwp_set=gwp_set, **(
        {"reporting_period_id": o.p} if scoped else {})))["run"]["id"]
    if case.after:
        case.after(live, o, run)
    return o, run


def holds(o, run, case, gwp_set="AR6"):
    for path, by_hand in case.figures.items():
        assert figure(o, run, path) == pytest.approx(by_hand(GRID[gwp_set])), path


@pytest.mark.parametrize("frozen", (False, True), ids=("open", "frozen"))
@pytest.mark.parametrize("case", CASES)
def test_the_text_followed_to_the_letter_clears_the_refusal(live, case, frozen):  # noqa: F811
    c = CASES[case]
    gwp_set = c.gwp_sets[frozen]
    o, run = refused(live, c, gwp_set)
    if frozen:
        o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    text = said(o, run, c.report, c.words)
    names_only_routes(text)
    names_every_computation(text)
    o.fresh = open_again(o, text) if frozen else o.p
    c.act(o, text)

    # Once done, a step is not asked for again: the computation is all that is left.
    left = said(o, run, c.report, c.words)
    assert calls(left) == [("POST", "/calculate/run")], left
    if frozen:
        text = left
        assert f"reporting_period_id={o.fresh} and gwp_set={gwp_set}" in left
    again = compute(o, text)
    made = o.ok(o.get("/results/summary", run_id=again))["run"]
    assert (made["reporting_period_id"], made["gwp_set"]) == (o.fresh, gwp_set)
    assert said(o, again, c.report, c.words) is None
    holds(o, again, c, gwp_set)
    assert f"Run #{again} is a sound, current" in said(o, run, c.report, c.words)


@pytest.mark.parametrize("case", {**INTEGRITY, **scope2.SCOPE_2, **scope2.SCOPES})
def test_a_run_of_no_period_is_computed_again_as_one(live, case):  # noqa: F811
    c = CASES[case]
    if case == "no day":
        pytest.skip("a run of no period prices a row that has no day")
    o, run = refused(live, c, scoped=False)
    text = said(o, run, c.report, c.words)
    names_only_routes(text)
    names_every_computation(text)
    assert "POST /calculate/run with gwp_set=AR6)" in text
    c.act(o, text)
    again = compute(o, text)
    assert said(o, again, c.report, c.words) is None
    holds(o, again, c)


def test_a_removal_stored_twice_is_voided_once(live):  # noqa: F811
    """5 t recorded once and counted twice is 10 t: 5 t in the run computed after the void."""
    o, run = refused(live, COPIED)
    assert figure(o, run, "removals_co2e_separate") == pytest.approx(10000)
    text = said(o, run, COPIED.report, COPIED.words)
    names_only_routes(text)
    COPIED.act(o, text)
    again = compute(o, text)
    assert said(o, again, COPIED.report, COPIED.words) is None
    holds(o, again, COPIED)


def test_a_catalogue_of_one_other_vintage_is_computed_under_it(live):  # noqa: F811
    """A total stated under AR5 alone prices nothing under AR6, and there is no other factor
    to bind: 1,000 kWh at 0.5 kg = 500 kg, in a run under AR5."""
    o = live.org("Vintage")
    o.consolidate()
    o.p = o.period()
    live.load_factors("category,subcategory,unit,value,gwp_set,geography,year\n"
                      "electricity,annex,kWh,0.5,AR5,GB,2025\n")
    o.upload([("2025-02-15", "electricity", "annex", "Annex", 1000, "kWh", "GB")])
    (row,) = o.ok(o.get("/activities"))["items"]
    with live.Session() as db:
        annex = db.query(EmissionFactor.id).filter_by(source="TEST_LOADER").one()[0]
    o.ok(o.post(f"/mappings/{row['id']}/override", factor_id=annex))
    text = said(o, o.run(o.p), "removals", "run is PARTIAL")
    names_only_routes(text)
    instead = re.search(r"gwp_set=(\w+) in place of AR6 below", text)[1]
    again = compute(o, text, gwp_set=instead)
    assert said(o, again, "removals", "run is PARTIAL") is None
    assert figure(o, again, "total_co2e") == pytest.approx(500)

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

from app.models import ActivityRecord, EmissionFactor
from tests import recompute_reports_cases_util as reports
from tests import recompute_scope2_cases_util as scope2
from tests.recompute_cases_util import (COPIED, GRID, INTEGRITY, REMOVALS, figure,
                                         names_every_computation, open_again, said)
from tests.refusal_cases_util import (FACTS, POWER, WASTE, calls, compute, edit,
                                      names_only_routes, org)
from tests.report_gates_util import EQUITY, METHOD, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

CASES = {**INTEGRITY, **REMOVALS, **scope2.SCOPE_2, **scope2.SCOPES, **reports.ENERGY,
         **reports.COVERAGE, **reports.SCREEN}


def refused(live, case, gwp_set="AR6", scoped=True):  # noqa: F811
    o = case.setup(live)
    run = o.ok(o.post("/calculate/run", gwp_set=gwp_set, **(
        {"reporting_period_id": o.p} if scoped else {})))["run"]["id"]
    if case.after:
        case.after(live, o, run)
    return o, run


def asked_now(o, run, case):
    """The refusal once its steps are done, or, of a report that refuses a stale run before
    all else, that the data has moved from under it."""
    return (said(o, run, case.report, case.words)
            or said(o, run, case.report, "run is STALE"))


def stamp(o, run):
    """The hash the run was filed under. The words it covers are those of 59c95f48; a text
    served beside them changes as its steps are done, so one that got in would move it."""
    return o.ok(o.get("/assurance/evidence_pack", run_id=run))["pack"]["content_hash"]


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
    filed = stamp(o, run)
    o.fresh = open_again(o, text, getattr(o, "included", ())) if frozen else o.p
    c.act(o, text)

    # Once done, a step is not asked for again: the computation is all that is left.
    left = asked_now(o, run, c)
    assert calls(left) == [("POST", "/calculate/run")], left
    if frozen:
        text = left
        assert f"reporting_period_id={o.fresh} and gwp_set={gwp_set}" in left
    again = compute(o, text)
    made = o.ok(o.get("/results/summary", run_id=again))["run"]
    assert (made["reporting_period_id"], made["gwp_set"]) == (o.fresh, gwp_set)
    assert said(o, again, c.report, c.words) is None
    holds(o, again, c, gwp_set)
    assert f"Run #{again} is a sound, current" in asked_now(o, run, c)
    assert stamp(o, run) == filed


@pytest.mark.parametrize("case", {**INTEGRITY, **scope2.SCOPE_2, **scope2.SCOPES})
def test_a_run_of_no_period_is_computed_again_as_one(live, case):  # noqa: F811
    c = CASES[case]
    if case == "no day":
        pytest.skip("a run of no period prices a row that has no day")
    o, run = refused(live, c, scoped=False)
    text = said(o, run, c.report, c.words)
    names_only_routes(text)
    names_every_computation(text)
    assert "POST /calculate/run with gwp_set=AR6, and with a reporting_period_id where" in text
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


@pytest.mark.parametrize("gwp_set", ("AR6", "AR5"))
def test_a_disclosure_of_a_period_says_how_a_run_of_one_is_computed(live, gwp_set):  # noqa: F811
    """"Create a reporting period and recompute the run against it": 10,000 kWh of 2025 and
    4,000 of 2024 are 14,000 in a run of no period, and 10,000 in the run of 2025."""
    o = org(live, POWER, ("2024-05-15", *POWER[1:4], 4000, *POWER[5:]))
    run = o.ok(o.post("/calculate/run", gwp_set=gwp_set))["run"]["id"]
    assert figure(o, run, "total_co2e") == pytest.approx(14000 * GRID[gwp_set])
    words = "is NOT scoped to a reporting period"
    texts = {report: said(o, run, report, words) for report in ("esrs_e1", "secr", "esos")}
    assert None not in texts.values(), texts
    for text in texts.values():
        names_only_routes(text)
        names_every_computation(text)
    again = compute(o, texts["secr"], reporting_period_id=o.p)
    assert [r for r in texts if said(o, again, r, words)] == []
    assert figure(o, again, "total_co2e") == pytest.approx(10000 * GRID[gwp_set])


def test_a_scope_3_statement_of_a_run_of_no_period_asks_for_a_run_of_one(live):  # noqa: F811
    """1,000 kg of waste given Category 5, in a run of no period: a screen is of a period, so
    the run holds no decision to measure the 5 % test on, and one from before the categories
    no statement either. Each says to compute a run of a period, and that run has 0.48 t."""
    o = org(live, WASTE)
    (row,) = o.ok(o.get("/activities"))["items"]
    o.ok(o.post("/activities/ghgp-categories", ghgp_category=5, activity_ids=str(row["id"])))
    o.ok(o.post("/scope3/declarations", {"method_description": METHOD}, category=5,
                reporting_period_id=o.p, status="included"))
    run = o.run(None)
    texts = {"sbti_v2": said(o, run, "sbti_v2", "cannot be shown to sit below 5%")}
    reports.before("ghgp_standard_version")(live, o, run)
    texts["scope3_inventory"] = said(o, run, "scope3_inventory",
                                     "It has no Scope 3 completeness statement")
    for report, text in texts.items():
        assert text, report
        names_only_routes(text)
        names_every_computation(text)
        again = compute(o, text, reporting_period_id=o.p)
        assert said(o, again, report, "cannot be shown to sit") is None
        assert said(o, again, report, "It has no Scope 3 completeness") is None
        assert figure(o, again, "scope3_ghgp.categories.5.tco2e") == pytest.approx(0.48)


def test_a_run_refused_over_an_infinite_figure_names_the_run_that_was_asked_for(live):  # noqa: F811
    """1,000 L of diesel was filed, and the row's quantity is 1e308 now. "Compute the run
    again" named no call, and a bare one is a run of no period. 4 L in the row's place, at
    2.67572 kg/L, is 10.70288 kg."""
    diesel = ("2025-04-15", "diesel", "", "HQ", 1000, "L", "GB")
    o = org(live, diesel)
    o.run(o.p)
    (row,) = o.ok(o.get("/activities"))["items"]
    edit(live, lambda db: db.query(ActivityRecord).update({"quantity": 1e308}))
    r = o.post("/calculate/run", reporting_period_id=o.p, gwp_set="AR6")
    text = r.text
    assert r.status_code == 422 and f"void it with POST /activities/{row['id']}/void" in text, text
    assert f"(POST /calculate/run with reporting_period_id={o.p} and gwp_set=AR6)" in text
    o.ok(o.post(f"/activities/{row['id']}/void", {"reason": "A slipped exponent."}))
    o.upload([(*diesel[:4], 4, *diesel[5:])])
    assert figure(o, compute(o, text), "total_co2e") == pytest.approx(4 * 2.67572)


# --- a write a run reads says how one is computed again ------------------------------------

def test_a_write_a_run_reads_says_how_one_is_computed_again(live):  # noqa: F811
    """Eight writes ended with "Recompute the run", and one with "then recompute". A route
    knows no run, so what it names is the call and what the call is to say.

    1,000 kg of waste at 0.480 kg/kg is 480 kg, 40 % of it the organisation's: 192 kg in Cat 5
    of the run computed as the screen's own note says to, once all of them are written."""
    o = org(live, POWER, WASTE)
    run = o.run(o.p)
    waste = next(a["id"] for a in o.ok(o.get("/activities"))["items"] if a["category"] == "waste")
    site = o.ok(o.post("/entities", name="Site", accounting_category="subsidiary", **FACTS))
    notes = {
        "removals": o.ok(o.post("/removals", removal_category="technological", method="dac",
                                scope="1", quantity_tco2e=5, quantification_method="metered",
                                reporting_period_id=o.p, as_of_date="2025-06-01")),
        "consolidation": o.consolidate("equity_share", EQUITY),
        "entity": site,
        "of an entity": o.ok(o.post("/activities/entity", entity_id=site["id"],
                                    activity_ids=str(waste))),
        "days": o.ok(o.post("/activities/coverage_window", coverage_start="2025-03-01",
                            coverage_end="2025-03-31", activity_ids=str(waste))),
        "scope": o.ok(o.post("/activities/scope", scope=3, activity_ids=str(waste))),
        "category": o.ok(o.post("/activities/ghgp-categories", ghgp_category=5,
                                activity_ids=str(waste))),
        "profile": o.ok(o.post("/organisations/profile", employees=5)),
    }
    for what, made in notes.items():
        names_every_computation(made["note"])
        assert "compute the run again (POST /calculate/run with its reporting_period_id and " \
               "gwp_set)" in made["note"], (what, made["note"])
        assert not re.search(r"=\d", made["note"]), what         # no value it cannot know

    screen = o.ok(o.post("/scope3/declarations", {"method_description": METHOD}, category=5,
                         reporting_period_id=o.p, status="included"))["note"]
    names_only_routes(screen)
    assert f"POST /calculate/run with reporting_period_id={o.p} and the run's gwp_set" in screen
    five = "scope3_ghgp.categories.5."
    assert figure(o, run, five + "declared_status") == "not_applicable"
    again = o.run(o.p)
    assert figure(o, again, five + "declared_status") == "included"
    assert figure(o, again, five + "tco2e") == pytest.approx(0.192)

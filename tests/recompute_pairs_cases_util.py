"""The refusals of two runs together that said "recompute both", or "restate the base run
first", and named neither the run nor the call.

A `Pair`: `setup(api)` gives an organisation and the two runs a report is asked to compare,
as {"base": id, "current": id}; `read(o, runs)` the report; `words` find the text; `behind`
the runs that are to be computed again, the others being right as they are; `act(o, text)`
does what the text says first; `figures` is what the report then says, by hand: 2024 has
8,000 kWh of GB electricity and 2025 has 10,000, at 0.169972 kg/kWh (tests/report_gates_util.py),
so 1,359.776 kg and 1,699.72 kg, 25 % more.
"""
import re
from typing import Callable, NamedTuple, Optional

from app.models import ActivityRecord, CalculationRun, RunResidualMixStatement
from tests.recompute_cases_util import GRID
from tests.recompute_scope2_cases_util import MIX, mix, nothing, only_our_own, printed
from tests.refusal_cases_util import FACTS, POSITION, WHY, edit, numbered
from tests.report_gates_util import EQUITY

LAST = ("2024-02-15", "electricity", "", "HQ", 8000, "kWh", "GB")
THIS = ("2025-02-15", "electricity", "", "HQ", 10000, "kWh", "GB")
G = GRID["AR6"]


class Pair(NamedTuple):
    setup: Callable
    read: Callable
    words: str
    behind: tuple
    figures: dict
    act: Callable = nothing


def two_years(api, *rows, screened=True):
    o = api.org("Pair")
    o.consolidate()
    o.last = o.period(label="FY24", start="2024-01-01", end="2024-12-31")
    o.p = o.period()
    o.upload([LAST, THIS, *rows])
    if screened:
        o.screen(o.last)
        o.screen(o.p)
    return o


# --- the reports that take two runs -------------------------------------------------------

def esrs(o, runs):
    return o.report("esrs_e1", run_id=runs["current"], comparative_run_id=runs["base"])


def target(coverage):
    """A target set on the base run, read with the current one."""
    def on_a_target(o, runs):
        t = o.ok(o.post("/targets", name=f"On run {runs['base']}", target_type="near_term",
                        base_run_id=runs["base"], base_year=2024, target_year=2030,
                        target_reduction_pct=0.42, scope_coverage=coverage, ambition="1.5C"))
        return o.report("sbti", target_id=t["id"], current_run_id=runs["current"],
                        current_year=2025)
    return on_a_target


def significance(o, runs):
    return o.report("sbti_v2", run_id=runs["current"], base_run_id=runs["base"],
                    turnover_eur=1, fte=1, high_income_country=False)


# What each report takes its two runs through, as its refusals must say.
PASSED_AS = {
    "esrs": {"base": "comparative_run_id", "current": "run_id"},
    "on_a_target": {"base": "POST /targets", "current": "current_run_id"},
    "gri": {"base": "base_run_id", "current": ""},
    "significance": {"base": "base_run_id", "current": "run_id"},
}
LABELS = {"base": ("comparative", "base"), "current": ("reporting", "current")}


# --- what makes them differ ---------------------------------------------------------------

def restated(api):
    """2024 computed under operational control and 2025 under equity share, declared since."""
    o = two_years(api)
    base = o.run(o.last)
    o.consolidate("equity_share", EQUITY)
    return o, {"base": base, "current": o.run(o.p)}


def restated_back(api):
    """The current run froze an approach the organisation has since given up again: the base
    run is of the boundary declared now, and is right as it is."""
    o, runs = restated(api)
    o.consolidate()
    return o, runs


def an_entity_declared(api):
    o = two_years(api)
    base = o.run(o.last)
    o.ok(o.post("/entities", name="Site", accounting_category="subsidiary",
                **{**FACTS, "equity_share_pct": 100, "financial_control": True,
                   "in_consolidated_accounting_group": True}))
    return o, {"base": base, "current": o.run(o.p)}


def a_share_corrected(*since):
    """Both years counted 40 % of the site; its share is corrected to 90 %, and the years
    `since` are computed again."""
    def setup(api):
        o = two_years(api)
        o.consolidate("equity_share", EQUITY)
        site = o.ok(o.post("/entities", name="Site", accounting_category="subsidiary", **FACTS))
        rows = ",".join(str(a["id"]) for a in o.ok(o.get("/activities"))["items"])
        o.ok(o.post("/activities/entity", entity_id=site["id"], activity_ids=rows))
        periods = {"base": o.last, "current": o.p}
        runs = {which: o.run(period) for which, period in periods.items()}
        o.ok(o.post(f"/entities/{site['id']}/correct", {"reason": WHY, "equity_share_pct": 90}))
        return o, {**runs, **{which: o.run(periods[which]) for which in since}}
    return setup


def of_no_boundary(*which):
    """`which` runs as they were computed before the boundary was frozen onto them."""
    def setup(api):
        o = two_years(api)
        runs = {"base": o.run(o.last), "current": o.run(o.p)}
        edit(api, lambda db: db.query(CalculationRun).filter(
            CalculationRun.id.in_([runs[w] for w in which])).update(
            {"boundary_version": None, "consolidation_fingerprint": None},
            synchronize_session=False))
        return o, runs
    return setup


def priced_by(last=None, this=None, since=None):
    """A residual mix on file for the year(s) given when each run was computed."""
    def setup(api):
        o = two_years(api)
        for year, rate in ((2024, last), (2025, this)):
            if rate is not None:
                mix(o, year=year, **rate)
        runs = {"base": o.run(o.last), "current": o.run(o.p)}
        if since is not None:
            mix(o, **since)
        return o, runs
    return setup


def our_own_for_last(api):
    """The supplier's rate for 2024 alone; 2025 has the published mix."""
    o = two_years(api)
    o.ok(o.post("/market_instruments", instrument_type="residual_mix", market="GB",
                kg_co2e_per_kwh=MIX, gwp_set="AR6", start_date="2024-01-01",
                end_date="2024-12-31"))
    mix(o)
    return o, {"base": o.run(o.last), "current": o.run(o.p)}


def of_an_older_policy(api):
    """2024 as a run from before the residual mix was asked for, on file or not, left it."""
    o, runs = priced_by(this={}, since={"year": 2024})(api)

    def change(db):
        db.query(CalculationRun).filter_by(id=runs["base"]).update(
            {"scope2_residual_mix_version": None})
        db.query(RunResidualMixStatement).filter_by(run_id=runs["base"]).delete()
    edit(api, change)
    return o, runs


def corrected_since(api):
    """The two halves of 2025, the first computed at 0.25 kg and the second at the 0.30 the
    publisher has corrected 2025 to."""
    o = api.org("Pair")
    o.consolidate()
    o.last = o.period("H1", "2025-01-01", "2025-06-30")
    o.p = o.period("H2", "2025-07-01", "2025-12-31")
    o.upload([("2025-02-15", *LAST[1:]), ("2025-08-15", *THIS[1:])])
    mix(o, kg_co2e_per_kwh=0.25)
    base = o.run(o.last)
    mix(o)
    return o, {"base": base, "current": o.run(o.p)}


def publish(o, text):
    """The rate, exactly as the text's own address has it but for the figure."""
    asked = printed(text, "POST /reference/residual_mix_rates")
    assert asked.pop("kg_co2e_per_kwh") == "", asked
    mix(o, kg_co2e_per_kwh=MIX, **{"publisher": "AIB", **{k: v for k, v in asked.items() if v}})


def of_no_market(api):
    """2024's row says nothing of where the meter is, so no mix could be looked up."""
    o = two_years(api)
    edit(api, lambda db: db.query(ActivityRecord).filter_by(
        organisation_id=o.id, date=LAST[0]).update({"geo": None}))
    for year in (2024, 2025):
        mix(o, year=year)
    return o, {"base": o.run(o.last), "current": o.run(o.p)}


def upload_with_its_market(o, text):
    assert "POST /activities/{activity_id}/void" in text and "with its geo" in text, text
    for aid in numbered(text, "activities"):
        o.ok(o.post(f"/activities/{aid}/void", {"reason": WHY}))
    o.upload([LAST], name="put_right.csv")


def one_portfolio(dated):
    """A financed position evaluated in one of the two runs alone."""
    def setup(api):
        o = two_years(api)
        base = o.run(o.last)
        o.ok(o.post("/finance/positions", as_of_date=dated, **POSITION))
        return o, {"base": base, "current": o.run(o.p)}
    return setup


def held_at_the_base_years_end(o, text):
    """What was held on 30 June 2025 is no part of 2024: taken as of that day, as the text had
    it, the 2024 run counted it, and the target read as on track."""
    assert "financed_as_of" not in text, text
    day = re.search(r"POST /finance/positions with as_of_date=([\d-]+)\)", text)[1]
    assert day == "2024-12-31"
    o.ok(o.post("/finance/positions", as_of_date=day, **{**POSITION, "outstanding_amount": 80}))


def left_one_out(api):
    """2024 with 500 kWh of a category nothing prices, beside its 8,000."""
    o = two_years(api, ("2024-04-15", "mystery", "", "Annex", 500, "kWh", "GB"))
    return o, {"base": o.run(o.last), "current": o.run(o.p)}


def bind_the_annex(o, text):
    rows = o.ok(o.get("/activities"))["items"]
    grid = next(a["factor_id"] for a in rows if a["category"] == "electricity")
    assert "/mappings/{activity_id}/override?factor_id=" in text, text
    for aid in numbered(text, "activities"):
        o.ok(o.post(f"/mappings/{aid}/override", factor_id=grid))


def gri(o, runs):
    return o.report("gri", run_id=runs["current"], base_run_id=runs["base"])


COMPARATIVE = "e1_6_comparative.figures."
CHANGE = {COMPARATIVE + "total_location_based_tco2e.prior": 8 * G,
          COMPARATIVE + "total_location_based_tco2e.change_pct": 25.0}
AT_ONE_MIX = {COMPARATIVE + "scope2_market_based_tco2e.prior": 8 * MIX,         # 2.4 t
              COMPARATIVE + "scope2_market_based_tco2e.change_pct": 25.0}       # of 3.0 t
# 42 % by 2030 off 2024 is 7 % a year; the position is 100 of 1,000 of an investee's 15 t.
ALLOWED, ACTUAL = "trajectory.pathway_allowed_tco2e", "trajectory.actual_tco2e"
HELD = 1.5
REDUCED = "gri_305_5_reductions.reduction_market_based_tco2e"
CUT = "gri_305_5_reductions.reduction_location_based_tco2e"
OF_90_PCT = {CUT: round((8 - 10) * G * 0.9, 6)}
PAIRS = {
    "another approach since": Pair(
        restated, esrs, "the consolidation approach changed", ("base",), CHANGE),
    "another approach, given up again": Pair(
        restated_back, esrs, "the consolidation approach changed", ("current",), CHANGE),
    "an entity declared since": Pair(
        an_entity_declared, esrs, "the entity population changed", ("base",), CHANGE),
    "a share corrected, the base run computed again": Pair(
        a_share_corrected("base"), gri, "the entity population changed", ("current",), OF_90_PCT),
    "a share corrected, the reporting run computed again": Pair(
        a_share_corrected("current"), gri, "the entity population changed", ("base",), OF_90_PCT),
    "a base run of no boundary": Pair(
        of_no_boundary("base"), esrs, "predates the GHGP organisational-boundary dimension, so", ("base",),
        CHANGE),
    "two runs of no boundary": Pair(
        of_no_boundary("base", "current"), esrs, "predates the GHGP organisational-boundary dimension, so",
        ("base", "current"), CHANGE),
    "a mix published since": Pair(
        priced_by(this={}, since={"year": 2024}), esrs, "market-based totals", ("base",), AT_ONE_MIX),
    "a mix for one year": Pair(
        priced_by(this={}), esrs, "market-based totals", ("base",), AT_ONE_MIX, publish),
    "a mix of another publisher": Pair(
        priced_by(last={"publisher": "The regulator"}, this={}), esrs, "market-based totals",
        ("base",), AT_ONE_MIX, publish),
    "a mix of another gas basis": Pair(
        priced_by(last={"gas_basis": "co2"}, this={}), esrs, "market-based totals",
        ("base",), AT_ONE_MIX, publish),
    "a mix that states its gas basis": Pair(
        priced_by(this={"gas_basis": "co2e"}), esrs, "market-based totals", ("base",), AT_ONE_MIX,
        publish),
    "our own rate for one year": Pair(
        our_own_for_last, esrs, "market-based totals", ("current",), AT_ONE_MIX, only_our_own),
    "none published for one year": Pair(
        priced_by(last={"status": "not_published", "kg_co2e_per_kwh": None,
                        "publication": "The regulator's letter of 12 May 2025."}, this={}),
        esrs, "market-based totals", ("base", "current"), AT_ONE_MIX, only_our_own),
    "older than the residual mix": Pair(
        of_an_older_policy, esrs, "market-based totals", ("base",), AT_ONE_MIX),
    "a mix corrected since": Pair(
        corrected_since, gri, "market-based totals", ("base",),
        {REDUCED: (8 - 10) * MIX}),
    "no market": Pair(
        of_no_market, esrs, "market-based totals", ("base",), AT_ONE_MIX, upload_with_its_market),
    "a target on another approach": Pair(
        restated, target("1+2"), "the consolidation approach changed", ("base",),
        {ALLOWED: 8 * G * 0.93, ACTUAL: 10 * G}),
    "a target, the portfolio in the current run": Pair(
        one_portfolio("2024-12-31"), target("1+2+3"), "report the whole portfolio", ("base",),
        {ALLOWED: (8 * G + HELD) * 0.93, ACTUAL: 10 * G + HELD}),
    "a target, a portfolio dated since": Pair(
        one_portfolio("2025-06-30"), target("1+2+3"), "report the whole portfolio", ("base",),
        {ALLOWED: (8 * G + 0.8 * HELD) * 0.93, ACTUAL: 10 * G + HELD}, held_at_the_base_years_end),
    "significance over another approach": Pair(
        restated, significance, "the consolidation approach changed", ("base",),
        {"recalculation.determinable": True, "recalculation.recalculation_required": False}),
}

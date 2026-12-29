"""A step of a remedy is printed while there is something for it to do, and no longer.

The remedies read the data as it is now, but some asked only whether a row was still there.
Measured on 8b767070, over a run not yet computed again: "screen the activities" after they
were screened; "bind a factor" over a row that had been bound one; "void each wrong row" over
a pair so small that the next run is not refused for it; "void the activity-derived lines" of
Category 15 after they were given another category; "open another reporting period" after it
was opened, and the declaration it already held. Sent as printed, the last three take out rows
that are right, or open a third period.

`test_refusals_name_their_call.py` holds every case to it once its call is made. Here are the
steps half done, and those another row, period or entity kept printed. Both databases.
"""
import pytest

from app.models import ActivityRecord, CalculationRun
from tests.refusal_cases_util import (CASES, FACTS, ODD, POWER, SMALL, WASTE, WHY,
                                       calls, compute, dangling, edit, found, numbered,
                                       on_basis, org, redeclare, refusal, twice,
                                       uncategorised)
from tests.report_gates_util import GAS_KG_PER_KWH, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

SCREEN, COMPUTE = ("POST", "/activities/screen"), ("POST", "/calculate/run")
NEW_PERIOD = ("POST", "/reporting_periods")
GAS = ("2025-03-15", "gas", "", "Boiler", 1000, "kWh", "GB")


def ids_of(o, **facts):
    return sorted(a["id"] for a in o.ok(o.get("/activities", limit=500))["items"]
                  if all(a[k] == v for k, v in facts.items()))


def void(o, *ids):
    for i in ids:
        o.ok(o.post(f"/activities/{i}/void", {"reason": WHY}))


@pytest.mark.parametrize("how", ["void", "category"])
def test_a_line_voided_or_given_a_category_is_not_asked_for_one(live, how):  # noqa: F811
    o, run = uncategorised(live)
    (skip,) = ids_of(o, category="waste")
    if how == "void":
        void(o, skip)
    else:
        o.ok(o.post("/activities/ghgp-categories", activity_ids=skip, ghgp_category=5))
    assert calls(refusal(o, run, "carry no GHGP category")) == [COMPUTE]


def test_only_the_runs_own_stray_activities_are_named(live):  # noqa: F811
    """A stray row of another year is that year's run's to refuse."""
    o, run = dangling(live)
    o.upload([("2024-04-15", "electricity", "", "Old", 500, "kWh", "GB")], "fy24.csv")
    (old,) = ids_of(o, description="Old")
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=old).update(
        {"entity_id": 9999}))
    (hq,) = ids_of(o, description="HQ")
    text = refusal(o, run, "does not exist")
    assert numbered(text, "activities") == [hq], text
    o.ok(o.post("/activities/entity", to_organisation=True, activity_ids=hq))
    assert calls(refusal(o, run, "does not exist")) == [COMPUTE]


def test_a_line_moved_out_of_category_15_is_not_to_be_voided(live):  # noqa: F811
    o, run = twice(live)
    o.ok(o.post("/activities/ghgp-categories", category="waste", ghgp_category=5))
    text = refusal(o, run, "BOTH activity-derived lines")
    assert calls(text) == [COMPUTE], text
    assert refusal(o, compute(o, text), "BOTH activity-derived lines") is None


# --- the screening register -------------------------------------------------------------

def test_a_screen_made_is_not_asked_for_again(live):  # noqa: F811
    """10,000 kWh entered twice: with the copy voided the other is right."""
    o, run = found([POWER, SMALL])(live)
    words = "exceeds the 5.0% materiality"
    first, copy = ids_of(o, description="HQ")
    assert numbered(refusal(o, run, words), "activities") == [first, copy]
    void(o, copy)
    assert calls(refusal(o, run, words)) == [SCREEN, COMPUTE]
    o.ok(o.post("/activities/screen"))
    text = refusal(o, run, words)
    assert calls(text) == [COMPUTE], text
    assert refusal(o, compute(o, text), words) is None


def test_a_row_bound_to_a_factor_is_not_to_be_bound_again(live):  # noqa: F811
    setup, words, _, _ = CASES["misstatement unknown, row priced"]
    o, run = setup(live)
    text = refusal(o, run, words)
    (factor,) = {a["factor_id"] for a in o.ok(o.get("/activities"))["items"]
                 if a["category"] == "electricity"}
    rows = numbered(text, "activities")
    for i in rows[:-1]:
        o.ok(o.post(f"/mappings/{i}/override", factor_id=factor))
    if len(rows) > 1:
        assert numbered(refusal(o, run, words), "activities") == rows[-1:]
    o.ok(o.post(f"/mappings/{rows[-1]}/override", factor_id=factor))
    assert calls(refusal(o, run, words)) == [SCREEN, COMPUTE]


def test_a_finding_under_materiality_is_no_reason_to_void(live):  # noqa: F811
    """Two pairs: 10,000 kWh twice, over materiality, and 1 kWh twice, far under it. Once the
    large copy is out the next run is not refused, so the small pair is not named."""
    o, run = found([POWER, SMALL, SMALL])(live)
    words = "exceeds the 5.0% materiality"
    small = ids_of(o, description="Gate")
    if not set(small) <= set(numbered(refusal(o, run, words), "activities")):
        pytest.fail("the small pair was never found, so this test tests nothing")
    void(o, ids_of(o, description="HQ")[-1])
    o.ok(o.post("/activities/screen"))
    text = refusal(o, run, words)
    assert calls(text) == [COMPUTE], text
    assert refusal(o, compute(o, text), words) is None


def test_a_finding_marked_corrected_is_named_while_the_data_is_the_same(live):  # noqa: F811
    """Two pairs over materiality, one marked corrected. The mark is taken as made once the
    data has changed since the screen, and the next run counts the other pair alone."""
    o, run = found([POWER, ODD, ODD])(live)
    words = "exceeds the 5.0% materiality"
    hq, annex = ids_of(o, description="HQ"), ids_of(o, description="Annex")
    (pair,) = [f for f in o.ok(o.get("/activities/findings"))["findings"]
               if f["check_code"] == "duplicate_row" and f["activity_id"] in annex]
    o.ok(o.post(f"/activities/findings/{pair['id']}/dispose", {"note": WHY},
                status="corrected", reason_code="corrected_at_source"))
    assert numbered(refusal(o, run, words), "activities") == sorted(hq + annex)
    o.upload([WASTE], "late.csv")
    assert numbered(refusal(o, run, words), "activities") == hq


def test_a_screen_older_than_the_data_is_asked_for_again(live):  # noqa: F811
    """The control: a pass was made, and the data has changed since."""
    o = org(live)
    run = o.run(o.p)
    o.ok(o.post("/activities/screen"))
    words = "no screening pass was recorded"
    assert calls(refusal(o, run, words)) == [COMPUTE]
    o.upload([ODD], "late.csv")
    assert calls(refusal(o, run, words)) == [SCREEN, COMPUTE]


# --- a frozen period -------------------------------------------------------------------

def test_a_period_opened_over_the_same_dates_is_the_one_to_compute(live):  # noqa: F811
    """The declaration read was the frozen period's, which nobody computes again: made in the
    new period, it was asked for still; made in the old one, it was not, though the new
    period had none."""
    o, run = on_basis(None)(live)
    words = "does not state its TEMPORAL BASIS"
    declare = ("POST", "/scope3/declarations")
    o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    text = refusal(o, run, words)
    assert calls(text) == [declare, NEW_PERIOD, declare, COMPUTE], text
    o.period("FY24", "2024-01-01", "2024-12-31")            # not over the same dates
    assert refusal(o, run, words) == text
    fresh = o.period("FY25 restated")
    text = refusal(o, run, words)
    assert calls(text) == [declare, declare, COMPUTE], text
    assert f"period {o.p}, which is frozen" in text and "the new period's id" not in text
    redeclare(o, text)
    rest = refusal(o, run, words)
    assert calls(rest) == [declare, COMPUTE], rest          # the other fourteen
    o.screen(fresh, included=())
    redeclare(o, text)
    left = refusal(o, run, words)
    assert calls(left) == [COMPUTE], left
    again = compute(o, left)
    assert refusal(o, again, words) is None
    with live.Session() as db:
        assert db.get(CalculationRun, again).reporting_period_id == fresh


# --- who operates an installation ------------------------------------------------------

def test_an_entity_with_no_scope_1_left_is_not_asked_about(live):  # noqa: F811
    """The ETS report asks who operates an entity for its Scope 1, so not once it has none."""
    o = org(live, POWER, GAS)
    unsaid = {k: v for k, v in FACTS.items() if k != "operational_control"}
    jv = o.ok(o.post("/entities", name="JV", accounting_category="associate", **unsaid))["id"]
    (gas,) = ids_of(o, category="gas")
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=gas))
    run = o.run(o.p)

    def said(run_id):
        r = o.report("ets_mrv", run_id=run_id, scheme="EU ETS", verified=True)
        return [b for b in r["blockers"] if "direct emissions are not known" in b], r
    (text,), _ = said(run)
    assert f"POST /entities/{jv}/correct" in text
    o.ok(o.post("/activities/entity", to_organisation=True, activity_ids=gas))
    (text,), _ = said(run)
    assert calls(text) == [COMPUTE], text
    blockers, r = said(compute(o, text))
    assert blockers == []
    assert r["direct_emissions_tco2e"] == round(1000 * GAS_KG_PER_KWH / 1000, 3)

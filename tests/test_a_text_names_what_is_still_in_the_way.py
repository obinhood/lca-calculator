"""What a text asks for is what still stands between the run and the figure, as it is now.

Measured on 63d98ba8. A row given the days of 2024 since its run was still named to be voided in
the text of 2025: followed, 2024 lost it. Past 1,000 rows the count of the rest stood inside the
call, "activity_ids=2,3 and up to 500 more", and the API refused it (400). And the neutrality
claim over a run of no period said to compute it as it was, of no period, which the text
beside it refuses.
"""
import json
import re

import pytest

from app.models import ActivityRecord, EmissionLineItem
from app.services import remedies
from tests.recompute_cases_util import GRID, bind_the_grid, figure, said
from tests.recompute_pairs_cases_util import two_years
from tests.recompute_scope2_cases_util import MARKET, MIX, bound_to, mix
from tests.refusal_cases_util import (FACTS, POWER, UNKNOWN, WHY, compute, edit, numbered, org,
                                       pack)
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_row_put_right_keeps_what_was_declared import row_of
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

G = GRID["AR6"]
SITE = ("2025-03-15", "electricity", "", "Site", 9000, "kWh", "GB")


# --- a row that is of another year now ----------------------------------------------------

def without_a_market(live, o, row):  # noqa: F811
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=row).update({"geo": None}))


def of_an_unknown_entity(live, o, row):  # noqa: F811
    o.ok(o.post("/entities", name="Site", accounting_category="subsidiary", **FACTS))
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=row).update({"entity_id": 9999}))


def of_a_scope_3_category(live, o, row):  # noqa: F811
    o.ok(o.post("/activities/ghgp-categories", ghgp_category=3, activity_ids=row))


@pytest.mark.parametrize("wrong, report, words", (
    (without_a_market, "summary", "has no market"),
    (of_an_unknown_entity, "summary", "does not exist"),
    (of_a_scope_3_category, "summary", "but cannot be attributed to a category")),
    ids=("no market", "no entity", "a contradicting category"))
def test_a_row_moved_to_another_year_is_not_in_the_way_of_this_one(  # noqa: F811
        live, wrong, report, words):
    """10,000 kWh are left to 2025, and 2024 has the 9,000."""
    o = two_years(live, SITE)
    mix(o)
    row = row_of(o, "Site")["id"]
    wrong(live, o, row)
    run = o.run(o.p)
    assert str(row) in re.findall(r"\d+", said(o, run, report, words))
    o.ok(o.post("/activities/coverage_window", coverage_start="2024-03-01",
                coverage_end="2024-03-31", activity_ids=row))
    text = said(o, run, report, words)
    assert not re.search(r"/void|activity_ids=|/activities/scope", text), text
    again = compute(o, text)
    assert said(o, again, report, words) is None
    assert figure(o, again, "scope2.location_based") == pytest.approx(10000 * G)
    assert figure(o, o.run(o.last), "scope2.location_based") == pytest.approx(17000 * G)


def test_a_row_put_right_already_is_not_named_again(live):  # noqa: F811
    """Of two rows with no market one was put right: the other is named, and then none is."""
    o = org(live, POWER, SITE)
    mix(o)
    rows = {d: row_of(o, d)["id"] for d in ("HQ", "Site")}
    for row in rows.values():
        without_a_market(live, o, row)
    run = o.run(o.p)
    text = said(o, run, "summary", "has no market")
    assert numbered(text, "or activities") == sorted(rows.values())
    for name, fixed in (("Site", SITE), ("HQ", POWER)):
        o.ok(o.post(f"/activities/{rows.pop(name)}/void", {"reason": WHY}))
        o.upload([fixed], name=f"{name}.csv")
        text = said(o, run, "summary", "has no market")
        assert ("/void" in text) is bool(rows), text
        assert not rows or numbered(text, "or activities") == list(rows.values())
    assert figure(o, compute(o, text), MARKET) == pytest.approx(19000 * MIX)


def test_a_day_stated_since_is_not_asked_for_again(live):  # noqa: F811
    """10,000 kWh of 2025 and 9,000 of no day, in a run of no period: 19,000 at the mix."""
    o = org(live, POWER, SITE)
    mix(o)
    row = row_of(o, "Site")["id"]
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=row).update({"date": None}))
    run, words = o.run(None), "has no parseable date"
    text = said(o, run, "summary", words)
    assert numbered(text, "or activities") == [row], text
    o.ok(o.post("/activities/coverage_window", coverage_start="2025-03-01",
                coverage_end="2025-03-31", activity_ids=row))
    text = said(o, run, "summary", words)
    assert "coverage_window" not in text and "/void" not in text, text
    again = compute(o, text)
    assert said(o, again, "summary", words) is None
    assert figure(o, again, MARKET) == pytest.approx(19000 * MIX)


# --- more rows than one call can hold -----------------------------------------------------

def test_the_count_of_the_rest_is_beside_the_call_and_not_in_it(live, monkeypatch):  # noqa: F811
    """25 rows of 100 kWh named as electricity in Scope 1, bought: 10,000 + 2,500 kWh. The room
    of a call is made small here."""
    monkeypatch.setattr(remedies, "_IDS_LENGTH", 40)
    o = org(live, POWER, *((f"2025-02-{1 + i:02d}", "uk power", "", f"Meter {i}", 100, "kWh", "GB")
                           for i in range(25)))
    grid = row_of(o, "HQ")["factor_id"]
    edit(live, lambda db: db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == o.id, ActivityRecord.category == "uk power").update(
        {"scope": "1", "factor_id": grid, "mapping_status": "overridden"}))
    run, left, calls = o.run(o.p), 25, 0
    while "/activities/scope" in (text := said(o, run, "esrs_e1", "names electricity")):
        call = re.search(r"POST /activities/scope\?scope=2&activity_ids=([^)]*)\)(.{0,40})", text)
        done = o.ok(o.post("/activities/scope", scope=2, activity_ids=call[1]))
        left, calls = left - done["activities_updated"], calls + 1
        assert calls < 9 and (f" and {left} more, named here once" in call[2]) is (left > 0), text
    assert left == 0 and calls > 1
    assert figure(o, compute(o, text), "scope2.location_based") == pytest.approx(12500 * G)


# --- a run on file already, or not one that says more -------------------------------------

def test_a_run_that_leaves_the_gap_open_is_not_said_to_close_it(live):  # noqa: F811
    """The scope of a row was declared by the organisation's key, which names no person: a
    second run says no more of who judged it than the first."""
    o = org(live, POWER)
    row = row_of(o, "HQ")["id"]
    o.ok(o.post("/activities/scope", scope=2, activity_ids=row))
    run, later = o.run(o.p), o.run(o.p)

    def gap(of):
        return [r["remedy"] for r in pack(o, of)["current_state"]["remedies"]
                if "nder a person's own credential" in r["remedy"]]
    (text,) = set(gap(run))
    assert f"declare again the scope of activities {row}" in text, text
    assert f"#{later}" not in text


def test_a_run_that_does_not_say_what_its_lines_carry_is_not_offered(live):  # noqa: F811
    """Two runs as they were before a Scope 2 line said what it carries: the second is no
    answer to the first. 10,000 kWh and 9,000 that a bill calls energy."""
    o = org(live)
    bound_to(o, live, "electricity,annex,kWh,0.2,0.2,GB,2025\n",
             ("2025-02-16", "energy bill", "", "annex", 9000, "kWh", "GB"))
    o.ok(o.post("/activities/scope", scope=2, activity_ids=row_of(o, "annex")["id"]))
    run, later = o.run(o.p), o.run(o.p)

    def as_they_were(db):
        for li in db.query(EmissionLineItem).filter(EmissionLineItem.run_id.in_([run, later])):
            li.details = json.dumps({k: v for k, v in json.loads(li.details).items()
                                     if k not in ("scope2_carrier", "allocations")})
    edit(live, as_they_were)
    words = "does not record whether"
    text = said(o, run, "esos", words)
    assert f"#{later}" not in text and "POST /calculate/run with" in text, text
    again = compute(o, text)
    assert said(o, again, "esos", words) is None
    assert o.report("esos", run_id=again)["total_energy_kwh"] == pytest.approx(19000)
    assert f"Run #{again} is a sound, current" in said(o, run, "esos", words)


# --- a run of no period -------------------------------------------------------------------

def test_a_run_of_no_period_is_computed_as_one_of_a_period(live):  # noqa: F811
    """10,500 kWh, all of 2025."""
    o = org(live, POWER, UNKNOWN)
    run = o.run(None)
    text = said(o, run, "neutrality", "run is PARTIAL")
    assert "gwp_set=AR6, and with a reporting_period_id where the report is of one period)" in text
    bind_the_grid(o, text)
    again = compute(o, text, reporting_period_id=o.p)
    body = o.report("neutrality", run_id=again)
    assert not [t for t in body["blockers"] if "NOT scoped" in t or "PARTIAL" in t]
    assert figure(o, again, "total_co2e") == pytest.approx(10500 * G)

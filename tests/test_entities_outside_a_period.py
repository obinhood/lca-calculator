"""A company bought after a year, or sold before it, is no part of that year's boundary.

Measured on ef9404fd: declaring a subsidiary bought on 2026-06-01 made the 2025 run "EDITED
since this run froze it", and the 2025 run computed again was refused for ever as "inside the
boundary for only part of the reporting period ... split the reporting period", where no split
puts June 2026 in 2025. Under that refusal lay a claim nothing refused: with a plant sold on
the last day of 2024, and both years computed after the sale was recorded, the two froze the
same entities and the fall from 15,000 to 10,000 kWh read as a reduction.

By hand, gas at 0.18316 kg/kWh: 10,000 kWh = 1,831.6 kg and 15,000 kWh = 2,747.4 kg.
"""
import re

import pytest

from app.models import CalculationRun, RunEntityBoundary
from app.services.boundary import (base_year_recalculation, boundary_comparable,
                                   boundary_edited_since_run)
from tests.refusal_cases_util import names_only_routes, pack, texts
from tests.report_gates_util import EQUITY, GAS_KG_PER_KWH, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

HELD = dict(accounting_category="subsidiary", equity_share_pct=100, financial_control=True,
            joint_financial_control=False, operational_control=True,
            in_consolidated_accounting_group=True)
WHY = "Per the completion statement."
PART, EDITED = "for only part of the reporting period", "boundary has been EDITED"
NO_DAY, MOVED = "on no day of the reporting period", "joined or left the organisational boundary"


class Years:
    """10,000 kWh of the organisation's own each year; a plant's 5,000 kWh in `plant_in`."""

    def __init__(self, api, plant_in=(), name="Group", **facts):
        self.api, self.o = api, api.org(name)
        o = self.o
        o.consolidate("operational_control", EQUITY)
        self.p = {y: o.period(f"FY{y}", f"{y}-01-01", f"{y}-12-31") for y in (2024, 2025, 2026)}
        o.upload([(f"{y}-02-15", "gas", "", "own", 10000, "kWh", "GB") for y in self.p])
        self.plant = self.declare("Plant", **facts) if plant_in or facts else None
        if plant_in:
            o.upload([(f"{y}-02-15", "gas", "", "plant", 5000, "kWh", "GB")
                      for y in plant_in], "plant.csv")
            self.rows = [a["id"] for a in o.ok(o.get("/activities"))["items"]
                         if a["description"] == "plant"]
            o.ok(o.post("/activities/entity", entity_id=self.plant,
                        activity_ids=",".join(map(str, self.rows))))
        for p in self.p.values():
            o.screen(p)

    def declare(self, name, **facts):
        stated = {k: v for k, v in {**HELD, **facts}.items() if v is not None}
        return self.o.ok(self.o.post("/entities", name=name, **stated))["id"]

    def correct(self, **fields):
        return self.o.ok(self.o.post(f"/entities/{self.plant}/correct",
                                     {"reason": WHY, **fields}))

    def run(self, year):
        return self.o.run(self.p[year])

    def says(self, run, words):
        return [t for t in texts(self.o, run) if words in t]

    def ask(self, question, *runs):
        with self.api.Session() as db:
            return question(db, *(db.get(CalculationRun, r) for r in runs))

    def moved(self, a, b):
        return self.ask(lambda db, x, y: boundary_comparable(
            db, x, y, label_a="base", label_b="reporting", quantity="the reduction"), a, b)


def kg(o, run):
    return o.ok(o.get("/results/summary", run_id=run))["total_co2e"]


# --- no part of the year -----------------------------------------------------------------

@pytest.mark.parametrize("days", [dict(effective_from="2026-06-01"),
                                  dict(effective_from="20260601"),      # as accepted
                                  dict(effective_to="2024-12-31"),
                                  dict(effective_from="2023-01-01", effective_to="2023-06-30")])
def test_an_entity_outside_the_year_leaves_its_run_as_it_was(live, days):  # noqa: F811
    """Nothing of it is asked either: its share and its accounting group are not stated."""
    y = Years(live)
    run = y.run(2025)
    said, filed = texts(y.o, run), pack(y.o, run)
    y.declare("Elsewhere", equity_share_pct=None, operational_control=None,
              in_consolidated_accounting_group=None, **days)
    assert texts(y.o, run) == said
    now = pack(y.o, run)
    assert now["pack"]["content_hash"] == filed["pack"]["content_hash"]
    assert not now["pack"].get("changed_since_this_run")

    again = y.run(2025)
    assert not [t for t in texts(y.o, again) if "Elsewhere" in t]
    assert texts(y.o, again) == said and kg(y.o, again) == kg(y.o, run)


def test_one_inside_from_the_last_day_is_part_of_the_year(live):  # noqa: F811
    """The days are inclusive at both ends, so the edges are where a rule slips."""
    for n, (days, part) in enumerate((
            (dict(effective_from="2025-12-31"), 1), (dict(effective_to="2025-01-01"), 1),
            (dict(effective_from="2025-01-01", effective_to="2025-12-31"), 0))):
        y = Years(live, name=f"Edge {n}")
        before = y.run(2025)
        y.declare("Edge", **days)
        assert y.says(before, EDITED)
        assert len(y.says(y.run(2025), PART)) == part


def test_a_day_that_moves_outside_the_year_is_no_edit_of_it(live):  # noqa: F811
    y = Years(live, plant_in=(2024, 2025), effective_from="2020-01-01")
    runs = {year: y.run(year) for year in (2024, 2025)}
    y.correct(effective_from="2021-03-01")                      # inside throughout, as before
    assert not any(y.says(r, EDITED) for r in runs.values())
    y.correct(effective_to="2025-06-30")                        # part of 2025, all of 2024
    assert not y.says(runs[2024], EDITED) and y.says(runs[2025], EDITED)
    half = y.run(2025)
    assert y.says(half, PART) and not y.says(half, EDITED)
    y.correct(effective_to="2025-07-31")                        # another part of it
    assert y.says(half, EDITED)
    y.correct(effective_to=None, equity_share_pct=90)           # a fact, not a day
    assert all(y.says(r, EDITED) for r in runs.values())


@pytest.mark.parametrize("approach, reason", [
    ("financial_control", EQUITY),
    ("operational_control", "The group has reported this way since its first inventory.")])
def test_the_approach_and_its_reason_are_still_compared(live, approach, reason):  # noqa: F811
    """Beside an entity outside the year, whose days alone are no edit."""
    y = Years(live)
    run = y.run(2025)
    y.declare("Later", effective_from="2026-06-01")
    assert not y.says(run, EDITED)
    y.o.consolidate(approach, reason)
    assert y.says(run, EDITED)


def test_a_run_of_no_period_still_compares_the_days_as_declared(live):  # noqa: F811
    y = Years(live)
    run = y.o.run()
    y.declare("Later", effective_from="2026-06-01")
    assert y.ask(boundary_edited_since_run, run)


# --- counted all the same ----------------------------------------------------------------

@pytest.mark.parametrize("fix", ["its days", "its activities"])
def test_one_counted_outside_its_days_is_refused_and_can_be_put_right(live, fix):  # noqa: F811
    """No split of the period helps, which is what the text used to ask for."""
    y = Years(live, plant_in=(2024, 2025), effective_to="2024-12-31")
    y.run(2024)
    run = y.run(2025)
    assert kg(y.o, run) == pytest.approx(15_000 * GAS_KG_PER_KWH)
    (text,) = y.says(run, NO_DAY)
    names_only_routes(text)
    assert not y.says(run, PART) and "split" not in text
    assert f"POST /entities/{y.plant}/correct" in text
    ids = [int(i) for i in re.search(r"activities ([\d, ]+)", text)[1].split(",")]
    assert ids == [max(y.rows)]                                 # that year's, not 2024's

    if fix == "its days":
        y.correct(effective_to=None)
    else:
        for i in ids:
            y.o.ok(y.o.post(f"/activities/{i}/void", {"reason": WHY}))
    (text,) = y.says(run, NO_DAY)                               # done: only the run is left
    assert "/entities/" not in text and "/void" not in text and "POST /calculate/run" in text
    again = y.run(2025)
    assert not y.says(again, NO_DAY)
    assert kg(y.o, again) == pytest.approx(
        (15_000 if fix == "its days" else 10_000) * GAS_KG_PER_KWH)
    assert f"Run #{again} is a sound, current" in y.says(run, NO_DAY)[0]


def test_a_fact_changed_of_one_counted_outside_its_days_is_an_edit(live):  # noqa: F811
    y = Years(live, plant_in=(2025,), effective_to="2024-12-31")
    run = y.run(2025)
    assert not y.says(run, EDITED)
    y.correct(effective_to="2024-06-30")                        # outside still, either way
    assert not y.says(run, EDITED)
    y.correct(equity_share_pct=90)
    assert y.says(run, EDITED)


def test_a_part_of_the_year_is_refused_as_it_was(live):  # noqa: F811
    y = Years(live, plant_in=(2025,), effective_from="2025-06-01")
    assert y.says(y.run(2025), PART) == [
        "entity Plant was inside the boundary for only part of the reporting period — the "
        "engine does not time-slice a share within a period; split the reporting period"]


# --- two years ---------------------------------------------------------------------------

@pytest.mark.parametrize("plant_in, days", [
    ((2024,), dict(effective_to="2024-12-31")),                 # sold: reads as a reduction
    ((2025,), dict(effective_from="2025-01-01")),               # bought: reads as an increase
    ((2024, 2025), dict(effective_to="2025-06-30")),            # sold half way
])
def test_a_sale_between_two_years_is_not_a_reduction(live, plant_in, days):  # noqa: F811
    y = Years(live, plant_in=plant_in, **days)
    a, b = y.run(2024), y.run(2025)
    said = y.moved(a, b)
    assert MOVED in said and "'Plant'" in said and "the reduction" in said
    # Computing them again was the old advice; it froze the same entities and said nothing.
    assert MOVED in y.moved(y.run(2024), y.run(2025))
    assert MOVED in y.moved(b, a)
    assert MOVED in y.ask(base_year_recalculation, a, b)


def test_a_sale_is_no_progress_on_a_target_until_it_is_set_on_a_later_year(live):  # noqa: F811
    y = Years(live, plant_in=(2024,), effective_to="2024-12-31")
    o, base, current = y.o, y.run(2024), y.run(2025)
    assert (kg(o, base), kg(o, current)) == (pytest.approx(15_000 * GAS_KG_PER_KWH),
                                             pytest.approx(10_000 * GAS_KG_PER_KWH))

    def sbti(base_run, base_year, run, year):
        t = o.ok(o.post("/targets", name=f"on {base_run}", target_type="near_term",
                        base_run_id=base_run, base_year=base_year, target_year=2032,
                        target_reduction_pct=0.42, ambition="1.5C"))["id"]
        r = o.report("sbti", target_id=t, current_run_id=run, current_year=year)
        return [b for b in r["blockers"] if MOVED in b], r
    (said,), report = sbti(base, 2024, current, 2025)
    names_only_routes(said)
    assert (report["ok"], report["trajectory"]) == (False, None)
    assert sbti(current, 2025, y.run(2026), 2026)[0] == []


@pytest.mark.parametrize("facts, plant_in", [
    (dict(operational_control=False), (2024,)),                 # never in the total
    ({}, ()),                                                   # nothing of it in either year
])
def test_one_that_never_counted_moves_nothing(live, facts, plant_in):  # noqa: F811
    y = Years(live, plant_in=plant_in, effective_to="2024-12-31", **facts)
    assert y.moved(y.run(2024), y.run(2025)) is None


def test_the_same_entity_in_both_years_compares_whatever_its_other_days(live):  # noqa: F811
    y = Years(live, plant_in=(2024, 2025))
    base = y.run(2024)
    y.correct(effective_to="2026-06-30")                        # sold since, in 2026
    assert y.moved(base, y.run(2025)) is None
    y.correct(equity_share_pct=90)
    assert "entity population changed" in y.moved(base, y.run(2025))
    assert y.moved(y.run(2024), y.run(2025)) is None            # that one a new run clears
    base = y.run(2024)
    y.declare("Second", effective_from="2020-01-01")            # and one declared since
    assert "entity population changed" in y.moved(base, y.run(2025))
    assert y.moved(y.run(2024), y.run(2025)) is None


def test_a_run_of_no_period_is_compared_by_the_days_as_declared(live):  # noqa: F811
    y = Years(live, plant_in=(2024,))
    first = y.o.run()
    y.correct(effective_to="2024-12-31")
    assert "entity population changed" in y.moved(first, y.o.run())
    assert y.moved(y.o.run(), y.o.run()) is None


# --- what a reader is shown ----------------------------------------------------------------

def test_the_pack_says_which_entities_were_outside_and_is_stamped_for_it(live):  # noqa: F811
    y = Years(live, plant_in=(2025,), effective_from="2020-01-01")
    plain = pack(y.o, y.run(2025))
    y.declare("Later", effective_from="2026-06-01", in_consolidated_accounting_group=None)
    run = y.run(2025)
    now, s3 = pack(y.o, run), "3_organisational_boundary"
    inside = {e["entity_name"]: e["inside_boundary_in_period"]
              for e in now["sections"][s3]["entities"]}
    assert inside == {"Group": True, "Plant": True, "Later": False}
    assert now["pack"]["pack_version"] == "evp-v17"
    assert plain["pack"]["pack_version"] == "evp-v16"           # its joint control is stated
    assert all("inside_boundary_in_period" not in e for e in plain["sections"][s3]["entities"])
    # It is listed, outside, and is in none of the accounting groups Scope 1 and 2 are split by.
    shown = y.o.ok(y.o.get("/results/summary", run_id=run))["consolidation"]
    assert [e["name"] for e in shown["entities"] if e.get("inside_boundary_in_period") is False
            ] == ["Later"]
    groups = shown["disaggregation_by_accounting_group"]
    assert "unclassified" not in groups
    assert not any("Later" in g["entities"] for g in groups.values())


def test_the_rows_a_run_froze_are_all_kept(live):  # noqa: F811
    y = Years(live)
    y.declare("Later", effective_from="2026-06-01")
    run = y.run(2025)
    with live.Session() as db:
        assert {r.entity_name for r in db.query(RunEntityBoundary).filter_by(run_id=run)} == {
            "Group", "Later"}

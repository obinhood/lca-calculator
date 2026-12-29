"""A company bought, or sold, in the middle of a year.

Every such year was refused for good: "inside the boundary for only part of the reporting
period — the engine does not time-slice a share within a period; split the reporting period",
which no split of a filed calendar year answers, and the year after it was then refused as a
comparison. What matters is whether the lines counted of it are of the days it was inside. The
run freezes how many are not, and those are refused.

By hand, gas at 0.18316 kg/kWh: 10,000 kWh = 1,831.6 kg, and 5,000 kWh of the plant's 915.8 kg.
"""
import re

import pytest

from app.models import CalculationRun, RunEntityBoundary
from app.reports.comparative import prior_period_candidates
from app.services.boundary_days import DAYS_CHECK, NOT_ASKED
from app.services.evidence_pack import _as_computed
from app.services.run_integrity import boundary_gate
from app.services.sbti_criteria import _base_run_currency
from tests.refusal_cases_util import compute, names_only_routes, numbered, pack
from tests.report_gates_util import GAS_KG_PER_KWH, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import MOVED, PART, WHY, Years, found, kg, texts
from tests.test_removals_outside_an_entitys_days import removed

FILED = ("entity Plant was inside the boundary for only part of the reporting period — the "
         "engine does not time-slice a share within a period; split the reporting period")
OFF, ON = "fall on other days, or state none", "all that is counted of it falls on those days"
S3 = "3_organisational_boundary"


class Bought(Years):
    """The plant is the group's from 1 July 2025, unless told otherwise."""

    def __init__(self, api, **facts):
        super().__init__(api, **{**({} if "effective_to" in facts
                                    else {"effective_from": "2025-07-01"}), **facts})

    def bill(self, day, quantity=5000, window=None, category="gas"):
        """An activity of the plant's dated `day`; the id."""
        self.o.upload([(day, category, "", f"bill of {day}", quantity, "kWh", "GB")],
                      f"{day}-{category}.csv")
        last = max(a["id"] for a in self.o.ok(self.o.get("/activities"))["items"])
        self.o.ok(self.o.post("/activities/entity", entity_id=self.plant,
                              activity_ids=str(last)))
        if window:
            self.window(last, *window)
        return last

    def window(self, activity, start, end):
        self.o.ok(self.o.post("/activities/coverage_window", activity_ids=str(activity),
                              coverage_start=start, coverage_end=end))

    def off(self, run):
        with self.api.Session() as db:
            return db.query(RunEntityBoundary.off_days_count).filter_by(
                run_id=run, entity_id=self.plant).scalar()

    def claim(self, run):
        return self.ask(lambda db, r: boundary_gate(db, r, label="reporting",
                                                    quantity="the claim"), run)


def test_the_year_a_plant_is_bought_in_is_filed(live):  # noqa: F811
    y = Bought(live)
    y.bill("2025-08-15")
    run = y.run(2025)
    assert kg(y.o, run) == pytest.approx(15_000 * GAS_KG_PER_KWH)
    assert y.says(run, PART) == [
        f"entities ['Plant'] were inside the boundary for {PART[4:]} (Plant from 2025-07-01): "
        f"{ON}, by the days it covers, or by its date where it states none"]
    assert y.claim(run) is None and y.off(run) == 0
    gate = y.o.ok(y.o.get("/results/summary", run_id=run))["consolidation"]
    assert not [b for b in gate["blockers"] if "Plant" in b]
    now = pack(y.o, run)
    assert now["pack"]["pack_version"] == "evp-v18"
    assert {e["entity_name"]: e["off_days_count"] for e in now["sections"][S3]["entities"]} == {
        "Group": None, "Plant": 0}


@pytest.mark.parametrize("report", ["secr", "esrs_e1"])
def test_the_year_after_states_the_year_of_the_purchase_beside_it(live, report):  # noqa: F811
    """Both years are stated, and what the purchase added is not called a rise."""
    y = Bought(live)
    y.bill("2025-08-15")
    y.bill("2026-02-15", 10_000)
    before, run = y.run(2025), y.run(2026)
    assert MOVED in y.moved(before, run)
    body = y.o.report(report, run_id=run, comparative_run_id=before)
    said = str(body)
    assert "'reason_code': 'ownership_changed'" in said and FILED[:60] not in said
    assert "is refused in its own right" not in said
    # And once where the first year was computed before it was asked.
    before_it_was_asked(y, before)
    b = found(y.o.report(report, run_id=run, comparative_run_id=before), "comparative_run")
    assert len([t for t in b["blockers"] if NOT_ASKED[1:] in t]) == 1


# --- of which days a line is ---------------------------------------------------------------

@pytest.mark.parametrize("held, day, window, off", [
    ({}, "2025-07-01", None, 0), ({}, "2025-06-30", None, 1),
    (dict(effective_to="2025-06-30"), "2025-06-30", None, 0),
    (dict(effective_to="2025-06-30"), "2025-07-01", None, 1),
    # A bill dated after the days it covers, on either side of the purchase.
    ({}, "2025-07-05", ("2025-06-01", "2025-06-30"), 1),
    ({}, "2025-06-20", ("2025-07-01", "2025-07-31"), 0),
    ({}, "2025-07-20", ("2025-06-15", "2025-07-14"), 1),        # straddles it
    (dict(effective_to="2025-06-30"), "2025-07-20", ("2025-06-15", "2025-07-14"), 1),
    # Only what the period holds of a window is counted in it.
    ({}, "2026-01-20", ("2025-12-15", "2026-01-14"), 0),
    (dict(effective_from="2025-01-10", effective_to="2025-09-30"), "2025-01-20",
     ("2024-12-15", "2025-01-14"), 1),
    (dict(effective_to="2025-09-30"), "2025-01-20", ("2024-12-15", "2025-01-14"), 0)])
def test_a_line_is_of_the_days_it_was_consumed_on(live, held, day, window, off):  # noqa: F811
    y = Bought(live, **held)
    y.bill(day, window=window)
    run = y.run(2025)
    assert y.off(run) == off
    assert len(y.says(run, OFF)) == off and bool(y.claim(run)) == bool(off)
    assert len(y.says(run, ON)) == 1 - off


def test_electricity_is_counted_once_though_it_is_two_lines(live):  # noqa: F811
    y = Bought(live)
    y.bill("2025-02-15", category="electricity")
    y.bill("2025-08-15", category="electricity")
    run = y.run(2025)
    assert y.off(run) == 1
    assert "and 1 of the activities and removals" in y.says(run, OFF)[0]


# --- what puts it right --------------------------------------------------------------------

@pytest.mark.parametrize("fix", ["the entity's days", "the line's days", "void"])
def test_a_line_of_other_days_is_refused_and_each_way_out_clears_it(live, fix):  # noqa: F811
    y = Bought(live)
    good, wrong = y.bill("2025-08-15"), y.bill("2025-02-20")
    run = y.run(2025)
    (text,) = y.says(run, OFF)
    names_only_routes(text)
    assert "Plant from 2025-07-01" in text and "record again" in text
    assert numbered(text, "activities") == [wrong] and good != wrong
    if fix == "the entity's days":
        y.correct(effective_from="2025-02-01")
    elif fix == "the line's days":
        y.window(wrong, "2025-07-01", "2025-07-31")
    else:
        y.o.ok(y.o.post(f"/activities/{wrong}/void", {"reason": WHY}))
    (text,) = y.says(run, OFF)                                  # done: only the run is left
    assert "/entities/" not in text and "/void" not in text
    again = compute(y.o, text)
    assert not y.says(again, OFF) and y.claim(again) is None
    assert kg(y.o, again) == pytest.approx(
        (15_000 if fix == "void" else 20_000) * GAS_KG_PER_KWH)
    assert f"Run #{again} is a sound, current" in y.says(run, OFF)[0]


@pytest.mark.parametrize("day, off", [("2025-08-31", 0), ("2025-06-30", 1), (None, 1)])
def test_a_removal_is_of_the_day_it_states(live, day, off):  # noqa: F811
    """One that states none is counted, and nothing shows it was the group's."""
    y = Bought(live)
    record = removed(y, **({"as_of_date": day} if day else {}))
    run = y.run(2025)
    assert y.off(run) == off and bool(y.claim(run)) == bool(off)
    if off:
        (text,) = y.says(run, OFF)
        names_only_routes(text)
        assert f"removals {record}: POST /removals/{{removal_id}}/void" in text
        assert "coverage_window" not in text and "/activities/" not in text     # it is none
        # Without its period it was recorded, 200, and in no run.
        stated = dict(re.findall(r"(\w+)=(\d+)", text.split("record again")[1].split(". ")[0]))
        assert stated == {"entity_id": str(y.plant), "reporting_period_id": str(y.p[2025])}
        y.o.ok(y.o.post(f"/removals/{record}/void", {"reason": WHY}))
        removed(y, entity=None, as_of_date="2025-08-31", **stated)
        again = compute(y.o, y.says(run, OFF)[0])
        assert not y.says(again, OFF) and y.off(again) == 0
        with y.api.Session() as db:
            assert db.get(CalculationRun, again).total_removals_co2e == pytest.approx(1000)


def test_the_part_of_a_bill_recorded_again_is_the_entitys(live):  # noqa: F811
    """3,000 kWh from 15 June to 14 July of a plant held at 40% from 1 July: 1,400 are of its
    days. (10,000 + 0.4 x 1,400) x 0.18316 = 1,934.17 kg. The step named the upload alone, and
    what is uploaded is the organisation's own: 11,400 x 0.18316 = 2,088.02, nothing refused."""
    y = Bought(live, approach="equity_share", equity_share_pct=40)
    wrong = y.bill("2025-07-20", 3000, window=("2025-06-15", "2025-07-14"))
    run = y.run(2025)
    (text,) = y.says(run, OFF)
    names_only_routes(text)
    step = text.split("record again")[1]
    assert step.index("/activities/upload_csv") < step.index("/activities/entity")
    assert f"entity_id={y.plant}" in step and "/removals" not in step
    y.o.ok(y.o.post(f"/activities/{wrong}/void", {"reason": WHY}))
    y.bill("2025-07-20", 1400, window=("2025-07-01", "2025-07-14"))
    again = compute(y.o, y.says(run, OFF)[0])
    assert y.claim(again) is None
    assert kg(y.o, again) == pytest.approx(1934.1696)


@pytest.mark.parametrize("held, its, other", [
    ({}, "2025-08-15", "2025-02-20"),
    (dict(effective_to="2025-06-30"), "2025-02-15", "2025-08-20")])
def test_what_came_in_since_is_named_before_the_run_is_computed_again(
        live, held, its, other):  # noqa: F811
    """A bill of other days entered after the run made every new run refused, and the old one
    went on asking for a new run."""
    y = Bought(live, **held)
    y.bill(its)
    run = y.run(2025)
    before_it_was_asked(y, run)
    late, gone = y.bill(other), removed(y, as_of_date=other)
    removed(y, as_of_date=its)
    # In no run of the year: another year's, one that has no factor, one dated after it.
    y.bill("2026-02-15"), y.bill(other, category="unheard of")
    removed(y, year=2024, as_of_date="2024-02-20"), removed(y, as_of_date="2026-02-20")
    for text in (*y.says(run, PART), y.claim(run)):
        assert numbered(text, "activities") == [late] and numbered(text, "removals") == [gone]
    y.o.ok(y.o.post(f"/activities/{late}/void", {"reason": WHY}))
    y.o.ok(y.o.post(f"/removals/{gone}/void", {"reason": WHY}))
    assert "/void" not in y.claim(run)
    assert y.claim(compute(y.o, y.claim(run))) is None


def test_two_entities_are_put_right_in_one_go(live):  # noqa: F811
    """What is recorded again for a frozen year goes to the period opened in its place."""
    y = Bought(live)
    first, one, gone = y.plant, y.bill("2025-02-20"), removed(y, as_of_date="2025-02-20")
    second = y.plant = y.declare("Mill", effective_from="2025-04-01")
    two = y.bill("2025-03-20")
    run = y.run(2025)
    y.o.ok(y.o.post(f"/reporting_periods/{y.p[2025]}/freeze"))
    text = y.claim(run)
    names_only_routes(text)
    assert "(Mill from 2025-04-01, Plant from 2025-07-01), and 3 of the" in text
    assert numbered(text, "activities") == [one, two] and numbered(text, "removals") == [gone]
    upload, removal = text.split("record again")[1].split("; POST /removals")
    assert f"entity_id= that of the entity it is of ({first}, {second})" in upload
    assert f"entity_id={first} and reporting_period_id= the new period's id" in removal


@pytest.mark.parametrize("facts", [
    dict(approach="equity_share", equity_share_pct=0), dict(operational_control=False)])
@pytest.mark.parametrize("held", [{}, dict(effective_to="2024-12-31")])
def test_one_none_of_is_the_groups_stands_in_no_claims_way(live, facts, held):  # noqa: F811
    """At 0% nothing of it is in the total: 10,000 kWh, 1,831.6 kg, whatever its days."""
    y = Bought(live, **facts, **held)
    y.bill("2025-02-20")
    removed(y, as_of_date="2025-02-20")
    run = y.run(2025)
    assert kg(y.o, run) == pytest.approx(10_000 * GAS_KG_PER_KWH)
    assert y.claim(run) is None and y.ask(_base_run_currency, run) is None


@pytest.mark.parametrize("bounds", [dict(end_date="2025-12-31"), None])
def test_a_run_that_reaches_back_past_the_purchase_is_asked_too(live, bounds):  # noqa: F811
    """A period that states no first day holds every day before the last, and a run of no
    period every day: February's bill was counted, and "none counted outside its days"."""
    y = Bought(live)
    wrong, good = y.bill("2025-02-20"), y.bill("2025-08-15")
    if bounds:
        p = y.o.ok(y.o.post("/reporting_periods", label="Open", **bounds))["id"]
        y.o.screen(p)
        run = y.o.run(p)
    else:
        run = y.o.ok(y.o.post("/calculate/run"))["run"]["id"]
    text = y.claim(run)
    names_only_routes(text)
    assert OFF in text and numbered(text, "activities") == [wrong] and good != wrong
    assert ("reporting period" in text.split("(")[0]) == bool(bounds)
    y.o.ok(y.o.post(f"/activities/{wrong}/void", {"reason": WHY}))
    again = compute(y.o, y.claim(run))
    assert y.claim(again) is None and y.off(again) == 0
    assert not y.says(again, "inside the boundary for only")    # no day of a period is missed
    # One computed before it was asked says so where a claim rests on it.
    filed = [c for c in texts(y.o, again) if "Plant" in c]
    before_it_was_asked(y, again)
    assert NOT_ASKED[1:] in y.claim(again)
    assert [c for c in texts(y.o, again) if "Plant" in c] == filed


@pytest.mark.parametrize("report", ["removals", "ets_mrv", "issb_s2"])
def test_a_claim_over_a_line_of_other_days_is_refused(live, report):  # noqa: F811
    y = Bought(live)
    y.bill("2025-02-20")
    removed(y, entity=None)
    run = y.run(2025)
    assert [b for b in y.o.report(report, run_id=run)["blockers"] if OFF in b]


def test_a_base_year_that_counts_other_days_says_which(live):  # noqa: F811
    y = Bought(live)
    wrong = y.bill("2025-02-20")
    why = y.ask(_base_run_currency, y.run(2025))
    names_only_routes(why)
    assert "inside the boundary on only some days of its period, on others too" in why
    assert numbered(why, "activities") == [wrong]
    y.o.ok(y.o.post(f"/activities/{wrong}/void", {"reason": WHY}))
    run = y.run(2025)
    assert y.ask(_base_run_currency, run) is None
    # Of one computed before it was asked that is not known, and is not said.
    y.bill("2025-08-15")
    run = y.run(2025)
    before_it_was_asked(y, run)
    why = y.ask(_base_run_currency, run)
    assert "on others too" not in why and "before it was asked" in why and "'Plant'" in why


def test_a_year_that_counts_other_days_is_no_comparison(live):  # noqa: F811
    y = Bought(live)
    wrong = y.bill("2025-02-20")
    y.run(2025)
    y.o.ok(y.o.post(f"/activities/{wrong}/void", {"reason": WHY}))
    right, run = y.run(2025), y.run(2026)

    def offered():
        return y.ask(lambda db, r: [c["run_id"] for c in prior_period_candidates(
            db, r.organisation_id, r)], run)
    assert offered() == [right]
    # Sound, current and of this boundary, and it counts another day than the plant's.
    y.bill("2025-02-20")
    y.run(2025)
    assert offered() == []


# --- a run filed before this was asked ------------------------------------------------------

def before_it_was_asked(y, run):
    with y.api.Session() as db:
        db.query(RunEntityBoundary).filter_by(run_id=run).update({"off_days_count": None})
        db.commit()


def test_a_run_filed_under_the_old_refusal_keeps_its_words_and_its_stamp(live):  # noqa: F811
    y = Bought(live)
    y.bill("2025-08-15")
    run = y.run(2025)
    before_it_was_asked(y, run)
    now = pack(y.o, run)
    assert now["pack"]["pack_version"] == "evp-v16"             # its joint control is stated
    assert "off_days_count" not in str(now["sections"][S3])
    assert FILED in now["sections"]["9_methodology"]["consolidation"]["blockers"]
    days = [c for c in now["sections"]["10_readiness_and_standard"]["checks"]
            if c["check"] == DAYS_CHECK]
    assert [NOT_ASKED in c["detail"] and "Plant from 2025-07-01" in c["detail"]
            for c in days] == [True]
    stamped = _as_computed(now["sections"])["10_readiness_and_standard"]
    assert DAYS_CHECK not in [c["check"] for c in stamped["checks"]]
    # What is served names the way out, and it is one.
    (text,) = y.says(run, PART)
    names_only_routes(text)
    assert "split" not in text and NOT_ASKED[1:] in text and "falls on" in text
    assert NOT_ASKED[1:] in y.claim(run)
    again = compute(y.o, text)
    assert y.claim(again) is None and y.says(again, ON)
    assert f"Run #{again} is a sound, current" in y.says(run, PART)[0]


def test_one_nothing_was_counted_of_stands_in_no_claims_way(live):  # noqa: F811
    """Its disclosure repeats what it was filed with; no total rests on it."""
    y = Bought(live)
    run = y.run(2025)
    assert not y.says(run, PART)
    before_it_was_asked(y, run)
    assert y.says(run, PART) and y.claim(run) is None

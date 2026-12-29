"""The base of a change is a run of earlier days, in GRI 305-5 and EcoVadis as in SECR and E1.

Measured on cf089f40, each ready: another run of the reporting period as the base, or one of
another period over its dates, gave a change of 0.0; the year after as the base of the year
before gave a rise as a reduction. SECR and ESRS E1 refuse those pairs, and theirs is the
question asked here (`prior_period.not_earlier`). They ask besides that the comparative be
the period immediately before, which a base year need not be.

By hand, gas at 0.18316 kg/kWh: 15,000 kWh in 2024 = 2.7474 t, 10,000 kWh in 2025 and in 2026
= 1.8316 t each, a fall of 0.9158 t.
"""
import pytest

from app.models import ReportingPeriod
from tests.refusal_cases_util import edit
from tests.report_gates_util import seeded  # noqa: F401  (fixture)
from tests.test_a_sale_is_not_a_cut import (
    BIG, FALL, PCT, SMALL, YEAR, comparative, ecovadis, gri, iso, no_evidence, withheld)
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import Years, found

ONE_PERIOD, NOT_BEFORE = "SAME reporting period", "does not end before"
REMEDY = "Pass the run of an earlier period as {}, or leave it out."


def over(y, start, end, spelt=None):
    """A run of a new period over those days, `spelt` as a period kept from before."""
    p = y.o.period(f"{start}..{end}", start, end)
    y.o.screen(p)
    run = y.o.run(p)
    if spelt:
        edit(y.api, lambda db: db.query(ReportingPeriod).filter_by(id=p).update(
            dict(zip(("start_date", "end_date"), spelt))))
    return run


@pytest.mark.parametrize("base_is, words, total", [
    ("another run of the period", ONE_PERIOD, SMALL),
    ("another period over its dates", NOT_BEFORE, SMALL),
    ("its dates in the older spelling", NOT_BEFORE, SMALL),
    ("a quarter of it", NOT_BEFORE, SMALL), ("a year that ends inside it", NOT_BEFORE, None),
    ("a year that ends on its first day", NOT_BEFORE, BIG),
    ("the year after", NOT_BEFORE, SMALL)])
def test_a_base_that_is_not_earlier_is_refused_as_the_comparatives_refuse_it(
        live, base_is, words, total):  # noqa: F811
    y = Years(live, plant_in=(2024,))
    run = y.run(2025)
    base = {
        "another run of the period": lambda: y.run(2025),
        "another period over its dates": lambda: over(y, "2025-01-01", "2025-12-31"),
        "its dates in the older spelling": lambda: over(
            y, "2025-01-01", "2025-12-31", ("20250101", "20251231")),
        "a quarter of it": lambda: over(y, "2025-01-01", "2025-03-31"),
        "a year that ends inside it": lambda: over(y, "2024-02-01", "2025-01-31"),
        "a year that ends on its first day": lambda: over(y, "2024-01-02", "2025-01-01"),
        "the year after": lambda: y.run(2026)}[base_is]()
    for ask, name, ready in ((gri, "base_run_id", "disclosure_ready"),
                             (ecovadis, "baseline_run_id", "assessment_ready")):
        body, block, _ = asked = ask(y.o, base, run)
        withheld(asked, "not_a_prior_period", words)
        [said] = body["blockers"]
        assert words in said and said.endswith(REMEDY.format(name))
        assert body[ready] is False and "elapsed time" not in block["reason"]
        assert block.get("market_based_reason", block["reason"]) == block["reason"]
        kept = block.get("base_total_location_based_tco2e", block.get("baseline_tco2e"))
        assert kept == (total or kept) and kept > 0
    no_evidence(body)
    for report in ("secr", "esrs_e1"):
        r = y.o.report(report, run_id=run, comparative_run_id=base,
                       **(YEAR if report == "secr" else {}))
        c = found(r, "comparative_run")
        assert c["reason_code"] == "not_a_prior_period" and words in c["reason"]


def test_a_baseline_of_no_emissions_is_refused_for_its_days_too(live):  # noqa: F811
    """No gas was burnt in April to June. No trend is stated from such a run, and one of the
    same quarter was no blocker."""
    y = Years(live, plant_in=(2024,))
    earlier, spring, again = (over(y, *days) for days in (
        ("2024-04-01", "2024-06-30"), ("2025-04-01", "2025-06-30"), ("2025-04-01", "2025-06-30")))
    for base, said in ((earlier, 0), (again, 1), (spring, 1)):
        r = y.o.report("ecovadis", run_id=spring, baseline_run_id=base)
        assert r["trend_vs_baseline"] is None
        assert "baseline run has no emissions to compare against" in (
            r["pillars"]["actions"]["gaps"])
        assert len([b for b in r["blockers"] if b.startswith("trend_vs_baseline: ")
                    and b.endswith(REMEDY.format("baseline_run_id"))]) == said, r["blockers"]


def test_a_base_year_need_not_be_the_year_before(live):  # noqa: F811
    """2025 lies between, with a run on file: SECR refuses 2024 beside 2026, and a base year
    is any earlier one."""
    y = Years(live, plant_in=(2024,))
    base, _, run = y.run(2024), y.run(2025), y.run(2026)
    r, _, change = gri(y.o, base, run)
    assert change == (FALL, FALL) and r["blockers"] == []
    r, _, change = ecovadis(y.o, base, run)
    assert change == (-FALL, PCT, "reduction") and r["blockers"] == []
    c = found(y.o.report("secr", run_id=run, comparative_run_id=base, **YEAR), "comparative_run")
    assert "is not the period immediately preceding" in c["reason"]


def test_a_base_year_restated_in_a_new_period_is_the_base_of_a_later_year(live):  # noqa: F811
    """The run a frozen base year is replaced by, and the filed one it replaces."""
    y = Years(live, plant_in=(2024,))
    filed, run = y.run(2024), y.run(2025)
    y.o.ok(y.o.post(f"/reporting_periods/{y.p[2024]}/freeze"))
    restated = over(y, "2024-01-01", "2024-12-31")
    for base in (filed, restated):
        for ask, change in ((gri, (FALL, FALL)), (ecovadis, (-FALL, PCT, "reduction"))):
            r, block, stated = ask(y.o, base, run)
            assert stated == change and block["reason_code"] is None
            assert r["blockers"] == []
        assert comparative(y.o, base, run)[1]["status"] == "computed"
    # The one beside the other is no change: both are 2024.
    withheld(gri(y.o, filed, restated), "not_a_prior_period", NOT_BEFORE)


@pytest.mark.parametrize("days, words", [
    (None, "must both be scoped to a reporting period"),
    (("01/01/2025", "31/12/2025"), "period length cannot be determined")])
def test_days_that_are_not_known_are_not_said_to_be_the_same(live, days, words):  # noqa: F811
    """Two runs of no period, or of dates that are no dates. Refused already, by the length
    of the periods, for that reason and once; the comparatives do the same."""
    y = Years(live, plant_in=(2024,))
    base, run = ((y.o.ok(y.o.post("/calculate/run"))["run"]["id"] for _ in range(2))
                 if days is None else
                 (over(y, "2025-01-01", "2025-12-31", days) for _ in range(2)))
    for ask in (gri, ecovadis):
        body, *_ = asked = ask(y.o, base, run)
        withheld(asked, "not_comparable", words)
        assert len([b for b in body["blockers"] if words in b]) == 1, body["blockers"]
    c = found(y.o.report("secr", run_id=run, comparative_run_id=base, **YEAR), "comparative_run")
    assert c["reason_code"] == "not_comparable"


def test_two_scenarios_of_the_same_days_are_iso_14064_2s_normal_case(live):  # noqa: F811
    """The plant's gas voided between two runs of 2025: 15,000 kWh against 10,000."""
    y = Years(live, plant_in=(2025,))
    base = y.run(2025)
    y.o.ok(y.o.post(f"/activities/{y.rows[0]}/void", {"reason": "The boiler was replaced."}))
    r, block, change = iso(y.o, base, y.run(2025))
    assert change == (FALL,) * 4 + (True, True)
    assert block["reason_code"] is None and r["blockers"] == []

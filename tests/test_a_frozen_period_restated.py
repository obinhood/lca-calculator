"""A frozen period is recomputed in another over the same dates, and that run is found.

Nothing unfreezes a period and it takes no new run (400), so the remedies say to open another
over its dates. The lookup of a recomputation asked for a run of the same period, by id.
Measured on 8b767070: the restated run, sound, current and refused for nothing the filed one
was, was never offered, so the filed run went on saying to open another period; the target on
it named no run to re-base on; and SBTi C8.3 could not be determined however often the base
year was restated. Gas at 0.18316 kg/kWh throughout.

While a period is open its own recomputation is one call away, and another period's run is
nobody's answer for it. Both databases.
"""
import pytest

from app.models import CalculationRun, ReportingPeriod
from app.services.run_integrity import base_period_recomputation, recompute_call
from tests.refusal_cases_util import POWER, compute, edit, org, pack, refusal, uncategorised
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

NO_CATEGORY = "carry no GHGP category"
YEAR = ("2025-01-01", "2025-12-31")


def freeze(o, period):
    o.ok(o.post(f"/reporting_periods/{period}/freeze"))


def found_for(api, run):
    with api.Session() as db:
        fresh = base_period_recomputation(db, db.get(CalculationRun, run))
        return fresh.id if fresh is not None else None


def test_the_restated_run_is_offered_in_place_of_the_filed_one(live):  # noqa: F811
    o, run = uncategorised(live)
    freeze(o, o.p)
    was = pack(o, run)["pack"]["content_hash"]
    o.ok(o.post("/activities/ghgp-categories", category="waste", ghgp_category=5))
    fresh = o.period("FY25 restated")
    o.screen(fresh, included=(5,))
    again = compute(o, refusal(o, run, NO_CATEGORY))
    text = refusal(o, run, NO_CATEGORY)
    assert f"Run #{again} is a sound, current" in text, text
    assert f"in reporting period {fresh} (period {o.p} is frozen)" in text, text
    assert refusal(o, again, NO_CATEGORY) is None
    # The restated period is frozen in its turn, and is as good an answer.
    freeze(o, fresh)
    assert refusal(o, run, NO_CATEGORY) == text
    assert pack(o, run)["pack"]["content_hash"] == was


@pytest.mark.parametrize("why, offered", [
    ("frozen", True), ("legacy dates", True), ("open", False), ("other dates", False),
    ("another tenant's", False), ("out of date", False), ("no dates", False),
    ("another vintage", False)])
def test_what_counts_as_a_recomputation(live, why, offered):  # noqa: F811
    o = org(live, POWER)
    if why == "no dates":
        edit(live, lambda db: db.query(ReportingPeriod).filter_by(id=o.p).update(
            {"start_date": None}))
    run = o.run(o.p)
    if why != "open":
        freeze(o, o.p)
    if why == "legacy dates":           # as a filed run's period may hold them
        edit(live, lambda db: db.query(ReportingPeriod).filter_by(id=o.p).update(
            {"start_date": "20250101"}))
    there = o
    if why == "another tenant's":
        there = live.org("Other")
        there.upload([POWER])
    start = None if why == "no dates" else YEAR[0]
    end = "2025-12-30" if why == "other dates" else YEAR[1]
    second = there.ok(there.post("/reporting_periods", label="FY25 restated", end_date=end,
                                 **({"start_date": start} if start else {})))["id"]
    fresh = there.ok(there.post("/calculate/run", reporting_period_id=second, gwp_set=(
        "AR5" if why == "another vintage" else "AR6")))["run"]["id"]
    if why == "out of date":
        o.upload([("2025-08-15", "electricity", "", "Late", 10, "kWh", "GB")], "late.csv")
    assert found_for(live, run) == (fresh if offered else None)
    # The call that computes the next run names a period of the organisation's own dates.
    with live.Session() as db:
        call = recompute_call(db, db.get(CalculationRun, run))
    assert ("open another reporting period" in call) == (why in (
        "other dates", "another tenant's", "no dates")), call


# --- who else asks -------------------------------------------------------------------

def _late_bill(live):
    """A base year of 10,000 kWh of gas, frozen, to which a bill of 10,000 is added since:
    1,831.6 kg as filed, 3,663.2 kg as the data now stands."""
    o = live.org("Base")
    o.consolidate()
    base_year, year = o.period("FY25"), o.period("FY26", "2026-01-01", "2026-12-31")
    o.upload([("2025-06-01", "gas", "", "Boiler", 10_000, "kWh", "GB"),
              ("2026-06-01", "gas", "", "Boiler", 10_000, "kWh", "GB")])
    base, current = o.run(base_year), o.run(year)
    freeze(o, base_year)
    o.upload([("2025-07-01", "gas", "", "Boiler", 10_000, "kWh", "GB")], "late.csv")
    return o, base, current


def _restate(o):
    return o.run(o.period("FY25 restated"))


def test_a_target_is_re_based_on_the_restated_base_year(live):  # noqa: F811
    o, base, current = _late_bill(live)

    def target(base_run):
        return o.ok(o.post("/targets", name="T", target_type="near_term", scope_coverage="1",
                           base_year=2025, base_run_id=base_run, target_year=2030,
                           target_reduction_pct=0.42, ambition="1.5C"))["id"]

    def said(target_id):
        r = o.report("sbti", target_id=target_id, current_run_id=current, current_year=2026)
        return [b for b in r["blockers"] if "STALE" in b]
    old = target(base)
    assert "POST /targets with its base_run_id" in said(old)[0]
    fresh = _restate(o)
    (text,) = said(old)
    assert f"POST /targets with base_run_id={fresh}" in text, text
    assert said(target(fresh)) == []


def test_c83_measures_the_base_year_against_its_restatement(live):  # noqa: F811
    """1,831.6 to 3,663.2 kg of Scope 1 is +100%, past the 5% that has a base year
    recalculated. It was not determinable, before and after the restatement alike."""
    o, base, current = _late_bill(live)

    def c83():
        return o.report("sbti_v2", run_id=current, base_run_id=base)["recalculation"]
    assert c83()["determinable"] is False
    fresh = _restate(o)
    r = c83()
    assert r["determinable"] is True, r["blockers"]
    assert r["base_year_recomputation"]["run_id"] == fresh
    assert [(t["scope"], t["variation_pct"]) for t in r["triggers"]
            if t["trigger"] == "scope_variation"] == [("1", pytest.approx(100.0))]

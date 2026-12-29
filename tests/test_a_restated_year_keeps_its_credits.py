"""The credits retired for a filed year count toward the restatement of it.

A frozen period takes no new run, so a filed year is restated in another period over the
same dates. A claim counted the credits retired against runs of its own period only.
Measured on 59c95f48: 18.316 t of gas with 10 t retired is 8.316 t short as filed, and
18.316 t short restated, with nothing left to do about it: the credit registered again is
409, and so is retiring it again.

Gas at 0.18316 kgCO2e/kWh throughout: 100,000 kWh is 18.316 t, so 8.316 t is left after 10 t
retired, and 5.316 t after 13 t. Both databases.
"""
import pytest

from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

GAS = ("2025-06-01", "gas", "", "Boiler", 100_000, "kWh", "GB")
YEAR = ("2025-01-01", "2025-12-31")


def year_of(live, *rows, name="Restated"):  # noqa: F811
    """An organisation with a year of gas in period `o.p`."""
    o = live.org(name)
    o.consolidate()
    o.p = o.period()
    o.upload(list(rows or (GAS,)))
    return o


def freeze(o, period):
    o.ok(o.post(f"/reporting_periods/{period}/freeze"))


def retired(o, run, tonnes, serial, vintage=2025):
    c = o.ok(o.post("/credits", registry="puro", serial_number=serial, quantity_tco2e=tonnes,
                    credit_type="removal", vintage_year=vintage, ccp_approved=True))["id"]
    o.ok(o.post(f"/credits/{c}/retire", run_id=run))
    return c


def claim(o, run):
    n = o.report("neutrality", run_id=run)
    return n["gross_tco2e"], n["credits_applied_tco2e"], n["residual_tco2e"]


def e1_7(o, run, **params):
    return o.report("esrs_e1", run_id=run, net_revenue_millions=10, revenue_period_days=365,
                    **params)["e1_7_removals_and_credits"]["purchased_credits"]


def test_a_restated_year_counts_what_was_retired_for_the_filed_one(live):  # noqa: F811
    o = year_of(live)
    filed = o.run(o.p)
    first = retired(o, filed, 10, "PURO-1")
    freeze(o, o.p)
    was = o.report("neutrality", run_id=filed)
    assert claim(o, filed) == pytest.approx((18.316, 10.0, 8.316))

    second = o.period("FY25 restated")
    restated = o.run(second)
    assert claim(o, restated) == pytest.approx((18.316, 10.0, 8.316))
    # Which of them came from the filed year, and from which run of it.
    assert was["credits_from_restated_periods"] == []
    from_filed = [{"reporting_period_id": o.p, "run_ids": [filed], "credit_ids": [first],
                   "quantity_tco2e": 10.0}]
    n = o.report("neutrality", run_id=restated)
    assert n["credits_from_restated_periods"] == from_filed
    assert [c["applied_to_run_id"] for c in n["credits"]] == [filed]
    e7 = e1_7(o, restated)
    assert (e7["credits_retired_total_tco2e"], e7["credit_count"]) == (10.0, 1)
    assert e7["credits_from_restated_periods"] == from_filed

    # What is retired for the restatement is not the filed year's, open or frozen in turn.
    retired(o, restated, 3, "PURO-2")
    for _ in range(2):
        assert claim(o, restated) == pytest.approx((18.316, 13.0, 5.316))
        assert o.report("neutrality", run_id=filed) == was
        assert e1_7(o, filed)["credits_retired_total_tco2e"] == 10.0
        freeze(o, second)

    # Restated twice: the credits of both, each once.
    third = o.run(o.period("FY25 restated again"))
    assert claim(o, third) == pytest.approx((18.316, 13.0, 5.316))
    assert [p["reporting_period_id"] for p in o.report("neutrality", run_id=third)[
        "credits_from_restated_periods"]] == [o.p, second]


def test_retiring_it_again_says_it_counts_in_the_restated_year_already(live):  # noqa: F811
    """Refused, as it must be, and there is nothing left to do: said only where it is so. While
    the first year is open neither restates the other, and the filed one never counts what is
    retired for its restatement."""
    o = year_of(live)
    filed = o.run(o.p)
    first = retired(o, filed, 10, "PURO-1")
    second = o.period("FY25 restated")
    restated = o.run(second)

    def again(credit, run):
        r = o.post(f"/credits/{credit}/retire", run_id=run)
        assert r.status_code == 409, r.text
        return r.json()["detail"]
    assert again(first, restated) == "credit already retired"
    assert claim(o, restated) == pytest.approx((18.316, 0.0, 18.316))
    freeze(o, o.p)
    assert again(first, restated) == (
        f"credit already retired. Reporting period {second} restates period {o.p}, which is "
        f"frozen, so the credit counts toward a claim over run {restated} as it does toward one "
        f"over run {filed}: there is nothing to do")
    assert claim(o, restated) == claim(o, filed) == pytest.approx((18.316, 10.0, 8.316))

    later = retired(o, restated, 3, "PURO-2")
    assert again(later, filed) == "credit already retired"
    assert claim(o, filed) == pytest.approx((18.316, 10.0, 8.316))
    # A run of no period is of no restatement.
    assert again(first, o.run(None)) == "credit already retired"


@pytest.mark.parametrize("why, dates, frozen", [
    ("open", YEAR, False), ("a day short", ("2025-01-01", "2025-12-30"), True),
    ("a day more", ("2024-12-31", "2025-12-31"), True), ("undated", (None, None), True)])
def test_another_period_gives_nothing(live, why, dates, frozen):  # noqa: F811
    o = year_of(live)
    given = {k: v for k, v in zip(("start_date", "end_date"), dates) if v}
    other = o.ok(o.post("/reporting_periods", label=why, **given))["id"]
    retired(o, o.run(other), 10, "PURO-1")
    if frozen:
        freeze(o, other)
    run = o.run(o.p)
    assert claim(o, run) == pytest.approx((18.316, 0.0, 18.316))
    assert e1_7(o, run)["credit_count"] == 0


def test_another_organisations_filed_year_gives_nothing(live):  # noqa: F811
    theirs = year_of(live, name="Theirs")
    retired(theirs, theirs.run(theirs.p), 10, "PURO-1")
    freeze(theirs, theirs.p)
    o = year_of(live)
    assert claim(o, o.run(o.p)) == pytest.approx((18.316, 0.0, 18.316))


def test_the_restatement_is_the_year_computed_last_whichever_was_opened_first(live):  # noqa: F811
    """The refusals send a filed run to the latest open period of its dates, which may have
    been opened before it (`run_integrity.next_period`). And two frozen years never both count
    each other's: only the one computed last does."""
    o = year_of(live)
    filed_period = o.period("FY25 as filed")
    early, filed = o.run(o.p), o.run(filed_period)
    retired(o, filed, 10, "PURO-1")
    freeze(o, filed_period)
    assert claim(o, early)[1] == 0.0        # a run made before the filed year was computed
    restated = o.run(o.p)
    assert claim(o, restated)[1] == 10.0
    assert claim(o, early)[1] == 10.0       # one claim over the year's period, as before
    retired(o, restated, 3, "PURO-2")
    freeze(o, o.p)
    assert (claim(o, restated)[1], claim(o, filed)[1]) == (13.0, 10.0)


def test_the_rules_for_a_credit_are_asked_of_a_filed_years_too(live):  # noqa: F811
    """A vintage after the year, a voided entry, and a disclosure's own cutoff: 3 t of the
    16 t retired for the filed year are voided, so 13 t count, and none had been retired by
    the end of 2025. A vintage of 2026 cannot compensate 2025, in either year."""
    o = year_of(live)
    filed = o.run(o.p)
    retired(o, filed, 10, "PURO-1")
    late = retired(o, filed, 3, "PURO-2", vintage=2026)
    mistyped = retired(o, filed, 3, "PURO-3")
    freeze(o, o.p)
    o.ok(o.post(f"/credits/{mistyped}/void", {"reason": "The serial was mistyped."}))
    restated = o.run(o.period("FY25 restated"))
    for run in (filed, restated):
        n = o.report("neutrality", run_id=run)
        assert n["credits_applied_tco2e"] == 13.0
        assert [b for b in n["blockers"] if "vintage 2026" in b and f"#{late} " in b], n
        assert e1_7(o, run, credits_as_of="2025-12-31")["credit_count"] == 0

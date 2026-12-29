"""What a filed year answers does not move when another year over its dates is filed later.

A frozen period is restated in another over the same dates, and which of two restates the
other was read from the order of their runs, whichever was filed first. Measured on 2e671193:
a draft is computed and has 10 t retired; the year is computed after it, has 9 t retired and
is filed, 9.316 t short and not neutral. Then the draft was filed, and the filed year had 19 t
and was neutral: nobody had touched it. Its hourly report went from 3.8462% and 750.0 kg to
7.6923% and 720.0 kg the same way. The freeze is timed now (reporting_periods.frozen_at), and
a year restates those filed before it.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh is 18.316 t. The hourly figures are derived in
tests/test_a_restated_year_keeps_its_hourly_certificates.py. Both databases.
"""
from datetime import datetime, timedelta, timezone
from itertools import permutations

import pytest

from app.models import ReportingPeriod
from app.services import calc
from tests.refusal_cases_util import edit
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import claim, e1_7, freeze, retired, year_of
from tests.test_a_restated_year_keeps_its_hourly_certificates import (DAY, ONE, TWO, another,
                                                                     day_of, hourly, of_filed)
from tests.test_a_restated_year_keeps_its_hourly_certificates import retired as certified
from tests.test_activity_void_races import _client, live  # noqa: F401  (live: both databases)
from tests.test_hourly_certificates_counted_once import figures
from tests.test_pact_withdrawn_concurrency import before_first
from tests.test_removals_carried_to_a_restated_year import removal


def filed_at(o):
    """{period: when it was filed}, as the list of periods says."""
    return {p["id"]: p["frozen_at"] for p in o.ok(o.get("/reporting_periods"))["items"]}


def forget(live, *periods):  # noqa: F811
    """Leave them frozen as they were before the time of a freeze was recorded."""
    edit(live, lambda db: db.query(ReportingPeriod).filter(
        ReportingPeriod.id.in_(periods)).update({"frozen_at": None}))


def test_a_draft_filed_later_gives_the_filed_year_nothing(live):  # noqa: F811
    o = year_of(live)
    draft = o.period("FY25 draft")
    first = o.run(draft)
    retired(o, first, 10, "PURO-1")
    filed = o.run(o.p)
    retired(o, filed, 9, "PURO-2")
    freeze(o, o.p)
    was = o.report("neutrality", run_id=filed)
    assert (claim(o, filed), was["neutral"]) == (pytest.approx((18.316, 9.0, 9.316)), False)
    freeze(o, draft)
    assert o.report("neutrality", run_id=filed) == was
    assert e1_7(o, filed)["credits_retired_total_tco2e"] == 9.0
    # The draft was filed after it, so it is the one that restates.
    assert claim(o, first) == pytest.approx((18.316, 19.0, -0.684))
    assert e1_7(o, first)["credits_retired_total_tco2e"] == 19.0


def test_a_draft_day_filed_later_gives_the_filed_one_nothing(live):  # noqa: F811
    o = day_of(live)
    draft = another(o, "D1 draft")
    theirs = certified(o, draft)
    o.run(draft)
    o.run(o.p)
    mine = certified(o, o.p, "GC-0002", hour=1)
    freeze(o, o.p)
    assert figures(hourly(o, o.p)) == ONE
    freeze(o, draft)
    r = hourly(o, o.p)
    assert (figures(r), of_filed(r)) == (ONE, {})
    r = hourly(o, draft)
    assert (figures(r), of_filed(r)) == (TWO, {o.p: (100.0, [mine])})
    assert theirs != mine


def answers(o, period, run):
    """What the period's reports say of the year it may restate: the credits counted, in the
    claim and in E1-7, the certificates, and the removals it lacks, up to what to do about
    them (which names the period open at the time)."""
    r, warned = hourly(o, period), o.report("removals", run_id=run)["warnings"]
    n = o.report("neutrality", run_id=run)
    return (n["credits_applied_tco2e"], n["neutral"],
            e1_7(o, run)["credits_retired_total_tco2e"], figures(r)[0], sorted(of_filed(r)),
            [w.split(": no figure")[0] for w in warned])


@pytest.mark.parametrize("order", list(permutations((0, 1, 2))), ids=str)
def test_whatever_is_computed_opened_or_filed_since(live, order):  # noqa: F811
    """Three periods over a day, computed in the order they were opened and filed in every
    other. They hold 1, 2 and 4 t of credits, a certificate of 100 kWh each, and a removal
    each, so what one answers says whose it counts: its own and those filed before it. Then a
    fourth is opened, computed and filed."""
    o = day_of(live)
    periods = [o.p, another(o, "Second"), another(o, "Third")]
    runs, tonnes = [], (1, 2, 4)
    for n, p in enumerate(periods):
        certified(o, p, f"GC-{n}", hour=n)
        removal(o, p, tonnes[n], storage_medium=f"plot {n}", as_of_date=DAY[0])
        runs.append(o.run(p))
        retired(o, runs[n], tonnes[n], f"PURO-{n}", vintage=2026)
    filed = {}

    def nothing_moved():
        for n, was in filed.items():
            assert answers(o, periods[n], runs[n]) == was, (order, n)
    for k, n in enumerate(order):
        freeze(o, periods[n])
        nothing_moved()
        before = order[:k]
        filed[n] = answers(o, periods[n], runs[n])
        credits = float(sum(tonnes[i] for i in (*before, n)))
        assert filed[n][:5] == (credits, True, credits, 100.0 * (k + 1),
                                sorted(periods[i] for i in before))
        (said,) = filed[n][5] if before else ("",)
        assert [i for i in range(3) if f"removal of {float(tonnes[i])} t" in said] == sorted(
            before), said
    fourth = another(o, "Fourth")
    nothing_moved()
    last = o.run(fourth)
    nothing_moved()
    assert answers(o, fourth, last)[0] == 7.0
    freeze(o, fourth)
    nothing_moved()


def test_a_day_filed_on_its_hourly_report_alone_is_restated_like_any_other(live):  # noqa: F811
    """A certificate is retired against a period and not a run of it, so a day may be filed
    without one. Its restatement was 0% matched, for want of a run to tell their order by."""
    o = day_of(live)
    mine = certified(o, o.p)
    freeze(o, o.p)
    second = another(o)
    for _ in range(2):
        r = hourly(o, second)
        assert (figures(r), of_filed(r)) == (ONE, {o.p: (100.0, [mine])})
        o.run(second)
    freeze(o, second)
    assert (figures(hourly(o, second)), figures(hourly(o, o.p))) == (ONE, ONE)


# --- when it was filed -------------------------------------------------------------------------

def test_the_first_freeze_is_the_one_recorded(live):  # noqa: F811
    o = year_of(live)
    before = datetime.now(timezone.utc)
    assert filed_at(o) == {o.p: None}
    said = o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    at = filed_at(o)[o.p]
    assert said == {"id": o.p, "frozen": True, "frozen_at": at}
    assert before <= datetime.fromisoformat(at) <= datetime.now(timezone.utc)
    assert o.ok(o.post(f"/reporting_periods/{o.p}/freeze")) == said
    assert filed_at(o) == {o.p: at}
    # One frozen before the time was recorded is not given the time of a later request.
    forget(live, o.p)
    assert o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))["frozen_at"] is None
    assert filed_at(o) == {o.p: None}


def test_of_two_freezes_at_once_the_first_is_the_one_recorded(live):  # noqa: F811
    """The second is answered while the first waits for the organisation, period in hand."""
    o = year_of(live)
    with before_first(live.engine, "UPDATE ORGANISATIONS SET NAME", lambda: _client().post(
            f"/reporting_periods/{o.p}/freeze", headers=o.h)) as fired:
        said = o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    assert fired[0].status_code == 200
    assert said == fired[0].json() and filed_at(o)[o.p] == said["frozen_at"] is not None


def test_a_clock_set_back_does_not_put_a_later_freeze_first(live, monkeypatch):  # noqa: F811
    o = year_of(live)
    second = o.period("FY25 restated")
    filed = o.run(o.p)
    retired(o, filed, 10, "PURO-1")
    retired(o, o.run(second), 3, "PURO-2")
    freeze(o, o.p)
    monkeypatch.setattr(calc, "utcnow", lambda: datetime.now(timezone.utc) - timedelta(days=1))
    freeze(o, second)
    at = filed_at(o)
    assert at[second] > at[o.p]
    assert claim(o, filed)[1] == 10.0


def test_filed_at_one_moment_the_lower_id_is_the_first(live):  # noqa: F811
    o = year_of(live)
    second = o.period("FY25 restated")
    later = o.run(second)                       # computed first, so not told by the runs
    filed = o.run(o.p)
    retired(o, filed, 10, "PURO-1")
    retired(o, later, 3, "PURO-2")
    for p in (second, o.p):
        freeze(o, p)
    edit(live, lambda db: db.query(ReportingPeriod).update({"frozen_at": "2026-12-29T10:00:00"}))
    assert (claim(o, filed)[1], claim(o, later)[1]) == (10.0, 13.0)


def test_periods_filed_before_the_time_was_recorded_go_by_their_runs(live):  # noqa: F811
    """As they did: the one computed last restates the other, whichever was frozen first. Both
    come before any whose time is known, and one of them with no run is restated by those
    alone."""
    o = year_of(live)
    second, third, never_run = (o.period(name) for name in ("Second", "Third", "Never run"))
    later, filed, last = o.run(second), o.run(o.p), o.run(third)
    for run, tonnes in ((later, 1), (filed, 2), (last, 4)):
        retired(o, run, tonnes, f"PURO-{tonnes}")
    for p in (third, never_run, o.p, second):
        freeze(o, p)
    forget(live, o.p, second, never_run)
    assert [claim(o, r)[1] for r in (later, filed, last)] == [1.0, 3.0, 7.0]
    with live.Session() as db:
        from app.services.restatement import restated_periods
        assert restated_periods(db, third) == [o.p, second, never_run]
        assert restated_periods(db, o.p) == [second]
        assert restated_periods(db, never_run) == []

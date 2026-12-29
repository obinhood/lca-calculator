"""The certificates retired for a filed period count in the hourly report of its restatement.

A certificate is retired against one reporting period, and a filed period is restated in
another over the same dates. Measured on 25e04c75: a day of 2,600 kWh with one certificate of
100 kWh retired for it is 3.8462% matched and 750.0 kg as filed; restated it was 0% and
780.0 kg, its coverage as complete, and no call changed that: retiring the certificate again,
withdrawing it and registering it again were each 409.

The day's load is 300 kWh in hour 00 and 100 kWh in each of the other 23, 2,600 kWh, and what
no certificate matches is 0.3 kg/kWh. By certificates of 100 kWh, each in an hour of its own:
  none  0 / 2,600 = 0%           2,600 x 0.3 = 780.0 kg
  one   100 / 2,600 = 3.8462%    2,500 x 0.3 = 750.0 kg
  two   200 / 2,600 = 7.6923%    2,400 x 0.3 = 720.0 kg
Both databases.
"""
from types import SimpleNamespace

import pytest

from app.models import GranularCertificate, ReportingPeriod
from tests.refusal_cases_util import edit, pack
from tests.report_gates_util import ADMIN, seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import freeze
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_hourly_certificates_counted_once import H, cert, figures, period, report, the_day

NONE, ONE, TWO = (0.0, 0.0, 780.0), (100.0, 3.8462, 750.0), (200.0, 7.6923, 720.0)
DAY = ("2027-01-01", "2027-01-01")


def day_of(live, name="Restated"):  # noqa: F811
    """An organisation with the day's load, its rates, and period `o.p` over it."""
    o = live.org(name)
    o.consolidate()
    o.env = SimpleNamespace(client=o.c, admin={"X-Admin-Key": ADMIN})
    o.p = the_day(o.env, o.h)
    o.upload([(DAY[0], "gas", "", "Boiler", 1000, "kWh", "GB")])
    return o


def another(o, label="D1 restated", days=DAY):
    return period(o.env, o.h, label, *days)


def retired(o, to, ref="GC-0001", hour=0, **kw):
    """A certificate of 100 kWh produced in `hour`, retired against period `to`."""
    c = o.ok(cert(o.env, o.h, ref=ref, **{"start": H[hour], "end": H[hour + 1], **kw}))["id"]
    o.ok(o.post(f"/hourly/certificates/{c}/retire", reporting_period_id=to))
    return c


def hourly(o, p):
    """The period's report, whose account of the certificates held must add up."""
    r = report(o.env, o.h, p)
    assert r["certificates"]["reconciliation"]["reconciles"] is True
    return r


def of_filed(r):
    """What the report says came from the periods it restates: {period: (kWh, ids)}."""
    b = r["certificates"]["retired_for_restated_periods"]
    by = {x["reporting_period_id"]: (x["kwh_in_period"], x["certificate_ids"])
          for x in b["by_period"]}
    assert (b["certificates"], b["kwh_in_period"]) == (
        sum(len(ids) for _, ids in by.values()), sum(kwh for kwh, _ in by.values()))
    return by


def test_a_restated_day_counts_what_was_retired_for_the_filed_one(live):  # noqa: F811
    o = day_of(live)
    first = retired(o, o.p)
    filed = o.run(o.p)
    freeze(o, o.p)
    was = hourly(o, o.p), pack(o, filed)["pack"]["content_hash"]
    assert figures(was[0]) == ONE

    # At once, and once it is computed.
    second = another(o)
    for _ in range(2):
        r = hourly(o, second)
        assert figures(r) == ONE and r["hour_coverage"]["complete"] is True
        assert of_filed(r) == {o.p: (100.0, [first])}
        assert r["certificates"]["excluded"]["retired_for_another_period"] == 0
        o.run(second)
    assert of_filed(was[0]) == {}

    # What is retired for the restatement is not the filed day's, open or frozen in turn.
    retired(o, second, "GC-0002", hour=1)
    for _ in range(2):
        r = hourly(o, second)
        assert (figures(r), of_filed(r)) == (TWO, {o.p: (100.0, [first])})
        now = hourly(o, o.p)
        assert (figures(now), of_filed(now)) == (ONE, {})
        assert now["certificates"]["excluded"]["retired_for_another_period"] == 1
        freeze(o, second)
    # The filed day is as it was filed, but for the certificate held since.
    assert (now["cfe"], now["emissions"], now["hour_coverage"]) == tuple(
        was[0][k] for k in ("cfe", "emissions", "hour_coverage"))
    assert pack(o, filed)["pack"]["content_hash"] == was[1]

    # A third restates both, and counts each once.
    third = another(o, "D1 restated again")
    r = hourly(o, third)
    assert (figures(r), len(of_filed(r))) == (TWO, 2)


def test_retiring_it_again_says_it_counts_in_the_restated_day_already(live):  # noqa: F811
    """Refused, as it must be, and there is nothing left to do: said only where it is so. While
    the first day is open neither restates the other, and the filed one never counts what is
    retired for its restatement."""
    o = day_of(live)
    first = retired(o, o.p)
    o.run(o.p)
    second = another(o)

    def again(c, p):
        r = o.post(f"/hourly/certificates/{c}/retire", reporting_period_id=p)
        assert r.status_code == 409, r.text
        return r.json()["detail"]
    held = (f"certificate already retired against period {o.p}; retiring it again would be the "
            f"double count this guard prevents")
    assert (again(first, second), figures(hourly(o, second))) == (held, NONE)
    freeze(o, o.p)
    for then in (o.run, lambda p: freeze(o, p)):        # not computed yet, and computed
        assert again(first, second) == (
            f"{held}. Reporting period {second} restates period {o.p}, which is frozen, so the "
            f"certificate counts in the hourly report of period {second} as it does in that of "
            f"period {o.p}: there is nothing to do")
        assert figures(hourly(o, second)) == figures(hourly(o, o.p)) == ONE
        then(second)
    third = another(o, "D1 restated again")
    later = retired(o, third, "GC-0002", hour=1)
    assert "nothing to do" not in again(later, second)
    assert figures(hourly(o, second)) == ONE


@pytest.mark.parametrize("why", ["open", "a day more", "next day", "undated"])
def test_another_period_gives_the_restated_one_nothing(live, why):  # noqa: F811
    """One still open, and frozen ones over other dates: its own certificate is not theirs."""
    o = day_of(live)
    days = {"open": DAY, "a day more": ("2027-01-01", "2027-01-02"),
            "next day": ("2027-01-02", "2027-01-02"), "undated": DAY}[why]
    # Produced from 23:00 to 01:00, so both days hold an hour of it.
    other = another(o, "Other", days)
    retired(o, other, start=H[23], end="2027-01-02T01:00:00")
    o.run(other)
    if why != "open":
        freeze(o, other)
    if why == "undated":
        edit(live, lambda db: db.query(ReportingPeriod).filter_by(id=other).update(
            {"start_date": None}))
    o.run(o.p)
    r = hourly(o, o.p)
    assert (figures(r), of_filed(r)) == (NONE, {})
    assert r["certificates"]["excluded"]["retired_for_another_period"] == 1


def test_a_certificate_across_midnight_is_claimed_in_one_of_the_two_days(live):  # noqa: F811
    """100 kWh from 23:00 to 01:00, retired for the first day: 50 kWh in its hour 23, there
    and in its restatement (2,550 x 0.3 = 765.0 kg), and none in the next day's restatement."""
    o = day_of(live)
    c = retired(o, o.p, start=H[23], end="2027-01-02T01:00:00")
    next_day = another(o, "D2", ("2027-01-02", "2027-01-02"))
    for p in (o.p, next_day):
        o.run(p)
        freeze(o, p)
    r = hourly(o, another(o))
    assert (figures(r), of_filed(r)) == ((50.0, 1.9231, 765.0), {o.p: (50.0, [c])})
    r = hourly(o, another(o, "D2 restated", ("2027-01-02", "2027-01-02")))
    assert (of_filed(r), r["certificates"]["excluded"]["retired_for_another_period"]) == ({}, 1)


def test_the_later_run_restates_whichever_was_opened_first(live):  # noqa: F811
    o = day_of(live)
    second = another(o)
    c = retired(o, second)
    o.run(second)
    freeze(o, second)
    o.run(o.p)
    assert of_filed(hourly(o, o.p)) == {second: (100.0, [c])}
    freeze(o, o.p)
    assert (figures(hourly(o, o.p)), of_filed(hourly(o, second))) == (ONE, {})


def test_a_period_frozen_with_no_run_is_restated_by_none(live):  # noqa: F811
    """A certificate is retired against a period and not a run of it, so one never computed
    may hold some. It says of no other that it came first: counting them would move the filed
    day's report when it was frozen. It still counts the filed day's, open or frozen."""
    o = day_of(live)
    first = retired(o, o.p)
    o.run(o.p)
    freeze(o, o.p)
    never_run = another(o)
    retired(o, never_run, "GC-0002", hour=1)
    for _ in range(2):
        assert (figures(hourly(o, o.p)), of_filed(hourly(o, o.p))) == (ONE, {})
        r = hourly(o, never_run)
        assert (figures(r), of_filed(r)) == (TWO, {o.p: (100.0, [first])})
        freeze(o, never_run)


def test_a_report_with_no_load_names_them_too(live):  # noqa: F811
    o = day_of(live)
    c = retired(o, o.p)
    o.run(o.p)
    freeze(o, o.p)
    o.ok(o.c.delete("/hourly/loads", headers=o.h, params={
        "metering_point": "default", "reason": "correction"}))
    r = hourly(o, another(o))
    assert (r["available"], of_filed(r)) == (False, {o.p: (100.0, [c])})
    assert r["certificates"]["in_hours_with_no_scored_load"]["kwh"] == 100.0


def test_one_retired_for_nothing_still_counts_nowhere(live):  # noqa: F811
    """Produced the day after the period it is retired against, as rows stored before that
    was refused may be: out of the restated day as it is out of the filed one, and named."""
    o = day_of(live)
    c = retired(o, o.p)
    edit(live, lambda db: db.query(GranularCertificate).filter_by(id=c).update(
        {"production_start": "2027-01-02T00:00:00", "production_end": "2027-01-02T01:00:00"}))
    o.run(o.p)
    freeze(o, o.p)
    r = hourly(o, another(o))
    assert (figures(r), of_filed(r)) == (NONE, {})
    assert r["certificates"]["excluded"]["outside_period"] == 1
    assert [x["certificate_id"] for x in
            r["certificates"]["retired_for_no_period"]["listed"]] == [c]

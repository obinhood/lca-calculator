"""A reporting period whose dates a filed run keeps in their legacy text is reported by the
hour, and has certificates retired against it, like the same period written YYYY-MM-DD.

POST /reporting_periods used to store whatever date.fromisoformat reads: '20270101', the
week date '2026-W53-5'. Migration 91a6b71f09e4 rewrote those as the day they name, except
on a period a run is scoped to or that is frozen: the run's evidence-pack hash covers the
text. The run and the removals gate read such text through services.dates.stored_day; the
hourly report and the certificate register parsed it with the hour parser, which knows only
YYYY-MM-DD.

Reproduced on main (4588278c) through the API, on the day of
test_hourly_certificates_counted_once.py (2,600 kWh of load, one 100 kWh certificate):
  * 2027-01-01 stored as '20270101' or '2026-W53-5' answered available: false, "the
    reporting period has no usable start/end date";
  * retiring the certificate against it was a 409, "has no usable start_date and end_date";
  * a retirement stored against it read as one that counts in no period's report, so the
    certificate was withdrawn (200) though its claim was real.

1 January 2027 is a Friday, and 2026 began on a Thursday, so it has an ISO week 53, whose
Friday it is: 2026-W53-5.
"""
import pytest
from sqlalchemy import text

from app.models import ReportingPeriod
from tests.test_hourly_certificates_counted_once import (  # noqa: F401 (env, a fixture)
    ONE_CERTIFICATE, cert, env, figures, period, report, the_day)
from tests.test_hourly_certificate_void_retirement import retire, stored, withdraw

LEGACY = [("20270101", "20270101"), ("2026-W53-5", "2026-W53-5"),
          (" 2027-01-01", "20270101")]
# None of these names a day: 2027 has no ISO week 53, and February no 30th.
NO_DAY = ["2027-W53-5", "2027-02-30", "31/12/2027", "soon", "", None]


def plant(env, pid, start, end):
    """The period's dates as the writer before 91a6b71f09e4 stored them."""
    with env.engine.begin() as c:
        c.execute(text("UPDATE reporting_periods SET start_date = :s, end_date = :e "
                       "WHERE id = :i"), {"s": start, "e": end, "i": pid})


def filed(env, pid):
    """A run scoped to the period: why its text was kept."""
    r = env.client.post("/calculate/run", headers=env.a,
                        params={"reporting_period_id": pid})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("start,end", LEGACY)
def test_the_report_of_a_legacy_dated_period_is_the_canonical_ones(env, start, end):
    """Every figure, count and sentence, `period` included: the spelling changes nothing."""
    d1 = the_day(env, env.a)
    filed(env, d1)
    assert cert(env, env.a).status_code == 200
    canonical = report(env, env.a, d1)
    assert canonical["available"] is True and figures(canonical) == ONE_CERTIFICATE
    plant(env, d1, start, end)
    legacy = report(env, env.a, d1)
    assert legacy.get("available") is True, legacy.get("reason")
    assert legacy == canonical
    assert (legacy["period"]["start_date"], legacy["period"]["end_date"]) == (
        "2027-01-01", "2027-01-01")
    # The text itself is not rewritten: the filed run's hash covers it.
    with env.engine.connect() as c:
        assert tuple(c.execute(text("SELECT start_date, end_date FROM reporting_periods "
                                    "WHERE id = :i"), {"i": d1}).one()) == (start, end)


def test_an_unavailable_report_of_a_legacy_dated_period_places_its_certificates(env):
    """No load: the certificate is in an hour of the period with no load scored, not one
    whose period 'cannot be scoped'."""
    d1 = period(env, env.a, "D1", "2027-01-01", "2027-01-01")
    assert cert(env, env.a).status_code == 200
    canonical = report(env, env.a, d1)
    plant(env, d1, *LEGACY[0])
    legacy = report(env, env.a, d1)
    assert legacy == canonical
    c = legacy["certificates"]
    assert (legacy["available"], c["in_hours_with_no_scored_load"]["kwh"]) == (False, 100.0)
    assert "no hourly load data for this period" in legacy["reason"]


@pytest.mark.parametrize("start,end", LEGACY)
def test_a_certificate_is_retired_against_a_legacy_dated_period(env, start, end):
    d1 = the_day(env, env.a)
    plant(env, d1, start, end)
    inside = cert(env, env.a).json()["id"]
    r = retire(env, inside, d1)
    assert r.status_code == 200, r.text
    assert r.json()["retired_for_period_id"] == d1
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE
    # One made the day after is outside it, and the refusal gives the days it read.
    after = cert(env, env.a, ref="GC-0002", start="2027-01-02T00:00:00",
                 end="2027-01-02T01:00:00").json()["id"]
    r = retire(env, after, d1)
    assert r.status_code == 409, r.text
    assert (f"outside reporting period {d1} (2027-01-01 to 2027-01-01)"
            in r.json()["detail"]), r.text


@pytest.mark.parametrize("start,end", LEGACY)
def test_a_retirement_stored_against_a_legacy_dated_period_is_a_claim(env, start, end):
    """It read as counting nowhere, and the certificate could be withdrawn. It counts in
    that period's report, so the withdrawal is refused and a duplicate's 409 no longer
    sends the caller to withdraw it."""
    d1 = the_day(env, env.a)
    cid = cert(env, env.a).json()["id"]
    stored(env, cid, d1)
    plant(env, d1, start, end)
    body = report(env, env.a, d1)
    assert body["available"] is True, body["reason"]
    assert figures(body) == ONE_CERTIFICATE
    r = withdraw(env, cid, "Entered by mistake.")
    assert r.status_code == 409, r.text
    assert (f"certificate is retired against period {d1}: a retired certificate is a claim "
            f"already made") in r.json()["detail"], r.text
    r = cert(env, env.a, "energytagco")
    assert r.status_code == 409, r.text
    assert "a claim made" in r.json()["detail"] and "/withdraw" not in r.json()["detail"]
    assert retire(env, cid, d1).status_code == 200          # the same claim, once
    assert figures(report(env, env.a, d1)) == ONE_CERTIFICATE


@pytest.mark.parametrize("bad", NO_DAY)
@pytest.mark.parametrize("which", ["start", "end"])
def test_a_date_that_names_no_day_is_still_refused(env, bad, which):
    d1 = the_day(env, env.a)
    cid = cert(env, env.a).json()["id"]
    plant(env, d1, *((bad, "20270101") if which == "start" else ("20270101", bad)))
    body = report(env, env.a, d1)
    assert body["available"] is False
    assert body["reason"].startswith("the reporting period has no usable start/end date")
    assert body["certificates"]["excluded"]["period_cannot_be_scoped"] == 1
    r = retire(env, cid, d1)
    assert r.status_code == 409, r.text
    assert "has no usable start_date and end_date" in r.json()["detail"], r.text
    assert repr(bad) in r.json()["detail"], r.text      # the text as it is stored


def test_one_definition_of_a_periods_hours():
    """31 days of January, whatever the spelling: [1 January 00:00, 1 February 00:00), 744
    hours. 2027-W04-7 is the Sunday of ISO week 4 of 2027, whose Monday is 25 January."""
    from app.services import hourly_certificate_register, hourly_scope2, hourly_time
    assert (hourly_scope2.period_hours is hourly_time.period_hours
            is hourly_certificate_register.period_hours)
    for start, end in (("2027-01-01", "2027-01-31"), ("20270101", "2027-W04-7"),
                       (" 2026-W53-5 ", "20270131")):
        a, b = hourly_time.period_hours(ReportingPeriod(start_date=start, end_date=end))
        assert (a.isoformat(), b.isoformat()) == ("2027-01-01T00:00:00",
                                                  "2027-02-01T00:00:00"), (start, end)
        assert (b - a).total_seconds() / 3600 == 744

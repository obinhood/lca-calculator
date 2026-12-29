"""The base of a change is a run of earlier days, in GRI 305-5 and EcoVadis as in SECR and E1.

Measured on cf089f40, each ready: another run of the reporting period as the base, or one of
another period over its dates, gave a change of 0.0; the year after as the base of the year
before gave a rise as a reduction. SECR and ESRS E1 refuse those pairs, and theirs is the
question asked here (`prior_period.not_earlier`).

A base year is any that begins and ends earlier. A comparative is the year before: it shares no
day with the reporting year, and lies next to it. Asked of a base year too, that refused every
filer whose year runs from 31 March to 31 March, for "a rise as a fall" where the rise was
stated as a rise.

By hand, gas at 0.18316 kg/kWh: 15,000 kWh in 2024 = 2.7474 t, 10,000 kWh in 2025 and in 2026
= 1.8316 t each, a fall of 0.9158 t.
"""
import csv
import io
import re
from datetime import date

import pytest

from app.models import ReportingPeriod
from app.services.prior_period import the_period_before
from tests.refusal_cases_util import compute, edit, names_only_routes
from tests.report_gates_util import EQUITY, seeded  # noqa: F401  (fixture)
from tests.test_a_sale_is_not_a_cut import (
    BIG, FALL, PCT, SMALL, STALE, YEAR, _export, comparative, ecovadis, gri, iso, no_evidence,
    withheld)
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import Years, found
from tests.test_exports_agree_with_reports import _pdf_text

ONE_PERIOD, ONE_WINDOW = "SAME reporting period", "covers the same days as"
PART, BACKWARDS = "a part of a time and the whole of it", "its sign would be backwards"
REMEDY = "Pass the run of an earlier period as {}, or leave it out."
BOTH = "counted in both totals"
WHOLE = 1.849916


def over(y, start, end, spelt=None):
    """A run of a new period over those days, `spelt` as a period kept from before."""
    p = y.o.period(f"{start}..{end}", start, end)
    y.o.screen(p)
    run = y.o.run(p)
    if spelt:
        edit(y.api, lambda db: db.query(ReportingPeriod).filter_by(id=p).update(
            dict(zip(("start_date", "end_date"), spelt))))
    return run


def refused_beside(o, base, run, report):
    """The comparative of SECR or ESRS E1 that `base` is refused as."""
    r = o.report(report, run_id=run, comparative_run_id=base, **(YEAR if report == "secr" else {}))
    c = found(r, "comparative_run")
    assert (c["reason_code"], c["figures"]) == ("not_a_prior_period", None), c
    assert [b for b in r["blockers"] if c["reason"] in b] == c["blockers"]
    return c


# --- a base that is not earlier -------------------------------------------------------------

@pytest.mark.parametrize("base_is, words, total", [
    ("another run of the period", ONE_PERIOD, WHOLE),
    ("another period over its dates", ONE_WINDOW, WHOLE),
    ("its dates in the older spelling", ONE_WINDOW, WHOLE),
    ("a quarter of it", PART, SMALL), ("its last months", PART, WHOLE),
    ("two years that end with it", PART, 4.597316),
    ("two years that begin with it", PART, 3.681516),
    ("a year that begins in it", BACKWARDS, WHOLE),
    ("a year that begins on its last day", BACKWARDS, SMALL), ("the year after", BACKWARDS, SMALL)])
def test_a_base_that_is_not_earlier_is_refused_for_what_is_wrong_with_it(
        live, base_is, words, total):  # noqa: F811
    """In four reports, each for the one reason that is true of the pair. With the 100 kWh of
    November, 2025 is 10,100 kWh = 1.849916 t; with 2024 it is 25,100 = 4.597316 t, and with
    2026 it is 20,100 = 3.681516 t."""
    y = Years(live, plant_in=(2024,))
    y.o.upload([("2025-11-15", "gas", "", "own", 100, "kWh", "GB")], "autumn.csv")
    run = y.run(2025)
    base = {
        "another run of the period": lambda: y.run(2025),
        "another period over its dates": lambda: over(y, "2025-01-01", "2025-12-31"),
        "its dates in the older spelling": lambda: over(
            y, "2025-01-01", "2025-12-31", ("20250101", "20251231")),
        "a quarter of it": lambda: over(y, "2025-01-01", "2025-03-31"),
        "its last months": lambda: over(y, "2025-02-01", "2025-12-31"),
        "two years that end with it": lambda: over(y, "2024-01-01", "2025-12-31"),
        "two years that begin with it": lambda: over(y, "2025-01-01", "2026-12-31"),
        "a year that begins in it": lambda: over(y, "2025-10-01", "2026-09-30"),
        "a year that begins on its last day": lambda: over(y, "2025-12-31", "2026-12-30"),
        "the year after": lambda: y.run(2026)}[base_is]()
    reasons = {ONE_PERIOD, ONE_WINDOW, PART, BACKWARDS}
    for ask, name, ready in ((gri, "base_run_id", "disclosure_ready"),
                             (ecovadis, "baseline_run_id", "assessment_ready")):
        body, block, _ = asked = ask(y.o, base, run)
        withheld(asked, "not_a_prior_period", words)
        [said] = body["blockers"]
        assert {r for r in reasons if r in said} == {words} and BOTH not in said
        assert said.endswith(REMEDY.format(name)) and "every comparability gate" not in said
        assert body[ready] is False and "elapsed time" not in block["reason"]
        assert body.get("warnings") == []                       # the refusal says it all
        assert block.get("market_based_reason", block["reason"]) == block["reason"]
        assert total == block.get("base_total_location_based_tco2e",
                                  block.get("baseline_tco2e"))
    no_evidence(body)
    for report in ("secr", "esrs_e1"):
        c = refused_beside(y.o, base, run, report)
        assert {r for r in reasons if r in c["reason"]} == {words}
        assert "every comparability gate" not in c["reason"] and "POST" not in c["reason"]




# --- a base that is earlier, and shares days ------------------------------------------------

def fiscal(live):  # noqa: F811
    """A filer of 31 March to 31 March, and the runs of two years, both filed."""
    o = live.org("Fiscal")
    o.consolidate("operational_control", EQUITY)
    o.upload([("2023-06-15", "gas", "", "a", 12000, "kWh", "GB"),
              ("2024-03-31", "gas", "", "b", 100, "kWh", "GB"),
              ("2024-06-15", "gas", "", "c", 14000, "kWh", "GB")])
    runs = []
    for y in (2023, 2024):
        p = o.period(f"FY{y}", f"{y}-03-31", f"{y + 1}-03-31")
        o.screen(p)
        runs.append(o.run(p))
        o.ok(o.post(f"/reporting_periods/{p}/freeze"))
    return o, runs


def test_a_year_that_begins_on_the_day_the_last_one_ended_states_its_change(live):  # noqa: F811
    """31 March to 31 March, both filed. 12,000 kWh, 14,000 kWh, and 100 kWh burnt on the 31
    March that is in both: 12,100 = 2.216236 t and 14,100 = 2.582556 t, a rise of 0.36632 t, of
    2,000 / 12,100 = 16.53%. In the year before without that day are 12,000 kWh = 2.19792 t,
    and the change to it is 0.384636 t."""
    o, (base, run) = fiscal(live)
    for ask, change, ready in ((gri, (-0.36632, -0.36632), "disclosure_ready"),
                               (ecovadis, (0.36632, 16.53, "increase"), "assessment_ready")):
        body, block, stated = ask(o, base, run)
        assert stated == change, block["reason"]
        assert (block["reason_code"], body["blockers"], body[ready]) == (None, [], True)
        [remark] = body["warnings"]
        assert "'FY2023' (2023-03-31..2024-03-31)" in remark
        assert "both hold 2024-03-31" in remark and BOTH in remark
    pdf = _pdf_text(_export(o, "gri", "pdf", run_id=run, base_run_id=base, **YEAR))
    assert "bothhold2024-03-31" in pdf

    before = None
    for report in ("secr", "esrs_e1"):
        c = refused_beside(o, base, run, report)
        assert "both hold 2024-03-31" in c["reason"] and BACKWARDS not in c["reason"]
        if report == "esrs_e1":                                 # done already, and not asked for
            assert c["reason"].endswith(f"Run #{before} is of one that does: supply it as "
                                        f"comparative_run_id")
        before = follow(o, c["reason"]) if report == "secr" else before
        r, c, _ = comparative(o, before, run, report)
        assert c["reason_code"] is None, c["reason"]
        total = c["figures"]["total_location_based_tco2e"]
        assert (total["prior"], total["change"]) == (
            pytest.approx(2.19792), pytest.approx(0.384636))
    body, _, stated = gri(o, before, run)
    assert stated == (-0.384636, -0.384636) and body["warnings"] == []


def follow(o, text):
    """The run of the period the text says to open, by the parameters it gives."""
    names_only_routes(text)
    days = dict(re.findall(r"(start_date|end_date)=([\d-]+)", text))
    p = o.ok(o.post("/reporting_periods", label="The year before", **days))["id"]
    return compute(o, text, reporting_period_id=p)


@pytest.mark.parametrize("days, shared, opened", [
    (("2024-02-01", "2025-01-31"), "the 31 days 2025-01-01..2025-01-31",
     ("2024-01-01", "2024-12-31")),
    (("2024-01-02", "2025-01-01"), "2025-01-01", ("2024-01-01", "2024-12-31")),
    (("2024-01-20", "2025-01-19"), "the 19 days 2025-01-01..2025-01-19",
     ("2024-01-01", "2024-12-31"))])
def test_the_days_in_both_years_are_named(live, days, shared, opened):  # noqa: F811
    """300 kWh on 10 January 2025: in the base year too where it runs on past that day. The
    fall is 5,000 kWh = 0.9158 t where it does, and 4,700 = 0.860852 t where it does not, as
    against the year before that ends on 31 December."""
    y = Years(live, plant_in=(2024,))
    y.o.upload([("2025-01-10", "gas", "", "own", 300, "kWh", "GB")], "january.csv")
    base, run = over(y, *days), y.run(2025)
    fall = FALL if days[1] > "2025-01-10" else 0.860852
    for ask, change in ((gri, (fall, fall)), (ecovadis, (-fall,))):
        body, block, stated = ask(y.o, base, run)
        assert stated[:len(change)] == change, block["reason"]
        assert body["blockers"] == []
        [remark] = body["warnings"]
        assert f"both hold {shared}:" in remark and BOTH in remark
    assert "Measured reduction of" in str(body["pillars"]["actions"]["evidence"])
    c = refused_beside(y.o, base, run, "secr")
    assert f"both hold {shared}:" in c["reason"]
    assert f"start_date={opened[0]} and end_date={opened[1]}" in c["reason"]
    before = follow(y.o, c["reason"])
    for report in ("secr", "esrs_e1"):
        _, c, _ = comparative(y.o, before, run, report)
        assert c["figures"]["total_location_based_tco2e"]["change"] == pytest.approx(-0.860852)


# --- and nobody names a comparative ---------------------------------------------------------

NONE_ON_FILE = ("no comparative_run_id was supplied and no inventory of the period immediately "
                "preceding this one is on file — there is no prior period to compare against. A "
                "first reporting period legitimately has no comparative; {} is satisfied by "
                "stating that, not by a zero.")


def unnamed(o, run, report):
    """What SECR or ESRS E1 says of the year before when none is named."""
    r = o.report(report, run_id=run, **ASK[report])
    c = found(r, "comparative_run")
    assert (c["status"], c["comparative_run"], c["figures"]) == ("cannot_determine", None, None)
    return r, c


ASK = {"secr": YEAR, "esrs_e1": dict(net_revenue_millions=1, revenue_period_days=365)}


@pytest.mark.parametrize("report", ["secr", "esrs_e1"])
def test_the_year_before_that_shares_a_day_is_not_said_to_be_missing(live, report):  # noqa: F811
    """The filer of 31 March to 31 March, in the second year. "No prior period on file", both
    reports said, "there is no prior period to compare against"; the first year was there. It is
    named, with the day, and the report is as ready as it was. The way out gives the change that
    the refusal of a named one does: 14,100 kWh against 12,000 is a rise of 0.384636 t."""
    o, (_, run) = fiscal(live)
    r, c = unnamed(o, run, report)
    assert c["reason_code"] == "prior_period_shares_days"
    assert (r["disclosure_ready"], r["blockers"], c["blockers"]) == (True, [], [])
    assert "the earlier period 'FY2023' (2023-03-31..2024-03-31) and the reporting period " \
           "'FY2024' (2024-03-31..2025-03-31) both hold 2024-03-31:" in c["reason"]
    assert BOTH in c["reason"] and "not taken" in c["reason"]
    assert "no prior period" not in c["reason"] and "first reporting period" not in c["reason"]
    assert r["warnings"] == [f"{c['clause']}: {c['reason']}"]

    asked = dict(run_id=run, **ASK[report])
    rows = list(csv.reader(io.StringIO(_export(o, report, "csv", **asked).text)))
    assert ["warnings[0]", "warnings[0]", r["warnings"][0]] in rows
    assert _pdf_text(_export(o, report, "pdf", **asked)).count(
        "".join(r["warnings"][0].lower().split())) == 1

    before = follow(o, c["reason"])
    r, c = unnamed(o, run, report)                      # there is one to name, and it is asked for
    assert (c["reason_code"], r["warnings"]) == ("no_prior_run_requested", [])
    assert f"(#{before})" in r["blockers"][0]
    r = o.report(report, comparative_run_id=before, **asked)
    c = found(r, "comparative_run")
    assert (r["blockers"], r["warnings"], c["reason_code"]) == ([], [], None)
    assert c["figures"]["total_location_based_tco2e"]["change"] == pytest.approx(0.384636)


@pytest.mark.parametrize("report", ["secr", "esrs_e1"])
@pytest.mark.parametrize("other", [
    None, ("2025-12-31", "2026-12-30"), ("2026-01-01", "2026-12-31"),   # nothing, or later
    ("2025-01-01", "2025-03-31"), ("2024-01-01", "2025-12-31"),         # a part, or the whole
    ("2025-01-01", "2025-12-31"), ("2024-12-31", "2025-12-30"),         # this year, or a day off
    ("2024-12-01", "2025-02-28"),                                       # more in it than before
    ("2024-01-01", "2025-01-01", "01/01/2024", "01/01/2025")])          # days that are not read
def test_a_filer_with_no_year_before_on_file_reads_as_before(live, report, other):  # noqa: F811
    y = Years(live, plant_in=(2024,))
    if other:
        over(y, *other[:2], other[2:] or None)
    r, c = unnamed(y.o, y.run(2025), report)
    assert (c["reason_code"], c["blockers"]) == ("no_prior_period_on_file", [])
    assert c["reason"] == NONE_ON_FILE.format(c["clause"])
    assert not r.get("warnings") and r["disclosure_ready"] is True


def test_a_year_before_that_holds_no_data_is_none_on_file(live):  # noqa: F811
    """As one that shares no day and was computed over nothing is not. With its data uploaded
    since, it is a year whose run is behind, and is said to be there."""
    o = live.org("Empty")
    o.consolidate("operational_control", EQUITY)
    p, q = o.period("FY2023", "2023-03-31", "2024-03-31"), o.period(
        "FY2024", "2024-03-31", "2025-03-31")
    o.run(p)
    o.upload([("2024-06-15", "gas", "", "c", 14000, "kWh", "GB")])
    o.screen(q)
    run = o.run(q)

    def codes():
        return {unnamed(o, run, report)[1]["reason_code"] for report in ("secr", "esrs_e1")}
    assert codes() == {"no_prior_period_on_file"}
    o.upload([("2023-06-15", "gas", "", "a", 12000, "kWh", "GB")], "late.csv")
    assert codes() == {"prior_period_shares_days"}


def test_the_one_nearest_to_the_year_before_is_named(live):  # noqa: F811
    """Three share days with 2025: a quarter, one day; a year, 31; a year, 90. A year is looked
    for, and the one of 31 days is nearest to it."""
    y = Years(live, plant_in=(2024,))
    y.o.upload([("2024-11-15", "gas", "", "own", 100, "kWh", "GB")], "autumn.csv")
    for days in (("2024-02-01", "2025-01-31"), ("2024-10-01", "2025-01-01"),
                 ("2024-04-01", "2025-03-31")):
        over(y, *days)
    for report in ("secr", "esrs_e1"):
        r, c = unnamed(y.o, y.run(2025), report)
        assert "both hold the 31 days 2025-01-01..2025-01-31:" in c["reason"], c["reason"]
        assert "start_date=2024-01-01 and end_date=2024-12-31" in c["reason"]
        assert len(r["warnings"]) == 1


@pytest.mark.parametrize("supplied, start, end, opened", [
    # Quarters. The one supplied runs a day over, or a month: 91 days for 92, and not 59 for 91.
    ("2024-12-30", "2025-03-31", "2025-06-30", ("2024-12-30", "2025-03-30")),
    ("2025-02-01", "2025-04-01", "2025-06-30", ("2024-12-31", "2025-03-31")),
    ("2023-03-01", "2024-02-29", "2025-02-27", ("2023-02-28", "2024-02-28"))])
def test_the_period_it_says_to_open_ends_the_day_before_and_is_as_long(
        supplied, start, end, opened):
    assert tuple(map(str, the_period_before(*map(date.fromisoformat, (
        supplied, start, end))))) == opened


def test_a_base_year_that_shares_no_day_has_nothing_to_warn_of(live):  # noqa: F811
    y = Years(live, plant_in=(2024,))
    base, run = y.run(2024), y.run(2025)
    for r in (gri(y.o, base, run)[0], ecovadis(y.o, base, run)[0],
              y.o.report("gri", run_id=run), y.o.report("ecovadis", run_id=run)):
        assert r.get("warnings") == []


# --- a baseline whose total is 0 ------------------------------------------------------------

NOTHING = "baseline run has no emissions to compare against"


@pytest.mark.parametrize("line, late, words", [
    (("mystery", 1000), None, "PARTIAL"), (None, None, "ZERO activities"),
    (("gas", 0), 5000, STALE), (("gas", 0), None, None)])
def test_a_baseline_of_no_emissions_is_asked_whether_it_is_sound(
        live, line, late, words):  # noqa: F811
    """Each was ready, with no more than a gap. 1,000 kWh in 2025 = 0.18316 t. The 5,000 kWh
    that came late for 2024 are 0.9158 t: a fall of 0.73264 t, of 80%."""
    o = live.org("Zero")
    o.consolidate("operational_control", EQUITY)
    o.upload([("2025-02-15", "gas", "", "own", 1000, "kWh", "GB")])
    if line:
        o.upload([("2024-02-15", line[0], "", "first", line[1], "kWh", "GB")], "first.csv")
    runs = []
    for y in (2024, 2025):
        p = o.period(f"FY{y}", f"{y}-01-01", f"{y}-12-31")
        o.screen(p)
        runs.append(o.run(p))
    base, run = runs
    if late:
        o.upload([("2024-03-15", "gas", "", "late", late, "kWh", "GB")], "late.csv")
    r = o.report("ecovadis", run_id=run, baseline_run_id=base)
    if words is None:
        assert (r["trend_vs_baseline"], r["blockers"]) == (None, [])
        assert r["assessment_ready"] and NOTHING in r["pillars"]["actions"]["gaps"]
        return
    assert r["trend_vs_baseline"] is not None and r["assessment_ready"] is False
    body, block, _ = asked = ecovadis(o, base, run)
    withheld(asked, "not_comparable", words)
    [said] = [b for b in body["blockers"] if words in b]
    assert (block["baseline_tco2e"], block["current_tco2e"]) == (0.0, 0.18316)
    no_evidence(body)
    assert NOTHING not in body["pillars"]["actions"]["gaps"]
    if late:
        body, _, change = ecovadis(o, compute(o, said), run)
        assert change == (-0.73264, -80.0, "reduction") and body["blockers"] == []


def test_a_baseline_of_no_emissions_is_refused_for_its_days_too(live):  # noqa: F811
    """0 kWh of gas in each April to June."""
    y = Years(live, plant_in=(2024,))
    y.o.upload([(f"{a}-05-15", "gas", "", "own", 0, "kWh", "GB") for a in (2024, 2025)], "0.csv")
    earlier, spring, again = (over(y, *days) for days in (
        ("2024-04-01", "2024-06-30"), ("2025-04-01", "2025-06-30"), ("2025-04-01", "2025-06-30")))
    r = y.o.report("ecovadis", run_id=spring, baseline_run_id=earlier)
    assert (r["trend_vs_baseline"], r["blockers"]) == (None, [])
    for base, words in ((again, ONE_WINDOW), (spring, "are the same run")):
        r = y.o.report("ecovadis", run_id=spring, baseline_run_id=base)
        [said] = r["blockers"]
        assert words in said and said.endswith(REMEDY.format("baseline_run_id"))
        assert r["trend_vs_baseline"]["change_tco2e"] is None


# --- which year it may be -------------------------------------------------------------------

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
    withheld(gri(y.o, filed, restated), "not_a_prior_period", ONE_WINDOW)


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


def test_a_year_left_open_at_its_end_has_no_later_year_before_it(live):  # noqa: F811
    """No end to 2025, so its length is not known, and a base is refused for that. 2026 does
    not end before 2025 begins all the same: it is no comparative, and is not offered as one."""
    y = Years(live, plant_in=(2024,))
    after = y.run(2026)
    p = y.o.ok(y.o.post("/reporting_periods", label="Open", start_date="2025-01-01"))["id"]
    y.o.screen(p)
    run = y.o.run(p)
    for ask in (gri, ecovadis):
        body, *_ = asked = ask(y.o, after, run)
        withheld(asked, "not_comparable", "period length cannot be determined")
        assert body["warnings"] == []
    for report in ("secr", "esrs_e1"):
        c = refused_beside(y.o, after, run, report)
        assert "does not end before the reporting period 'Open'" in c["reason"]
        assert c["prior_periods_on_file"] == [] and BACKWARDS not in c["reason"]


def test_two_scenarios_of_the_same_days_are_iso_14064_2s_normal_case(live):  # noqa: F811
    """The plant's gas voided between two runs of 2025: 15,000 kWh against 10,000."""
    y = Years(live, plant_in=(2025,))
    base = y.run(2025)
    y.o.ok(y.o.post(f"/activities/{y.rows[0]}/void", {"reason": "The boiler was replaced."}))
    r, block, change = iso(y.o, base, y.run(2025))
    assert change == (FALL,) * 4 + (True, True)
    assert block["reason_code"] is None and r["blockers"] == []

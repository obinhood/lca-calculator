"""A comparative is the year before the reporting year, also where the years share days.

Measured on 1301a317, for a filer of 31 March to 31 March with three years on file. FY2022 beside
FY2024 was computed, ready, as the year before: a fall of 0.18316 t over two years, where the
year before gives a rise of 0.36632 t. With none named, SECR and ESRS E1 asked for FY2022 as "the
period immediately preceding this one". FY2023 was on file. `prior_period.periods_between`
counted the periods that share no day with either year, and FY2023 shares one with both.

By hand, gas at 0.18316 kg/kWh on 15 June of each year: 16,000 kWh in 2021 = 2.93056 t, 15,000 in
2022 = 2.7474 t, 12,000 in 2023 = 2.19792 t, 14,000 in 2024 = 2.56424 t, and 50 on 8 January 2024
= 0.009158 t.
"""
import re
from types import SimpleNamespace

import pytest

import app.services.prior_period as prior_period
from tests.report_gates_util import EQUITY, seeded  # noqa: F401  (fixture)
from tests.test_a_base_lies_before_the_year import ASK, BOTH, follow, unnamed
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import found

KWH = {2021: 16000, 2022: 15000, 2023: 12000, 2024: 14000}
REPORTS = ("secr", "esrs_e1")
SHARES, ASKED = "prior_period_shares_days", "no_prior_run_requested"


def march(y):
    return f"FY{y}", f"{y}-03-31", f"{y + 1}-03-31"


def calendar(y):
    return f"CY{y}", f"{y}-01-01", f"{y}-12-31"


class Filer:
    """An organisation that burns `KWH`, and 50 kWh on 8 January 2024."""

    def __init__(self, api, *years, computed=None):
        self.o = o = api.org("Fiscal")
        o.consolidate("operational_control", EQUITY)
        o.upload([(f"{y}-06-15", "gas", "", f"y{y}", kwh, "kWh", "GB") for y, kwh in KWH.items()]
                 + [("2024-01-08", "gas", "", "january", 50, "kWh", "GB")])
        self.p, self.runs = {}, {}
        for year in years:
            self.open(*year)
            if computed is None or year[0] in computed:
                self.run(year[0])

    def open(self, label, start, end):
        self.p[label] = self.o.period(label, start, end)
        self.o.screen(self.p[label])

    def run(self, label):
        self.runs[label] = self.o.run(self.p[label])
        return self.runs[label]

    def named(self, base, run, report="secr"):
        """(report, comparative, (prior, change) or None) beside the run `base`."""
        r = self.o.report(report, run_id=run, comparative_run_id=base, **ASK[report])
        c = found(r, "comparative_run")
        total = (c["figures"] or {}).get("total_location_based_tco2e")
        return r, c, total and (round(total["prior"], 6), round(total["change"], 6))


@pytest.mark.parametrize("report", REPORTS)
def test_a_year_two_back_is_not_the_year_before(live, report):  # noqa: F811
    """The way out of the refusal gives the change of one year, and the refusal then names the
    run it opened: of two periods over the year before, one is two years from FY2022, not three."""
    f = Filer(live, march(2023), march(2024))
    run = f.runs["FY2024"]
    alone, said = unnamed(f.o, run, report)
    f.open(*march(2022))
    two_back = f.run("FY2022")

    r, c, figure = f.named(two_back, run, report)
    assert (figure, c["reason_code"]) == (None, "not_a_prior_period")
    assert r["disclosure_ready"] is False and r["blockers"] == c["blockers"] != []
    assert "'FY2022' (2022-03-31..2023-03-31) is not the period immediately" in c["reason"]
    assert "'FY2023' (2023-03-31..2024-03-31) lies between them" in c["reason"]
    assert "spans 2 periods" in c["reason"] and "both hold 2024-03-31:" in c["reason"]

    r, now = unnamed(f.o, run, report)
    assert (now["reason_code"], now["reason"]) == (SHARES, said["reason"])
    assert (r["disclosure_ready"], r["blockers"], r["warnings"]) == (True, [], alone["warnings"])
    assert now["prior_periods_on_file"] == [] and "FY2022" not in now["reason"]

    before = follow(f.o, c["reason"])
    r, c, figure = f.named(before, run, report)
    assert (figure, r["blockers"]) == ((2.207078, 0.357162), [])    # with January's 50 kWh
    _, c, _ = f.named(two_back, run, report)
    assert f"Supply a run of 'The year before' as comparative_run_id (its latest completed " \
           f"run is #{before})" in c["reason"]
    assert "spans 2 periods" in c["reason"] and BOTH not in c["reason"]


@pytest.mark.parametrize("years, older, spans", [
    # A chain in which every year ends on the day the next begins.
    ((march(2021), march(2022), march(2023), march(2024)), ("FY2021", "FY2022"), (3, 2)),
    # 52, 53 and 52 weeks from Saturday to Saturday.
    ((("W22", "2022-01-29", "2023-01-28"), ("W23", "2023-01-28", "2024-02-03"),
      ("W24", "2024-02-03", "2025-02-01")), ("W22",), (2,)),
    # 15 days between a year that ends in December and one that begins in January: two of them
    # shared, so it is not of comparable length to what is left of it.
    ((calendar(2023), ("Stub", "2023-12-31", "2024-01-14"), ("N24", "2024-01-14", "2025-01-13")),
     ("CY2023",), (2,)),
    # A year end moved from June to March: 91 days of the year before are in this one.
    ((("J22", "2022-07-01", "2023-06-30"), ("J23", "2023-07-01", "2024-06-30"),
      ("A24", "2024-04-01", "2025-03-31")), ("J22",), (2,))])
def test_no_older_period_is_asked_for_or_taken(live, years, older, spans):  # noqa: F811
    f = Filer(live, *years)
    run, nearest = f.runs[years[-1][0]], years[-2]
    for report in REPORTS:
        r, c = unnamed(f.o, run, report)
        assert (c["reason_code"], r["blockers"], len(r["warnings"])) == (SHARES, [], 1)
        assert f"the earlier period '{nearest[0]}' ({nearest[1]}..{nearest[2]})" in c["reason"]
        assert not [label for label in older if label in c["reason"]]
        for label, n in zip(older, spans):
            r, c, figure = f.named(f.runs[label], run, report)
            assert (figure, c["reason_code"]) == (None, "not_a_prior_period")
            assert f"spans {n} periods" in c["reason"] and BOTH in c["reason"]


@pytest.mark.parametrize("report", REPORTS)
def test_the_year_before_that_shares_a_day_with_the_older_year_alone_is_the_one_asked_for(
        live, report):  # noqa: F811
    f = Filer(live, calendar(2022), ("Y23", "2022-12-31", "2023-12-31"), calendar(2024))
    run, before = f.runs["CY2024"], f.runs["Y23"]
    r, c = unnamed(f.o, run, report)
    assert (c["reason_code"], [x["run_id"] for x in c["prior_periods_on_file"]]) == (
        ASKED, [before])
    _, c, figure = f.named(f.runs["CY2022"], run, report)
    assert figure is None and BOTH not in c["reason"]
    supplied = int(re.search(r"its latest completed run is #(\d+)", c["reason"])[1])
    r, c, figure = f.named(supplied, run, report)
    assert (supplied, figure, r["blockers"]) == (before, (2.19792, 0.375478), [])


def july(y):
    return f"J{y}", f"{y}-07-01", f"{y + 1}-06-30"


@pytest.mark.parametrize("report", REPORTS)
def test_the_year_that_ends_the_day_before_is_the_year_before(live, report):  # noqa: F811
    """A year end moved from December to June. 184 of the 365 days of the year from July 2022
    are in 2022 too, so it did not lie between by most of its days: 2022 was taken as the year
    before, ready, over a gap of 181 days, and offered beside it with none named. By hand: the
    15th of June 2023 falls in the year from July 2022 and that of 2024 in the next, with the
    50 kWh of January, so 2.19792 t and 2.573398 t."""
    f = Filer(live, calendar(2022), july(2022), july(2023))
    run, before = f.runs["J2023"], f.runs["J2022"]
    r, c, figure = f.named(f.runs["CY2022"], run, report)
    assert (figure, c["reason_code"], r["disclosure_ready"]) == (None, "not_a_prior_period", False)
    assert ("'J2022' (2022-07-01..2023-06-30) ends the day before it begins, with a completed run "
            "on file, so the change would be published as year on year and pass over the 181 days "
            "between the two") in c["reason"], c["reason"]
    supplied = int(re.search(r"its latest completed run is #(\d+)", c["reason"])[1])
    r, c, figure = f.named(supplied, run, report)
    assert (supplied, figure, r["blockers"]) == (before, (2.19792, 0.375478), [])
    _, c = unnamed(f.o, run, report)
    assert [x["run_id"] for x in c["prior_periods_on_file"]] == [before]


STUB = ("Nine months", "2023-04-01", "2023-12-31")


@pytest.mark.parametrize("report", REPORTS)
def test_a_part_of_the_year_before_is_not_the_run_to_supply(live, report):  # noqa: F811
    """Its 275 days end the day before too, and its run was named, to be refused for them. Of the
    year before, computed twice, the latest run is."""
    f = Filer(live, calendar(2022), calendar(2023), STUB, calendar(2024))
    run, again = f.runs["CY2024"], f.run("CY2023")
    _, c, _ = f.named(f.runs["CY2022"], run, report)
    assert "Supply a run of 'CY2023'" in c["reason"] and "spans 2 periods" in c["reason"]
    supplied = int(re.search(r"its latest completed run is #(\d+)", c["reason"])[1])
    r, c, figure = f.named(supplied, run, report)
    assert (supplied, figure, r["blockers"]) == (again, (2.19792, 0.375478), [])


@pytest.mark.parametrize("report", REPORTS)
def test_where_only_a_part_of_the_year_before_is_on_file_the_year_is_opened(
        live, report):  # noqa: F811
    f = Filer(live, calendar(2022), STUB, calendar(2024))
    run = f.runs["CY2024"]
    _, c, figure = f.named(f.runs["CY2022"], run, report)
    assert figure is None
    assert ("Nor is 'Nine months' taken: its 275 days are not of comparable length to the 366 of "
            "the reporting period. Open one that is (POST /reporting_periods") in c["reason"]
    r, c, figure = f.named(follow(f.o, c["reason"]), run, report)
    assert (figure, r["blockers"]) == ((2.19792, 0.375478), []), c.get("reason")


def test_a_year_entered_twice_is_one_year(live):  # noqa: F811
    """A filed FY2023 and the period opened over its days to restate it."""
    f = Filer(live, march(2022), march(2023), ("FY2023 restated", *march(2023)[1:]), march(2024))
    _, c, _ = f.named(f.runs["FY2022"], f.runs["FY2024"])
    assert "'FY2023' (" in c["reason"] and "'FY2023 restated' (" in c["reason"]
    assert "spans 2 periods" in c["reason"]
    # Equally near, the later one is the one spoken of, named or not.
    assert "Nor is 'FY2023 restated' taken" in c["reason"]
    _, c = unnamed(f.o, f.runs["FY2024"], "secr")
    assert "the earlier period 'FY2023 restated' (" in c["reason"], c["reason"]


@pytest.mark.parametrize("years, base, run, figure", [
    # FY2023 was opened and never computed. It is not on file, and nothing is known of it.
    ((march(2022), march(2023), march(2024)), "FY2022", "FY2024", (2.7474, -0.18316)),
    # Nothing lies between a year and the next, whatever runs across the two.
    ((calendar(2023), ("J23", "2023-07-01", "2024-06-30"), calendar(2024)),
     "CY2023", "CY2024", (2.19792, 0.375478)),
    # Of the year to May 2023, 151 days of 365 are after 2022.
    ((calendar(2022), ("J22", "2022-06-01", "2023-05-31"), calendar(2024)),
     "CY2022", "CY2024", (2.7474, -0.174002))])
def test_what_does_not_lie_between_refuses_nothing(
        live, years, base, run, figure):  # noqa: F811
    f = Filer(live, *years, computed={y[0] for y in years if y[0] != "FY2023"})
    for report in REPORTS:
        r, c, stated = f.named(f.runs[base], f.runs[run], report)
        assert (stated, r["blockers"]) == (figure, []), c.get("reason")
        r, c = unnamed(f.o, f.runs[run], report)
        assert c["reason_code"] == ASKED
        assert f.runs[base] in [x["run_id"] for x in c["prior_periods_on_file"]]


def test_the_refusal_of_years_that_share_no_day_reads_as_it_did(live):  # noqa: F811
    f = Filer(live, calendar(2022), calendar(2023), calendar(2024))
    _, c, _ = f.named(f.runs["CY2022"], f.runs["CY2024"])
    assert c["reason"] == (
        "the comparative period 'CY2022' (2022-01-01..2022-12-31) is not the period immediately "
        "preceding the reporting period 'CY2024': 'CY2023' (2023-01-01..2023-12-31) lies between "
        "them with a completed run on file, so the change would be published as year on year "
        "while it spans 2 periods. Supply a run of 'CY2023' as comparative_run_id (its latest "
        f"completed run is #{f.runs['CY2023']})")


@pytest.mark.parametrize("p, later, between", [
    (("2023-01-01", "2023-12-31"), ("2024-01-01", "2024-12-31"), True),
    (("2023-06-01", "2023-06-01"), ("2024-01-01", "2024-12-31"), True),
    # Two days, four days: half of them between, and one more than half.
    (("2023-12-31", "2024-01-01"), ("2024-01-01", "2024-12-31"), False),
    (("2023-12-30", "2024-01-01"), ("2024-01-01", "2024-12-31"), True),
    (("2022-12-31", "2023-01-01"), ("2024-01-01", "2024-12-31"), False),
    # 366 of its 731 days lie between, and it holds the whole of the reporting quarter.
    (("2024-01-01", "2025-12-31"), ("2025-01-01", "2025-03-31"), False),
    # The reporting period has no last day: only what ends before it is known to.
    (("2023-01-01", "2023-12-31"), ("2024-01-01", None), True),
    (("2023-01-01", "2024-01-01"), ("2024-01-01", None), False),
    ((None, "2023-12-31"), ("2024-01-01", "2024-12-31"), False),
    (("2023-01-01", "31/12/2023"), ("2024-01-01", "2024-12-31"), False)])
def test_a_period_lies_between_by_most_of_its_days(p, later, between):
    earlier, p, later = (SimpleNamespace(start_date=a, end_date=b) for a, b in (
        ("2022-01-01", "2022-12-31"), p, later))
    assert prior_period._lies_between(p, earlier, later) is between


@pytest.mark.parametrize("earlier, p, later, nearer", [
    (("2022-01-01", "2022-12-31"), ("2022-07-01", "2023-06-30"), ("2023-07-01", "2024-06-30"),
     True),
    # A day before the day before, and a part of a year.
    (("2022-01-01", "2022-12-31"), ("2022-06-30", "2023-06-29"), ("2023-07-01", "2024-06-30"),
     False),
    (("2022-01-01", "2023-05-31"), ("2023-01-01", "2023-06-30"), ("2023-07-01", "2024-06-30"),
     False),
    # The other ends that day too, or begins no earlier, or its last day is not known.
    (("2022-06-01", "2023-06-30"), ("2022-07-01", "2023-06-30"), ("2023-07-01", "2024-06-30"),
     False),
    (("2022-07-02", "2023-06-29"), ("2022-07-01", "2023-06-30"), ("2023-07-01", "2024-06-30"),
     False),
    (("2022-01-01", None), ("2022-07-01", "2023-06-30"), ("2023-07-01", "2024-06-30"), False),
    (("2022-01-01", None), ("2023-01-01", "2023-12-31"), ("2024-01-01", "2024-12-31"), False)])
def test_the_one_that_ends_the_day_before_is_nearer(earlier, p, later, nearer):
    earlier, p, later = (SimpleNamespace(start_date=a, end_date=b) for a, b in (
        earlier, p, later))
    assert prior_period._nearer(p, earlier, later) is nearer

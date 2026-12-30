"""A text that asks for the supplier's own rate says the days the rate is for.

Measured on 63d98ba8, over a year from April 2024 to March 2025 with 6,000 kWh in 2024 and
4,000 in 2025: the text for each year printed the same call, with no days in it. 0.40 stated
for 2024 as printed priced 2025 too, the rate then stated for 2025 was not used, and the run
gave 4,000 kg, where 6,000 x 0.40 + 4,000 x 0.25 is 3,400.
"""
import pytest

from tests.recompute_cases_util import GRID, figure, said
from tests.recompute_pairs_cases_util import LAST, THIS, esrs, two_years
from tests.recompute_scope2_cases_util import MARKET, mix, own_rates
from tests.refusal_cases_util import compute
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_recompute_pairs_names_its_calls import parts, text_of

G = GRID["AR6"]


def used(api, start, end, *kwh):
    """An organisation whose period is `start`..`end`, with (day, kWh) of GB electricity."""
    o = api.org("Rates")
    o.consolidate()
    o.p = o.period("The year", start, end)
    o.upload([(day, "electricity", "", f"Meter {i}", n, "kWh", "GB")
              for i, (day, n) in enumerate(kwh)])
    o.screen(o.p)
    return o


def asks(o, run, year):
    return said(o, run, "summary", f"(market GB / {year}): no residual mix")


def days_asked_for(text):
    """[(first, last day)] of the calls for a rate of the supplier's own."""
    return [(q.get("start_date"), q.get("end_date")) for q in own_rates(text)]


def state(o, text, *rates):
    """Each rate the text asks for, as printed, with `rates` in its blanks."""
    calls = own_rates(text)
    assert len(calls) == len(rates), text
    for call, rate in zip(calls, rates):
        assert [k for k, v in call.items() if not v] == ["kg_co2e_per_kwh"], text
        o.ok(o.post("/market_instruments", **{**call, "kg_co2e_per_kwh": rate}))


def test_a_rate_for_each_year_of_a_period_over_two(live):  # noqa: F811
    o = used(live, "2024-04-01", "2025-03-31", ("2024-08-15", 6000), ("2025-02-15", 4000))
    run = o.run(o.p)
    of_2024, of_2025 = asks(o, run, 2024), asks(o, run, 2025)
    assert days_asked_for(of_2024) == [("2024-04-01", "2024-12-31")]
    assert days_asked_for(of_2025) == [("2025-01-01", "2025-03-31")]

    state(o, of_2024, 0.40)
    # The other year's rate is still to be stated, and this one's is not asked for again.
    assert not days_asked_for(asks(o, run, 2024))
    assert asks(o, run, 2025) == of_2025
    again = compute(o, of_2024)
    assert asks(o, again, 2024) is None
    assert figure(o, again, MARKET) == pytest.approx(6000 * 0.40 + 4000 * G)

    state(o, of_2025, 0.25)
    again = compute(o, of_2025)
    assert asks(o, again, 2025) is None
    assert figure(o, again, MARKET) == pytest.approx(3400)


def test_a_rate_on_file_for_the_period_is_a_rate_for_each_of_its_years(live):  # noqa: F811
    """One rate for the twelve months the period has, no day of 2024 before April and none of
    2025 after March: 10,000 x 0.40."""
    o = used(live, "2024-04-01", "2025-03-31", ("2024-08-15", 6000), ("2025-02-15", 4000))
    run = o.run(o.p)
    o.ok(o.post("/market_instruments", instrument_type="residual_mix", market="GB",
                kg_co2e_per_kwh=0.40, gwp_set="AR6", start_date="2024-04-01",
                end_date="2025-03-31"))
    for year in (2024, 2025):
        text = asks(o, run, year)
        assert not days_asked_for(text) and "/reference/" not in text, text
    assert figure(o, compute(o, text), MARKET) == pytest.approx(4000)


@pytest.mark.parametrize("held, asked, rates, by_hand", (
    (("2025-01-01", "2025-06-30"), [("2025-07-01", "2025-12-31")], (0.25,),
     2000 * 0.40 + 5000 * 0.25 + 3000 * 0.25),
    (("2025-07-01", "2025-12-31"), [("2025-01-01", "2025-06-30")], (0.25,),
     2000 * 0.25 + 5000 * 0.40 + 3000 * 0.40),
    (("2025-04-01", "2025-09-30"), [("2025-01-01", "2025-03-31"), ("2025-10-01", "2025-12-31")],
     (0.25, 0.35), 2000 * 0.25 + 5000 * 0.40 + 3000 * 0.35)),
    ids=("its first half", "its second half", "its middle"))
def test_a_rate_for_part_of_the_year_leaves_the_rest_to_be_stated(  # noqa: F811
        live, held, asked, rates, by_hand):
    """2,000 kWh in February, 5,000 in July and 3,000 in November, and a rate of 0.40 held for
    some of the year. A rate for its first day, or for its last, is none for the other."""
    o = used(live, "2025-01-01", "2025-12-31", ("2025-02-15", 2000), ("2025-07-15", 5000),
             ("2025-11-15", 3000))
    o.ok(o.post("/market_instruments", instrument_type="residual_mix", market="GB",
                kg_co2e_per_kwh=0.40, gwp_set="AR6", start_date=held[0], end_date=held[1]))
    text = asks(o, o.run(o.p), 2025)
    assert days_asked_for(text) == asked
    state(o, text, *rates)
    again = compute(o, text)
    assert asks(o, again, 2025) is None
    assert figure(o, again, MARKET) == pytest.approx(by_hand)


def test_the_two_runs_of_a_pair_are_each_priced_at_their_own_years_rate(live):  # noqa: F811
    """8,000 kWh at 0.40 in 2024 and 10,000 at 0.25 in 2025: 3.2 t and 2.5 t, a fall of
    21.875 %. Followed on 63d98ba8 the disclosure said 25 % more."""
    o = two_years(live)
    mix(o, year=2024, status="not_published", kg_co2e_per_kwh=None,
        publication="The regulator's letter of 12 May 2025.")
    mix(o)
    runs = {"base": o.run(o.last), "current": o.run(o.p)}
    todo = parts(text_of(esrs(o, runs), "market-based totals"), runs)
    assert days_asked_for(todo["base"]) == [("2024-01-01", "2024-12-31")]
    assert days_asked_for(todo["current"]) == [("2025-01-01", "2025-12-31")]
    state(o, todo["base"], 0.40)
    # A rate for the one year clears nothing of the other.
    now = parts(text_of(esrs(o, runs), "market-based totals"), runs)
    assert not days_asked_for(now["base"])
    assert days_asked_for(now["current"]) == [("2025-01-01", "2025-12-31")]
    state(o, todo["current"], 0.25)
    runs = {which: compute(o, does) for which, does in todo.items()}
    found = esrs(o, runs)
    assert text_of(found, "market-based totals") is None
    change = found["e1_6_comparative"]["figures"]["scope2_market_based_tco2e"]
    assert (LAST[4], THIS[4]) == (8000, 10000)
    assert (change["prior"], change["current"]) == (pytest.approx(3.2), pytest.approx(2.5))
    assert change["change_pct"] == pytest.approx(-21.875)

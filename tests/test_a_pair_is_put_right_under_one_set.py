"""Two runs refused as a pair are put right under one GWP set, and by a run that is right.

Measured on 63d98ba8 with 2024 computed under AR5 at the grid average and 2025 under AR6 at a
published mix. The text loaded 2024's mix and computed 2024 under AR5: followed, the same
report refused the two as of different sets. And where 2024 had been computed again before its
mix was on file, the text offered that run, whose own refusal was the same.
"""
import re

import pytest

from tests.recompute_cases_util import figure
from tests.recompute_pairs_cases_util import (AT_ONE_MIX, CHANGE, G, MIX, REDUCED, esrs, gri,
                                              publish, two_years)
from tests.recompute_scope2_cases_util import mix
from tests.refusal_cases_util import FACTS, compute, names_only_routes
from tests.report_gates_util import EQUITY, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_recompute_pairs_names_its_calls import at, parts, text_of

PRICED, VINTAGE = "market-based totals", "change of GWP vintage"
APPROACH = "the consolidation approach changed"


def under(o, gwp_set, period):
    return o.ok(o.post("/calculate/run", reporting_period_id=period,
                       gwp_set=gwp_set))["run"]["id"]


def right(body, figures):
    for path, by_hand in figures.items():
        assert at(body, path) == pytest.approx(by_hand), path


def test_a_rate_is_loaded_and_the_run_computed_under_the_reporting_runs_set(live):  # noqa: F811
    """8,000 kWh and 10,000 at a mix of 0.30: 2.4 t and 3 t, both under AR6."""
    o = two_years(live)
    mix(o, gwp_set="AR6")
    runs = {"base": under(o, "AR5", o.last), "current": o.run(o.p)}
    text = text_of(gri(o, runs), PRICED)
    assert text_of(gri(o, runs), VINTAGE)
    names_only_routes(text)
    todo = parts(text, runs)
    assert set(todo) == {"base"} and "AR5" not in todo["base"], text
    publish(o, text)
    runs["base"] = compute(o, todo["base"])
    body = gri(o, runs)
    assert (text_of(body, PRICED), text_of(body, VINTAGE)) == (None, None)
    right(body, {REDUCED: (8 - 10) * MIX})


def test_the_reporting_run_is_not_computed_under_the_other_runs_set(live):  # noqa: F811
    """The base run is priced at a mix of its own set, AR5, that has no AR6 twin on file."""
    o = two_years(live)
    mix(o, year=2024, gwp_set="AR5")
    runs = {"base": under(o, "AR5", o.last), "current": o.run(o.p)}
    todo = parts(text_of(gri(o, runs), PRICED), runs)
    assert set(todo) == {"base", "current"}
    for does in todo.values():
        assert "gwp_set=AR6" in does and "gwp_set=AR5" not in does, does
        publish(o, does)
    runs = {which: compute(o, does) for which, does in todo.items()}
    body = gri(o, runs)
    assert (text_of(body, PRICED), text_of(body, VINTAGE)) == (None, None)
    right(body, {REDUCED: (8 - 10) * MIX})


CERTIFICATE = dict(instrument_type="rec", kg_co2e_per_kwh=0, coverage_kwh=5000, market="GB",
                   start_date="2024-01-01", end_date="2024-12-31")


def of_another_approach_and_set(o):
    """(the certificate held under AR5 alone, the runs): 2024 with it, 2025 under AR6."""
    cert = o.ok(o.post("/market_instruments", gwp_set="AR5", **CERTIFICATE))["id"]
    base = under(o, "AR5", o.last)
    o.consolidate("equity_share", EQUITY)
    return cert, {"base": base, "current": o.run(o.p)}


def test_what_the_other_set_had_alone_is_stated_again(live):  # noqa: F811
    """2024 is under another approach and under AR5, with a certificate for 5,000 of its 8,000
    kWh: computed under AR6 without it, the market-based figure was 8,000 kWh at the grid."""
    o = two_years(live)
    cert, runs = of_another_approach_and_set(o)
    does = parts(text_of(esrs(o, runs), APPROACH), runs)["base"]
    assert f"tate instruments {cert} again, each at its rate under AR6" in does, does
    o.ok(o.post("/market_instruments", gwp_set="AR6", **CERTIFICATE))
    now = parts(text_of(esrs(o, runs), APPROACH), runs)["base"]
    assert "/market_instruments" not in now, now
    runs["base"] = compute(o, does)
    right(esrs(o, runs), CHANGE)
    assert figure(o, runs["base"], "scope2.market_based") == pytest.approx(3000 * G)


def test_nor_is_a_run_without_it_offered(live):  # noqa: F811
    """2024 computed under AR6 already, all 8,000 kWh of it at the grid average."""
    o = two_years(live)
    cert, runs = of_another_approach_and_set(o)
    without = o.run(o.last)
    does = parts(text_of(esrs(o, runs), APPROACH), runs)["base"]
    assert f"tate instruments {cert} again" in does and f"#{without}" not in does, does


def test_a_run_that_repeats_the_refusal_is_not_offered(live):  # noqa: F811
    o = two_years(live)
    mix(o)
    runs = {"base": o.run(o.last), "current": o.run(o.p)}
    at_the_grid = o.run(o.last)
    text = parts(text_of(esrs(o, runs), PRICED), runs)["base"]
    assert f"#{at_the_grid}" not in text, text
    publish(o, text)
    text = parts(text_of(esrs(o, runs), PRICED), runs)["base"]
    assert f"#{at_the_grid}" not in text and "/reference/" not in text, text
    at_the_mix = compute(o, text)
    text = parts(text_of(esrs(o, runs), PRICED), runs)["base"]
    assert re.match(rf"Run #{at_the_mix} is a sound, current", text), text
    body = esrs(o, {**runs, "base": at_the_mix})
    assert text_of(body, PRICED) is None
    right(body, AT_ONE_MIX)


def test_a_run_of_another_boundary_is_not_offered(live):  # noqa: F811
    """2024 computed again under an approach given up again since: it is no way out of a
    refusal over the approach, though its data is the data of today."""
    o = two_years(live)
    first = o.run(o.last)
    o.consolidate("equity_share", EQUITY)
    o.ok(o.post("/entities", name="Site", accounting_category="subsidiary",
                **{**FACTS, "equity_share_pct": 100}))
    runs = {"base": first, "current": o.run(o.p)}
    between = o.run(o.last)
    o.consolidate("financial_control", EQUITY)
    todo = parts(text_of(esrs(o, runs), APPROACH), runs)
    assert set(todo) == {"base", "current"}
    assert f"#{between}" not in todo["base"], todo
    runs = {which: compute(o, does) for which, does in todo.items()}
    assert text_of(esrs(o, runs), APPROACH) is None

"""A refusal of two runs together says which of them to compute again, and how.

Measured on 59c95f48 over 2024 under operational control and 2025 under equity share: the
ESRS E1 comparative said "restate the comparative run on one approach first". Asked with the
boundary declared since given up again, it said the same, and restating the comparative run
changed nothing: the run to compute again was the other.

Each `Pair` reads its text over HTTP and follows it with the ids and parameters it prints and
no others; the figures the report then gives are worked out by hand beside the case.
"""
import re

import pytest

from tests.recompute_cases_util import GRID, names_every_computation, open_again, strings
from tests.recompute_pairs_cases_util import (LABELS, PAIRS, PASSED_AS, bind_the_annex,
                                               left_one_out, target)
from tests.recompute_scope2_cases_util import declare_scope_2
from tests.refusal_cases_util import compute, names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)


def text_of(body, words):
    found = {t for t in strings(body) if words in t}
    found = {t for t in found if not any(other != t and other in t for other in found)}
    assert len(found) <= 1, found
    return found.pop() if found else None


def parts(text, runs):
    """{"base" or "current": what the text says to do about it}, by the run it names."""
    by_id = {run: which for which, run in runs.items()}
    found = re.split(r"For the (\w+) run #(\d+): ", text)[1:]
    out = {}
    for label, run, does in zip(found[::3], found[1::3], found[2::3]):
        which = by_id[int(run)]
        assert label in LABELS[which], text
        out[which] = does
    return out


def at(body, path):
    for key in path.split("."):
        body = body[key]
    return body


@pytest.mark.parametrize("frozen", (False, True), ids=("open", "frozen"))
@pytest.mark.parametrize("case", PAIRS)
def test_the_text_says_which_run_and_followed_clears_the_refusal(live, case, frozen):  # noqa: F811
    p = PAIRS[case]
    o, runs = p.setup(live)
    if frozen:
        for period in (o.last, o.p):
            o.ok(o.post(f"/reporting_periods/{period}/freeze"))
    text = text_of(p.read(o, runs), p.words)
    names_only_routes(text)
    names_every_computation(text)
    todo = parts(text, runs)
    assert set(todo) == set(p.behind), text
    p.act(o, text)

    was = dict(runs)
    for which, does in todo.items():
        passed = PASSED_AS[p.read.__name__][which]
        assert passed in does, does
        fresh = {"reporting_period_id": open_again(o, does)} if frozen else {}
        runs[which] = compute(o, does, **fresh)
    body = p.read(o, runs)
    assert text_of(body, p.words) is None
    for path, by_hand in p.figures.items():
        assert at(body, path) == pytest.approx(by_hand), path

    # Asked over the two it was asked of first, the text now says which run to pass instead.
    after = parts(text_of(p.read(o, was), p.words), was)
    for which, does in after.items():
        assert f"Run #{runs[which]} is a sound, current" in does, does
        assert re.search(rf"{PASSED_AS[p.read.__name__][which]}\b.*{runs[which]}", does), does


# --- the base run of a target, which the target keeps ------------------------------------

def of_a_guessed_scope(api):
    """2024 with 500 kWh of a category no rule puts in a scope, bound to the grid factor."""
    o, runs = left_one_out(api)
    bind_the_annex(o, text_of(target("1+2")(o, runs), "the base run is PARTIAL"))
    return o, {"base": o.run(o.last), "current": o.run(o.p)}


@pytest.mark.parametrize("setup, words, act, coverage", (
    (left_one_out, "the base run is PARTIAL", bind_the_annex, "1+2+3"),
    (of_a_guessed_scope, "base run: ", declare_scope_2, "1+2")), ids=("partial", "guessed scope"))
@pytest.mark.parametrize("frozen", (False, True), ids=("open", "frozen"))
def test_a_target_is_set_again_on_the_run_that_replaces_its_base(
        live, setup, words, act, coverage, frozen):  # noqa: F811
    """8,000 kWh, and the 500 the base run left out or put in Scope 3, are 8,500 at 0.169972:
    1.444762 t. "Pass the new run as base_run_id" is no way to a target,
    whose report takes no such parameter: it keeps the run it was set on."""
    o, runs = setup(live)
    if frozen:
        o.ok(o.post(f"/reporting_periods/{o.last}/freeze"))
    ask = target(coverage)
    text = text_of(ask(o, runs), words)
    names_only_routes(text)
    names_every_computation(text)
    assert text.endswith("then re-base the target on the new run (POST /targets with its "
                         "base_run_id)"), text
    act(o, text)
    fresh = {"reporting_period_id": open_again(o, text)} if frozen else {}
    new = {**runs, "base": compute(o, text, **fresh)}
    body = ask(o, new)
    assert text_of(body, words) is None
    assert at(body, "base.base_emissions_tco2e") == pytest.approx(8.5 * GRID["AR6"], abs=1e-6)
    now = text_of(ask(o, runs), words)
    assert f"re-base the target on it (POST /targets with base_run_id={new['base']})" in now

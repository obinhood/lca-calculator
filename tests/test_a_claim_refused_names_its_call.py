"""The refusals of a claim that named no call, and those that named another than the one beside.

Measured on 63d98ba8. A target whose base run had been computed again was told by two texts to
use the new run and by the third to "Recompute the base period". The neutrality claim over an
investee declared as an activity and as a position said to recompute, and not what to take out
first; the readiness check on an entity's days said to correct them and named no run to compute.
"""
import pytest

from app.services.assurance import readiness_assessment
from app.services.boundary_days import DAYS_CHECK
from tests.recompute_cases_util import GRID, said, strings
from tests.recompute_pairs_cases_util import target, two_years
from tests.refusal_cases_util import (FACTS, POSITION, POWER, WASTE, WHY, compute, names_only_routes,
                                       numbered, org, pack)
from tests.report_gates_util import EQUITY, GAS_KG_PER_KWH, seeded  # noqa: F401
from tests.test_a_row_put_right_keeps_what_was_declared import row_of
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_held_part_of_a_period import Bought
from tests.test_entities_outside_a_period import kg
from tests.test_recompute_pairs_names_its_calls import text_of

G = GRID["AR6"]


def test_every_text_over_a_base_run_offers_the_run_that_replaces_it(live):  # noqa: F811
    """A venture's share corrected from 40 % to 60 %: 10,000 kWh of ours in 2024 and 10,000 of
    its, 16,000 x G."""
    o = two_years(live, ("2024-06-16", "electricity", "", "JV", 10000, "kWh", "GB"))
    o.consolidate("equity_share", EQUITY)
    jv = o.ok(o.post("/entities", name="JV", accounting_category="associate", **FACTS))["id"]
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=row_of(o, "JV")["id"]))
    runs = {"base": o.run(o.last)}
    o.ok(o.post(f"/entities/{jv}/correct", {"reason": WHY, "equity_share_pct": 60}))
    runs["current"] = o.run(o.p)
    ask = target("1+2")                 # and its Scope 3 share is not shown to be small

    def of_the_base():
        return {t for t in strings(ask(o, runs)) if f"base run #{runs['base']}" in t}
    before = of_the_base()
    assert len(before) == 3 and all("POST /calculate/run with" in t for t in before), before
    new = compute(o, before.pop())
    after = of_the_base()
    assert len(after) == 3, after
    for text in after:
        assert f"Run #{new} is a sound, current" in text and "/calculate/run" not in text, text
    body = ask(o, {**runs, "base": new})
    assert body["base"]["base_emissions_tco2e"] == pytest.approx(14 * G)
    assert not [t for t in strings(body) if f"base run #{new}" in t]


def test_the_neutrality_claim_over_an_investee_declared_twice(live):  # noqa: F811
    """1,000 kg of waste at 0.48 declared Category 15 beside a position of 1,500 kg: the row is
    taken out, and the gross is 1.69972 t + 1.5."""
    o = org(live, POWER, WASTE)
    row = row_of(o, "Skip")["id"]
    o.ok(o.post("/activities/ghgp-categories", ghgp_category=15, activity_ids=row))
    o.ok(o.post("/finance/positions", as_of_date="2025-06-30", **POSITION))
    words = "declared through BOTH"
    run, later = o.run(o.p), o.run(o.p)         # computed again with nothing put right
    text = said(o, run, "neutrality", words)
    names_only_routes(text)
    assert f"#{later}" not in text, text
    assert numbered(text, "activities") == [row], text
    o.ok(o.post(f"/activities/{row}/void", {"reason": WHY}))
    again = compute(o, text)
    body = o.report("neutrality", run_id=again)
    assert text_of(body, words) is None
    assert body["gross_tco2e"] == pytest.approx(10 * G + 1.5, abs=1e-6)
    assert f"Run #{again} is a sound, current" in said(o, run, "neutrality", words)


def test_the_readiness_check_on_an_entitys_days_names_its_calls(live):  # noqa: F811
    """A bill of February for a plant bought on 1 July. The check said "correct their days, or
    void what was counted, and compute the run again"; its pack still does, which is stamped."""
    y = Bought(live)
    late = y.bill("2025-02-20")
    run = y.run(2025)

    def days(of, **as_filed):
        return y.ask(lambda db, r: next(c for c in readiness_assessment(db, r, **as_filed)[
            "checks"] if c["check"] == DAYS_CHECK), of)
    check = days(run)
    assert check["pass"] is False
    names_only_routes(check["detail"])
    assert late in numbered(check["detail"], "activities"), check
    filed = days(run, as_computed=True)
    assert filed["detail"].endswith("/void), and compute the run again")
    assert filed in pack(y.o, run)["sections"]["10_readiness_and_standard"]["checks"]
    y.o.ok(y.o.post(f"/activities/{late}/void", {"reason": WHY}))
    again = compute(y.o, check["detail"])
    assert days(again)["pass"] is True
    assert kg(y.o, again) == pytest.approx(kg(y.o, run) - 5000 * GAS_KG_PER_KWH)

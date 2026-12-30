"""A text that says to compute a run again asks for the run it would replace: its GWP set, with
what is stated under it, and what its financed positions were asked for.

Measured on 63d98ba8: a run of 1,500 kg of financed emissions as of 30 June, computed again as
its text said, had 3,000; "or compute under gwp_set=AR5 in place of AR6" left out a certificate
and a residual mix stated under AR6, 5,000 kg for 3,600; and a run that kept no GWP set was to
be computed with "gwp_set=None", which is refused.
"""
import re

import pytest

from app.models import ActivityRecord, CalculationRun, EmissionFactor
from tests.recompute_cases_util import GRID, figure, said, strings
from tests.recompute_pairs_cases_util import two_years
from tests.recompute_scope2_cases_util import MARKET, mix, printed
from tests.refusal_cases_util import (POSITION, POWER, UNKNOWN, WHY, compute, edit,
                                       names_only_routes, numbered, org)
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

G = GRID["AR6"]


# --- another GWP set ----------------------------------------------------------------------

ANNEX = ("2025-02-15", "electricity", "annex", "Annex", 10000, "kWh", "GB")
CERTIFICATE = dict(instrument_type="rec", kg_co2e_per_kwh=0, coverage_kwh=4000, market="GB",
                   start_date="2025-01-01", end_date="2025-12-31")
IN_PLACE = "compute under the set they are all stated in, gwp_set=AR5 in place of AR6 below"


def under_ar5_alone(live):  # noqa: F811
    """10,000 kWh on a factor of 0.5 kg stated under AR5 alone, asked for under AR6."""
    live.load_factors("category,subcategory,unit,value,gwp_set,geography,year\n"
                      "electricity,annex,kWh,0.5,AR5,GB,2025\n")
    o = org(live, ANNEX)
    (row,) = o.ok(o.get("/activities"))["items"]
    with live.Session() as db:
        factor = db.query(EmissionFactor.id).filter_by(source="TEST_LOADER").one()[0]
    o.ok(o.post(f"/mappings/{row['id']}/override", factor_id=factor))
    return o


def told(o, run):
    text = o.ok(o.get("/results/summary", run_id=run))["coverage"]["coverage_remedy"]
    names_only_routes(text)
    return text


def compute_under_ar5(o, text):
    return compute(o, text, gwp_set="AR5")


@pytest.mark.parametrize("own", (False, True), ids=("the published mix", "our own rate"))
def test_what_is_stated_under_the_one_set_is_stated_under_the_other(live, own):  # noqa: F811
    """A certificate for 4,000 kWh at zero and a rate of 0.60 leave 6,000 x 0.60 = 3,600 kg. Our
    own rate goes before a published one, which would have 6,000 x 0.70."""
    o = under_ar5_alone(live)
    held = o.ok(o.post("/market_instruments", gwp_set="AR6", **CERTIFICATE))["id"]
    # One of another year is no part of this one.
    o.ok(o.post("/market_instruments", gwp_set="AR6", **{
        **CERTIFICATE, "start_date": "2024-01-01", "end_date": "2024-12-31"}))
    rate = dict(instrument_type="residual_mix", market="GB", kg_co2e_per_kwh=0.60)
    ids = [held]
    if own:
        mix(o, kg_co2e_per_kwh=0.70, gwp_set="AR6")
        ids += [o.ok(o.post("/market_instruments", gwp_set="AR6", **rate))["id"]]
    else:
        mix(o, kg_co2e_per_kwh=0.60, gwp_set="AR6", gas_basis="co2e")
    run = o.run(o.p)
    text = told(o, run)
    assert IN_PLACE + ", once what is stated under AR6 alone is stated under it too" in text
    assert numbered(text, "state instruments") == ids, text
    assert ("/reference/residual_mix_rates" in text) is not own, text
    asked = printed(text, "POST /reference/residual_mix_rates") if not own else {}
    assert asked == ({} if own else {
        "market": "GB", "year": "2025", "gwp_set": "AR5", "gas_basis": "co2e",
        "kg_co2e_per_kwh": "", "publisher": "AIB"}), text

    o.ok(o.post("/market_instruments", gwp_set="AR5", **CERTIFICATE))
    text = told(o, run)
    assert ("state instruments" in text) is own and "once what is stated" in text, text
    if own:
        assert numbered(text, "state instruments") == ids[1:]
        o.ok(o.post("/market_instruments", gwp_set="AR5", **rate))
    else:
        mix(o, **{**asked, "kg_co2e_per_kwh": 0.60})
    text = told(o, run)
    assert IN_PLACE in text and "once what is stated" not in text, text
    again = compute_under_ar5(o, text)
    assert figure(o, again, "scope2.location_based") == pytest.approx(5000)
    assert figure(o, again, MARKET) == pytest.approx(3600)


def test_the_other_set_is_offered_plainly_where_nothing_is_lost(live):  # noqa: F811
    """A certificate of no stated set is applied under either: 6,000 kWh at 0.5."""
    o = under_ar5_alone(live)
    for gwp_set in ("AR5", "AR6"):
        o.ok(o.post("/market_instruments", gwp_set=gwp_set, **CERTIFICATE))
    text = told(o, o.run(o.p))
    assert IN_PLACE in text and "once what is stated" not in text, text
    assert figure(o, compute_under_ar5(o, text), MARKET) == pytest.approx(3000)


# --- the financed positions it was asked for ----------------------------------------------

def held(o):
    """1.5 t of an investee of June, and 1.5 t of one of November."""
    o.ok(o.post("/finance/positions", as_of_date="2025-06-30", **POSITION))
    o.ok(o.post("/finance/positions", as_of_date="2025-11-30",
                **{**POSITION, "investee_name": "Later"}))


@pytest.mark.parametrize("asked, by_hand, words", (
    ({"financed_as_of": "2025-06-30"}, 1500, " and financed_as_of=2025-06-30"),
    ({}, 3000, None)), ids=("as of a day of its own", "as of the period's end"))
def test_a_stale_run_is_computed_again_as_of_the_day_it_was(  # noqa: F811
        live, asked, by_hand, words):
    o = org(live, POWER)
    held(o)
    run = o.ok(o.post("/calculate/run", reporting_period_id=o.p, **asked))["run"]["id"]
    o.upload([UNKNOWN], name="late.csv")
    text = said(o, run, "secr", "run is STALE")
    assert ("financed" in text) is bool(words) and (not words or words in text), text
    assert figure(o, compute(o, text), "financed_co2e") == pytest.approx(by_hand)


def test_a_run_refused_over_a_figure_is_asked_for_as_it_was(live):  # noqa: F811
    """1e308 L on the factor of diesel is no number. Its text gave the period and the GWP set,
    and so a run of 3,000 kg of financed emissions where 1,500 was asked for."""
    o = org(live, ("2025-04-15", "diesel", "", "HQ", 1000, "L", "GB"))
    held(o)
    o.run(o.p)
    (row,) = [a["id"] for a in o.ok(o.get("/activities"))["items"]]
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=row).update({"quantity": 1e308}))

    def refused(**asked):
        r = o.post("/calculate/run", reporting_period_id=o.p, gwp_set="AR6", **asked)
        assert r.status_code == 422, r.text
        found = r.json()["error"]["context"]["remedies"]
        (text,) = [t for t in found if t.startswith(f"activity {row}:")]
        return text
    text = refused(financed_as_of="2025-06-30", include_financed=True,
                   financed_include_scope3=False)
    assert ("(POST /calculate/run with reporting_period_id=1, gwp_set=AR6, "
            "include_financed=true, financed_as_of=2025-06-30 and financed_include_scope3=false)"
            ).replace("_id=1", f"_id={o.p}") in text, text
    without = refused(include_financed=False)
    assert "gwp_set=AR6 and include_financed=false)" in without, without
    assert "financed" not in refused()

    o.ok(o.post(f"/activities/{row}/void", {"reason": WHY}))
    o.upload([("2025-04-15", "diesel", "", "HQ", 1000, "L", "GB")], name="right.csv")
    assert figure(o, compute(o, text), "financed_co2e") == pytest.approx(1500)
    assert figure(o, compute(o, without), "financed_co2e") is None


# --- a run that kept no GWP set -----------------------------------------------------------

def of_no_set(live, o, *runs):  # noqa: F811
    edit(live, lambda db: db.query(CalculationRun).filter(CalculationRun.id.in_(runs)).update(
        {"gwp_set": None}, synchronize_session=False))


def test_no_text_names_a_set_that_is_none(live):  # noqa: F811
    """The API computes under AR6 unless told, and refuses "None" (400)."""
    o = org(live, POWER)
    run = o.run(o.p)
    of_no_set(live, o, run)
    o.upload([("2025-03-15", "electricity", "", "Late", 500, "kWh", "GB")], name="late.csv")
    for report in ("secr", "neutrality", "removals", "esrs_e1", "gri", "cdp", "issb_s2",
                   "scope3_inventory", "sb253", "esos", "ecovadis"):
        body = list(strings(o.report(report, run_id=run)))
        assert not [t for t in body if "gwp_set=None" in t], report
    text = said(o, run, "secr", "run is STALE")
    assert figure(o, compute(o, text), "total_co2e") == pytest.approx(10500 * G)


def test_nor_does_the_text_of_a_base_year_or_of_a_comparative(live):  # noqa: F811
    o = two_years(live)
    base, now = o.run(None), o.run(o.p)
    of_no_set(live, o, base, now)
    o.upload([("2024-03-15", "electricity", "", "Late", 500, "kWh", "GB")], name="late.csv")
    target = o.ok(o.post("/targets", name="T", target_type="near_term", base_run_id=base,
                         base_year=2024, target_year=2030, target_reduction_pct=0.42,
                         scope_coverage="1+2", ambition="1.5C"))["id"]
    texts = list(strings(o.report("sbti", target_id=target, current_run_id=now,
                                  current_year=2025)))
    (scoped,) = {t for t in texts if "Scope the base year to a reporting period" in t}
    assert "gwp_set=AR6)" in scoped and not [t for t in texts if "gwp_set=None" in t]

    ends_within = o.run(o.period("To March 2025", "2024-04-01", "2025-03-31"))
    texts = list(strings(o.report("secr", run_id=now, comparative_run_id=ends_within)))
    assert [t for t in texts if re.search(r"Open one that does .*gwp_set=AR6\)", t)]
    assert not [t for t in texts if "gwp_set=None" in t]

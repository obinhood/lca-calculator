"""A restated year says which of the filed year's removals it does not hold.

A removal belongs to one reporting period, and a filed year is restated in another over the
same dates. Measured on 25e04c75: the restatement of a year holding 7 t removed and 1 t of it
re-emitted was ready with null for each removals figure, and no warning. It is a warning and
no blocker: a restated year may really have none, and the filed year's records then stay.

Gas at 0.18316 kgCO2e/kWh: 100,000 kWh is 18.316 t. Removals of 5 t and 2 t, 1 t of the first
re-emitted, are 6 t net, and 12.316 t is left. Both databases.
"""
import re

import pytest

from tests.refusal_cases_util import compute, names_only_routes, pack
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_a_restated_year_keeps_its_credits import freeze, year_of
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_removals_carried_to_a_restated_year import (CARRY, KG, NET, carry, filed_year,
                                                            held, removal, stated)

ALL_THREE = "2 removals of 7.0 t and 1 reversal of 1.0 t"
VOID = {"reason": "Another landowner's forest."}


def warned(o, run):
    """The statement's warning, or None; and every report that prints a removals figure says
    the same."""
    r = o.report("removals", run_id=run)
    found = [w for w in r["warnings"] if "restates period" in w]
    text = found[0] if found else None
    revenue = dict(net_revenue_millions=10, revenue_period_days=365)
    s2 = o.report("issb_s2", run_id=run)["ghg_emissions_tco2e"]
    (tcfd,) = [d["ghg_emissions_tco2e"] for p in o.report("tcfd", run_id=run)["pillars"]
               for d in p["recommended_disclosures"] if "ghg_emissions_tco2e" in d]
    said = [o.report("esrs_e1", run_id=run, **revenue)["e1_7_removals_and_credits"][
                "inventory_removals"],
            s2, tcfd, o.report("csddd", run_id=run)["article_22_carbon_inputs"][
                "ghg_inventory"]["ghg_emissions_tco2e"],
            o.ok(o.get("/results/summary", run_id=run))]
    assert [x.get("removals_not_carried_warning") for x in said] == [text] * 5
    assert len(found) == (text is not None)
    return text


def followed(o, text):
    """The removals the text says to carry, carried, and the run it says to compute."""
    names_only_routes(text)
    for source, target in re.findall(CARRY, text):
        o.ok(carry(o, int(target), int(source)))
    return compute(o, text)


def restated(o, label="FY25 restated"):
    p = o.period(label)
    o.screen(p)
    return p, o.run(p)


def test_a_restated_year_without_them_names_the_call_that_carries_them(live):  # noqa: F811
    o = filed_year(live)
    assert warned(o, o.filed) is None
    second, run = restated(o)
    r = o.report("removals", run_id=run)
    assert (r["disclosure_ready"], [r[k] for k in KG[1:]]) == (True, [None] * 4)
    text = warned(o, run)
    assert text and text.startswith(
        f"reporting period {second} restates period {o.p}, which is frozen and holds "
        f"{ALL_THREE} that period {second} does not"), text
    assert stated(o, followed(o, text)) == NET
    assert warned(o, o.run(second)) is None and warned(o, o.filed) is None


def test_it_names_what_is_missing_and_no_more(live):  # noqa: F811
    """The 5 t typed in again and the 2 t, said to be the filed one, voided there: the reversal
    alone is missing."""
    o = filed_year(live)
    second = o.period("FY25 restated")
    o.screen(second)
    removal(o, second, 5)
    void = removal(o, second, 2, method="biochar", stands_for_record_id=o.records[1])
    o.ok(o.post(f"/removals/{void}/void", VOID))
    run = o.run(second)
    text = warned(o, run)
    assert "holds 1 reversal of 1.0 t that" in text and "stands_for" not in text, text
    assert stated(o, followed(o, text)) == pytest.approx((18316, 5000, 1000, 4000, 14316))


def test_one_typed_in_corrected_is_named_beside_what_it_corrects(live):  # noqa: F811
    """4 t is recorded in the restated year in place of the filed 5 t. Carried too, the 5 t
    would count beside it, so the call named asks whether it is that removal put right (which
    answer leads where: test_the_year_that_every_text_leads_to)."""
    o = filed_year(live)
    second = o.period("FY25 restated")
    o.screen(second)
    corrected = removal(o, second, 4)
    text = warned(o, o.run(second))
    assert f"holds {ALL_THREE} that" in text, text
    assert (f"&stands_for=<its id>:{corrected} if record {corrected} of period {second} is one "
            f"of its records {o.records[0]}, {o.records[1]} put right)") in text, text
    names_only_routes(text)
    ((source, target),) = re.findall(CARRY, text)
    assert o.ok(carry(o, int(target), int(source)))["others_there"] == [corrected]
    assert warned(o, compute(o, text)) is None


@pytest.mark.parametrize("why", ["it has none", "voided since", "still open", "a day less",
                                 "voided there"])
def test_a_year_that_lacks_nothing_is_not_warned(live, why):  # noqa: F811
    o = year_of(live)
    o.screen(o.p)
    kept = None if why == "it has none" else removal(o, o.p, 5)
    o.run(o.p)
    if why != "still open":
        freeze(o, o.p)
    if why == "voided since":
        o.ok(o.post(f"/removals/{kept}/void", VOID))
    second = o.period("Second", end="2025-12-30" if why == "a day less" else "2025-12-31")
    o.screen(second)
    if why == "voided there":
        (copy,) = o.ok(carry(o, second))["carried"]
        o.ok(o.post(f"/removals/{copy['id']}/void", VOID))
    assert warned(o, o.run(second)) is None


def test_a_restatement_filed_without_them_says_where_they_can_go(live):  # noqa: F811
    """It takes no removal now: the way there is a third period, to open and then open."""
    o = filed_year(live)
    second, run = restated(o)
    freeze(o, second)
    text = warned(o, run)
    assert "POST /reporting_periods)" in text, text
    names_only_routes(text)
    assert re.findall(CARRY, text) == [(str(o.p), " the new")]
    third = o.period("FY25 restated again")
    text = warned(o, run)
    assert re.findall(CARRY, text) == [(str(o.p), str(third))]
    o.screen(third)
    assert stated(o, followed(o, text)) == NET
    # The warning comes and goes with the ledger, and is in no filed run's stamp.
    filed = pack(o, run)["pack"]["content_hash"]
    for i in reversed(o.records):
        o.ok(o.post(f"/removals/{i}/void", VOID))
    assert warned(o, run) is None
    assert pack(o, run)["pack"]["content_hash"] == filed


def test_a_third_year_names_each_removal_once(live):  # noqa: F811
    """The second year was filed with the first's removals but for the 2 t, voided there, and 3 t
    of its own. The third lacks the second's three records; of the first's it is told nothing."""
    o = filed_year(live)
    second = o.period("FY25 restated")
    o.screen(second)
    copies = o.ok(carry(o, second))["carried"]
    o.ok(o.post(f"/removals/{copies[1]['id']}/void", VOID))
    removal(o, second, 3, method="soil_carbon")
    o.run(second)
    freeze(o, second)
    third, run = restated(o, "FY25 restated again")
    text = warned(o, run)
    assert "holds 2 removals of 8.0 t and 1 reversal of 1.0 t that" in text, text
    assert re.findall(CARRY, text) == [(str(second), str(third))]
    last = followed(o, text)
    assert stated(o, last) == pytest.approx((18316, 8000, 1000, 7000, 11316))
    assert warned(o, last) is None and len(held(o, third)) == 3


def test_a_third_year_is_told_what_the_second_never_held(live):  # noqa: F811
    o = filed_year(live)
    second, _ = restated(o)
    freeze(o, second)
    third, run = restated(o, "FY25 restated again")
    text = warned(o, run)
    assert f"restates period {o.p}, which is frozen and holds {ALL_THREE}" in text, text
    assert re.findall(CARRY, text) == [(str(o.p), str(third))]
    assert stated(o, followed(o, text)) == NET

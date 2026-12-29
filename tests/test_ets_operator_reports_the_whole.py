"""An ETS operator reports the whole of an installation it operates, whatever share it owns.

The MRV report published the run's CONSOLIDATED Scope 1 as the figure an installation
surrenders allowances against. By hand, gas at 0.18316 kg/kWh in FY25: a plant the group owns
40% of burned 9,000 kWh (1,648.44 kg) beside 6,000 kWh (1,098.96 kg) of its own.

    under equity share      0.4 x 1,648.44 + 1,098.96 = 1,758.336 kg, ready
    under financial control          0 + 1,098.96     = 1,098.960 kg, ready
    what the operator owes    1,648.44 + 1,098.96     = 2,747.400 kg

The rule was read in Directive 2003/87/EC Art. 3(f) and 12(3), Regulation (EU) 2018/2066
Art. 5 and 20, and the UK's 2020 Order art. 5 (services/ets_operator.py).
"""
import pytest

from app.models import EmissionLineItem
from app.services.frozen import parse_detail
from tests.report_gates_util import (  # noqa: F401  (fixtures)
    EQUITY, GAS_KG_PER_KWH, OPERATIONAL, api, seeded,
)
from tests.test_claims_over_a_moved_boundary import EDITED, Group
from tests.test_entity_correction import correct

OWN, PLANT = 6_000 * GAS_KG_PER_KWH / 1000, 9_000 * GAS_KG_PER_KWH / 1000
NOT_AN_OPERATORS = "is not an operator's"


def ets(g, run, scheme="EU ETS"):
    return g.o.report("ets_mrv", run_id=run, scheme=scheme, verified=True)


def refused(r):
    found = [b for b in r["blockers"] if NOT_AN_OPERATORS in b]
    assert not found or r["report_ready"] is False, r["blockers"]
    return found


@pytest.mark.parametrize("approach, facts, direct, ok", [
    # Operated by the group: only the whole of it is its figure.
    ("equity_share", dict(equity_share_pct=40, operational_control=True), 0.4, False),
    ("equity_share", dict(equity_share_pct=0, operational_control=True), 0.0, False),
    ("financial_control", dict(joint_financial_control=False, operational_control=True), 0.0,
     False),
    ("operational_control", dict(operational_control=True), 1.0, True),
    ("equity_share", dict(equity_share_pct=100, operational_control=True), 1.0, True),
    # Operated by somebody else: none of it is.
    ("equity_share", dict(equity_share_pct=40, operational_control=False), 0.4, False),
    ("equity_share", dict(equity_share_pct=100, operational_control=False), 1.0, False),
    ("equity_share", dict(equity_share_pct=0, operational_control=False), 0.0, True),
    ("operational_control", dict(operational_control=False), 0.0, True),
    # Nobody said who operates it: not known, at any share.
    ("equity_share", dict(equity_share_pct=100, operational_control=None), 1.0, False),
    ("operational_control", dict(operational_control=None), 1.0, False),
])
def test_only_the_operators_figure_is_ready(api, approach, facts, direct, ok):  # noqa: F811
    g = Group(api, "Approach", approach=approach)
    g.o.ok(correct(g.o, g.jv, "As the joint operating agreement states.",
                   **{"control_rationale": "Joint operating agreement.", **facts}))
    _, run = g.compute()
    for scheme, basis in (("EU ETS", "2003/87/EC"), ("UK ETS", "Order 2020 art. 5")):
        r = ets(g, run, scheme)
        assert r["direct_emissions_tco2e"] == pytest.approx(OWN + direct * PLANT, abs=5e-4)
        assert r["report_ready"] is ok, r["blockers"]
        if ok:
            assert r["blockers"] == []
        else:
            [said] = r["blockers"]
            assert NOT_AN_OPERATORS in said and "JV" in said and basis in said


def test_the_remedy_reports_the_whole_plant_and_can_be_set_back(api):  # noqa: F811
    g = Group(api, "Remedy", operational_control=True)
    filed = g.current
    [said] = refused(ets(g, filed))
    for call in ("POST /organisations/consolidation with approach=operational_control",
                 f"POST /calculate/run with reporting_period_id={g.fy25} and gwp_set=AR6"):
        assert call in said, said
    # As it prints it.
    g.o.consolidate("operational_control", OPERATIONAL)
    run = g.o.ok(g.o.post("/calculate/run", reporting_period_id=g.fy25,
                          gwp_set="AR6"))["run"]["id"]
    r = ets(g, run)
    assert r["report_ready"] is True, r["blockers"]
    assert r["direct_emissions_tco2e"] == pytest.approx(OWN + PLANT, abs=5e-4)

    def edited(key, on):
        return EDITED in " ".join(g.o.report(key, run_id=on, **(
            {"scheme": "EU ETS", "verified": True} if key == "ets_mrv" else {}))["blockers"])
    # While it is set, the group's own runs are of another boundary; set back, they are not,
    # and this one is. The message says to draw the report first.
    assert edited("neutrality", filed) and edited("gri", filed) and "before setting it" in said
    g.o.consolidate("equity_share", EQUITY)
    assert not edited("neutrality", filed) and not edited("gri", filed)
    assert edited("ets_mrv", run)


def test_stating_who_operates_the_plant_can_be_the_whole_remedy(api):  # noqa: F811
    g = Group(api, "Unstated", approach="operational_control")
    g.o.ok(correct(g.o, g.jv, "Never stated.", operational_control=None))
    _, run = g.compute()
    [said] = refused(ets(g, run))
    assert f"POST /entities/{g.jv}/correct with operational_control" in said
    assert "/organisations/consolidation" not in said
    g.o.ok(correct(g.o, g.jv, "The group appoints the site manager.", operational_control=True))
    _, again = g.compute()
    assert ets(g, again)["report_ready"] is True


def test_an_entity_with_no_direct_emissions_asks_nothing(api):  # noqa: F811
    """A 40% venture that only buys electricity has no Scope 1 for anybody to report."""
    o = api.org("Buyer")
    o.consolidate("equity_share", EQUITY)
    p = o.period()
    jv = o.ok(o.post("/entities", name="JV", accounting_category="associate",
                     equity_share_pct=40))["id"]
    o.upload([("2025-02-15", "electricity", "", "JV office", 9000, "kWh", "GB")], "jv.csv")
    o.ok(o.post("/activities/entity", entity_id=jv))
    o.upload([("2025-02-15", "gas", "", "own", 6000, "kWh", "GB")], "own.csv")
    r = o.report("ets_mrv", run_id=o.run(p), scheme="UK ETS", verified=True)
    assert r["report_ready"] is True, r["blockers"]
    assert r["direct_emissions_tco2e"] == pytest.approx(OWN, abs=5e-4)


def test_a_run_that_weighted_nothing_has_no_share_to_refuse(api):  # noqa: F811
    """A run older than the boundary dimension counted every line whole and froze no share."""
    import json
    g = Group(api, "Old", operational_control=True)
    with api.Session() as db:
        for line in db.query(EmissionLineItem).filter_by(run_id=g.current):
            d = parse_detail(line.details)
            d.pop("consolidation", None)
            line.details = json.dumps(d)
        db.commit()
    assert refused(ets(g, g.current)) == []


def test_direct_emissions_that_point_at_no_entity_of_the_organisation(api):  # noqa: F811
    """Nobody can say who operates it, and there is no entity to correct: the remedy is to
    attribute the activities."""
    from app.models import ActivityRecord
    g = Group(api, "Dangling", approach="operational_control", operational_control=True)
    with api.Session() as db:
        db.query(ActivityRecord).filter_by(entity_id=g.jv).update({"entity_id": 999_999})
        db.commit()
    _, run = g.compute()
    [said] = refused(ets(g, run))
    assert "POST /activities/entity" in said and "/correct" not in said, said
    g.o.ok(g.o.post("/activities/entity", entity_id=g.jv, source_file="jv.csv"))
    _, again = g.compute()
    r = ets(g, again)
    assert r["report_ready"] is True, r["blockers"]
    assert r["direct_emissions_tco2e"] == pytest.approx(OWN + PLANT, abs=5e-4)

"""ETS MRV reports what an installation's operator reports, whatever share it owns.

The report published the run's CONSOLIDATED Scope 1 as the figure allowances are surrendered
against. By hand, gas at 0.18316 kg/kWh in FY25: a plant the group owns 40% of burned
9,000 kWh (1,648.44 kg) beside 6,000 kWh (1,098.96 kg) of its own.

    the run's consolidated Scope 1
      equity share               0.4 x 1,648.44 + 1,098.96 = 1,758.336 kg
      financial control, not held             0 + 1,098.96 = 1,098.960 kg
    what the operator reports, whatever the run is consolidated under
      the group operates it          1,648.44 + 1,098.96   = 2,747.400 kg
      its partner does                      0 + 1,098.96   = 1,098.960 kg

The rule was read in Directive 2003/87/EC Art. 3(f) and 12(3), Regulation (EU) 2018/2066
Art. 5 and 20, and the UK's 2020 Order art. 5 (services/ets_operator.py).
"""
import io
import json

import pytest

from app.models import ActivityRecord, CalculationRun, EmissionLineItem, RunEntityBoundary
from app.services.frozen import parse_detail
from tests.report_gates_util import (  # noqa: F401  (fixtures)
    EQUITY, GAS_KG_PER_KWH, api, seeded,
)
from tests.test_claims_over_a_moved_boundary import EDITED, Group
from tests.test_entity_correction import correct, declared

OWN, PLANT = 6_000 * GAS_KG_PER_KWH / 1000, 9_000 * GAS_KG_PER_KWH / 1000
APPROACHES = {  # approach -> (facts that go with it, the plant's share in the run)
    "equity_share": (dict(equity_share_pct=40), 0.4),
    "financial_control": (dict(financial_control=False, joint_financial_control=False), 0.0),
    "operational_control": ({}, None),
}
UNKNOWN = "the direct emissions are not known"


def ets(o, run, scheme="EU ETS"):
    return o.report("ets_mrv", run_id=run, scheme=scheme, verified=True)


def held(api, name, approach="equity_share", **facts):  # noqa: F811
    """The group of the claims tests, its plant's facts as given: (group, its FY25 run)."""
    g = Group(api, name, approach=approach)
    g.o.ok(correct(g.o, g.jv, "As the joint operating agreement states.",
                   **{"control_rationale": "Joint operating agreement.", **facts}))
    return g, g.compute()[1]


def reproduced(r):
    """Every sum the report shows gives the figure it states, from the terms a reader sees."""
    shown = r["derivations"]
    assert shown["all_reconcile"] is True, shown.get("warning")
    direct, consolidated = shown["figures"]
    assert direct["reported"] == r["direct_emissions_tco2e"]
    assert consolidated["reported"] == r["run_consolidated_scope1_tco2e"]
    for figure, dp in ((direct, 3), (consolidated, 6)):
        assert round(sum(t["value"] for t in figure["terms"]), dp) == figure["reported"]
    rows = r["direct_emissions_by_entity"]
    for column, stated, dp in (("counted_tco2e", "direct_emissions_tco2e", 3),
                               ("run_consolidated_tco2e", "run_consolidated_scope1_tco2e", 6)):
        assert round(sum(row[column] for row in rows), dp) == r[stated]
    for row in rows:
        assert row["counted_tco2e"] + row["left_out_tco2e"] == pytest.approx(
            row["scope1_tco2e"], abs=1e-9)


@pytest.mark.parametrize("operated, direct", [(True, 2.747), (False, 1.099)])
@pytest.mark.parametrize("approach", sorted(APPROACHES))
def test_the_figure_is_the_operators_under_every_approach(  # noqa: F811
        api, approach, operated, direct):
    facts, share = APPROACHES[approach]
    g, run = held(api, "Approach", approach, operational_control=operated, **facts)
    share = float(operated) if share is None else share
    for scheme, law in (("EU ETS", "2003/87/EC"), ("UK ETS", "Order 2020 art. 5")):
        r = ets(g.o, run, scheme)
        assert r["direct_emissions_tco2e"] == direct
        assert r["report_ready"] is True, r["blockers"]
        assert law in r["direct_emissions_basis"]
        assert approach.replace("_", " ") in r["direct_emissions_basis"]
        assert r["run_consolidated_scope1_tco2e"] == round(OWN + share * PLANT, 6)
        own, plant = r["direct_emissions_by_entity"]
        assert (own["entity"], own["counted_tco2e"]) == ("Approach", round(OWN, 6))
        assert plant == {
            "entity": "JV", "operated_by_the_organisation": operated,
            "scope1_tco2e": round(PLANT, 6), "run_share_pct": 100 * share,
            "run_consolidated_tco2e": round(share * PLANT, 6),
            "counted_tco2e": round(PLANT, 6) if operated else 0.0,
            "left_out_tco2e": 0.0 if operated else round(PLANT, 6)}
        reproduced(r)


@pytest.mark.parametrize("share, operated, direct", [
    (0, True, 2.747), (0, False, 1.099), (100, True, 2.747), (100, False, 1.099)])
def test_no_share_of_ownership_moves_it(api, share, operated, direct):  # noqa: F811
    """A plant run for its owner is reported whole at 0%; one owned outright and run by
    somebody else is that operator's to report."""
    g, run = held(api, "Share", equity_share_pct=share, operational_control=operated)
    r = ets(g.o, run)
    assert r["report_ready"] is True, r["blockers"]
    assert r["direct_emissions_tco2e"] == direct
    assert r["run_consolidated_scope1_tco2e"] == round(OWN + share / 100 * PLANT, 6)
    reproduced(r)


@pytest.mark.parametrize("approach, share", [
    ("equity_share", 40), ("equity_share", 0), ("equity_share", 100),
    ("operational_control", 40)])
def test_a_plant_nobody_said_who_operates_leaves_the_figure_unknown(  # noqa: F811
        api, approach, share):
    """At 0% nothing of it is in the run's own total, and it may still be the group's to
    report whole. The remedy is one fact and a run: the approach stays as it is."""
    g, run = held(api, "Unstated", approach, equity_share_pct=share, operational_control=None)
    r = ets(g.o, run)
    assert r["direct_emissions_tco2e"] is None and r["report_ready"] is False
    [said] = r["blockers"]
    assert UNKNOWN in said and "who operates JV is not asserted" in said
    assert f"POST /entities/{g.jv}/correct with operational_control" in said
    assert "/organisations/consolidation" not in said
    # What is known is still stated: the run's own figure, and whose emissions are in doubt.
    in_run = OWN + (share / 100 if approach == "equity_share" else 1.0) * PLANT
    assert r["run_consolidated_scope1_tco2e"] == round(in_run, 6)
    own, plant = r["direct_emissions_by_entity"]
    assert own["counted_tco2e"] == round(OWN, 6) and plant["scope1_tco2e"] == round(PLANT, 6)
    assert (plant["operated_by_the_organisation"], plant["counted_tco2e"],
            plant["left_out_tco2e"]) == (None, None, None)
    assert r["derivations"]["calculations_refused"] == ["Direct emissions"]

    g.o.ok(correct(g.o, g.jv, "The group appoints the site manager.", operational_control=True))
    # Stated, and not computed yet: the call that would now be refused is not repeated.
    waiting = " ".join(ets(g.o, run)["blockers"])
    assert "/correct" not in waiting
    assert f"POST /calculate/run with reporting_period_id={g.fy25} and gwp_set=AR6" in waiting
    again = g.o.ok(g.o.post("/calculate/run", reporting_period_id=g.fy25,
                            gwp_set="AR6"))["run"]["id"]
    done = ets(g.o, again)
    assert done["report_ready"] is True, done["blockers"]
    assert done["direct_emissions_tco2e"] == 2.747


def test_a_plant_withdrawn_since_the_run_is_not_to_be_corrected(api):  # noqa: F811
    """A withdrawn entity takes no correction (409), so the refusal over a run that froze it
    asks for the run alone. Moved to the group before the withdrawal, all 15,000 kWh are the
    group's own: 2,747.4 kg."""
    g, run = held(api, "Withdrawn", operational_control=None, equity_share_pct=40)
    g.o.ok(g.o.post("/activities/entity", from_entity_id=g.jv, to_organisation=True))
    g.o.ok(g.o.post(f"/entities/{g.jv}/withdraw", {"reason": "It was never a venture."}))
    refused = correct(g.o, g.jv, "As the agreement states.", operational_control=True)
    assert refused.status_code == 409
    said = " ".join(ets(g.o, run)["blockers"])
    assert UNKNOWN in said and "/correct" not in said
    assert f"POST /calculate/run with reporting_period_id={g.fy25} and gwp_set=AR6" in said
    done = ets(g.o, g.compute()[1])
    assert done["report_ready"] is True, done["blockers"]
    assert done["direct_emissions_tco2e"] == 2.747


def test_the_remedy_over_a_frozen_period_is_another_period(api):  # noqa: F811
    """A frozen period takes no new run (400), so the call that would compute one in it is not
    named; and a later run is offered only once it knows who operates the plant."""
    g, run = held(api, "Filed", operational_control=None, equity_share_pct=40)
    still = g.compute()[1]
    [said] = ets(g.o, run)["blockers"]
    assert f"#{still}" not in said and f"reporting_period_id={g.fy25}" in said
    g.o.ok(correct(g.o, g.jv, "The group appoints the site manager.", operational_control=True))
    known = g.compute()[1]
    [said] = [b for b in ets(g.o, run)["blockers"] if UNKNOWN in b]
    assert f"Run #{known} is a sound, current" in said and f"run_id={known}" in said
    # Filed, and corrected again since, so that no run on file answers it.
    g.o.ok(g.o.post(f"/reporting_periods/{g.fy25}/freeze"))
    g.o.ok(correct(g.o, g.jv, "The partner took over on review.", operational_control=False))
    [said] = [b for b in ets(g.o, run)["blockers"] if UNKNOWN in b]
    assert f"period {g.fy25}, which is frozen" in said and "POST /reporting_periods" in said
    assert f"reporting_period_id={g.fy25}" not in said


def test_the_groups_other_reports_stand_beside_it(api):  # noqa: F811
    """One run, consolidated under equity share, carries both. The report used to ask for the
    whole organisation to be switched to operational control, which refused every other one."""
    g, run = held(api, "Beside", operational_control=True)
    g.retire(run)
    n = g.o.report("neutrality", run_id=run)
    assert n["disclosure_ready"] is True, n["blockers"]
    assert n["gross_tco2e"] == pytest.approx(OWN + 0.4 * PLANT)
    assert ets(g.o, run)["report_ready"] is True
    assert EDITED not in json.dumps(g.o.report("gri", run_id=run))


def test_direct_emissions_that_point_at_no_entity_of_the_organisation(api):  # noqa: F811
    """Nobody can say who operates it, and there is no entity to correct."""
    g = Group(api, "Dangling", operational_control=True)
    with api.Session() as db:
        db.query(ActivityRecord).filter_by(entity_id=g.jv).update({"entity_id": 999_999})
        db.commit()
    _, run = g.compute()
    r = ets(g.o, run)
    [said] = r["blockers"]
    assert r["direct_emissions_tco2e"] is None and UNKNOWN in said
    assert "POST /activities/entity" in said and "/correct" not in said, said
    g.o.ok(g.o.post("/activities/entity", entity_id=g.jv, source_file="jv.csv"))
    _, again = g.compute()
    assert ets(g.o, again)["direct_emissions_tco2e"] == 2.747


def test_a_line_that_does_not_say_whose_it_is_leaves_the_figure_unknown(api):  # noqa: F811
    """A detail that cannot be read, on a run that froze entities: read as weighted nothing, it
    would publish the consolidated 1.758 t as an operator's figure."""
    g = Group(api, "Unread", operational_control=True)
    with api.Session() as db:
        line = db.query(EmissionLineItem).filter_by(run_id=g.current, scope="1").first()
        line.details = "{"
        db.commit()
    r = ets(g.o, g.current)
    assert r["direct_emissions_tco2e"] is None
    assert "1 Scope 1 line(s) of the run do not say" in " ".join(r["blockers"])


def test_a_line_of_an_entity_the_run_froze_nothing_about_is_not_the_groups_own(api):  # noqa: F811
    """No fact says who operates it. Asked with no entity, the weight rule answers for the
    reporting organisation itself, at 100%."""
    g = Group(api, "Lost row", operational_control=False)
    g.o.ok(g.o.post("/entities", name="Other", accounting_category="associate",
                    equity_share_pct=40))
    _, run = g.compute()
    with api.Session() as db:
        db.query(RunEntityBoundary).filter_by(run_id=run, entity_key=f"e:{g.jv}").delete()
        db.commit()
    r = ets(g.o, run)
    assert r["direct_emissions_tco2e"] is None and UNKNOWN in " ".join(r["blockers"])


def test_an_entity_with_no_direct_emissions_asks_nothing(api):  # noqa: F811
    """A venture that only buys electricity has no Scope 1 for anybody to report. Its market
    line is a second view of the same purchase and is no direct emission either."""
    g = Group(api, "Buyer", operational_control=True)
    office = g.o.ok(g.o.post("/entities", name="Office", accounting_category="associate",
                             equity_share_pct=40))["id"]
    g.o.upload([("2025-02-15", "electricity", "", "office", 9000, "kWh", "GB")], "office.csv")
    g.o.ok(g.o.post("/activities/entity", entity_id=office, source_file="office.csv"))
    _, run = g.compute()
    r = ets(g.o, run)
    assert r["report_ready"] is True, r["blockers"]
    assert r["direct_emissions_tco2e"] == 2.747
    assert [row["entity"] for row in r["direct_emissions_by_entity"]] == ["Buyer", "JV"]


def test_only_the_location_line_of_a_scope_1_activity_is_counted(api):  # noqa: F811
    """The engine writes no market line for Scope 1. One that is there is the same fuel."""
    g = Group(api, "Twin", operational_control=True)
    with api.Session() as db:
        for line in db.query(EmissionLineItem).filter_by(run_id=g.current, scope="1").all():
            db.add(EmissionLineItem(run_id=line.run_id, activity_id=line.activity_id, scope="1",
                                    method="market", co2e=line.co2e, details=line.details))
        db.commit()
    assert ets(g.o, g.current)["direct_emissions_tco2e"] == 2.747


def test_biogenic_co2_and_removals_stay_out(api):  # noqa: F811
    """By hand, 1,000 kg of chips at the plant: 1,000 x 0.0125 = 12.5 kg of CH4 and N2O are
    direct emissions, whole: 2,747.4 + 12.5 = 2,759.9 kg. Their 1,500 kg of biogenic CO2 is
    reported separately, and 500 kg captured at the plant is a removal, never netted."""
    api.load_factors("category,subcategory,unit,value,geography,year,gwp_set,kg_co2_biogenic\n"
                     "bioenergy,chips,kg,0.0125,GB,2025,AR6,1.5\n")
    g = Group(api, "Chips", operational_control=True)
    g.o.upload([("2025-04-01", "bioenergy", "chips", "boiler", 1000, "kg", "GB")], "chips.csv")
    g.o.ok(g.o.post("/activities/entity", entity_id=g.jv, source_file="chips.csv"))
    g.o.ok(g.o.post("/removals", removal_category="technological", method="daccs", scope="1",
                    quantity_tco2e=0.5, quantification_method="metered", entity_id=g.jv,
                    monitoring_method="Metered at the well", expected_durability_years=1000,
                    reporting_period_id=g.fy25))
    _, run = g.compute()
    with api.Session() as db:
        row = db.get(CalculationRun, run)
        assert (row.total_biogenic_co2e, row.total_removals_co2e) == (600.0, 200.0)   # at 40%
    r = ets(g.o, run)
    assert r["direct_emissions_tco2e"] == 2.76
    assert sum(x["counted_tco2e"] for x in r["direct_emissions_by_entity"]) == pytest.approx(
        2.7599)
    reproduced(r)


def test_a_small_figure_is_reproduced_with_its_rounding(api):  # noqa: F811
    """123.456 kg is stated as 0.123 t. The terms add up to 0.123456, so the rounding is one of
    them; without it the report said its own working did not explain its figure."""
    o = api.org("Small")
    o.consolidate("equity_share", EQUITY)
    period = o.period()
    jv = declared(o, operational_control=True)
    o.upload([("2025-02-15", "gas", "", "JV", 123.456 / GAS_KG_PER_KWH, "kWh", "GB")], "jv.csv")
    o.ok(o.post("/activities/entity", entity_id=jv))
    r = ets(o, o.run(period))
    assert r["direct_emissions_tco2e"] == 0.123
    assert r["run_consolidated_scope1_tco2e"] == round(0.4 * 0.123456, 6)
    assert [t["label"] for t in r["derivations"]["figures"][0]["terms"]][-1] == (
        "rounding to 3 decimals")
    reproduced(r)


# --- a run that weighted nothing ----------------------------------------------------------

@pytest.mark.parametrize("rows", [
    [],
    [("gas", "", 6000, "kWh")],
    # Sums that differ in the last bit with the order they are added in.
    [("gas", "", q, "kWh") for q in (0.1, 0.2, 0.3, 1e6 / 3, 7e-5, 12_345.678)],
    [("gas", "", 6000, "kWh"), ("electricity", "", 9000, "kWh")],
])
def test_a_run_with_no_entity_states_the_figure_it_always_did(api, rows):  # noqa: F811
    """The figure is the run's Scope 1 as it was read before, to the last bit."""
    o = api.org("Plain")
    period = o.period()
    o.upload([("2025-02-15", c, sub, f"line {i}", q, u, "GB")
              for i, (c, sub, q, u) in enumerate(rows + [("waste", "landfill_msw", 5, "kg")])],
             "own.csv")
    run = o.run(period)
    s = o.ok(o.get("/results/summary", run_id=run))
    scope1 = next((x["co2e"] for x in s["by_scope"] if x["scope"] == "1"), 0.0)
    r = ets(o, run)
    assert repr(r["direct_emissions_tco2e"]) == repr(round(scope1 / 1000.0, 3))
    assert (r["direct_emissions_by_entity"], r["run_consolidated_scope1_tco2e"],
            r["derivations"]) == (None, None, None)
    assert UNKNOWN not in " ".join(r["blockers"])


def test_a_run_older_than_the_boundary_states_the_figure_it_always_did(api):  # noqa: F811
    """It froze no entity and no share: its lines were counted whole."""
    g = Group(api, "Old")
    with api.Session() as db:
        db.query(RunEntityBoundary).filter_by(run_id=g.current).delete()
        db.get(CalculationRun, g.current).boundary_version = None
        for line in db.query(EmissionLineItem).filter_by(run_id=g.current):
            d = parse_detail(line.details)
            d.pop("consolidation", None)
            line.details = json.dumps(d)
        db.commit()
    s = g.o.ok(g.o.get("/results/summary", run_id=g.current))
    scope1 = next(x["co2e"] for x in s["by_scope"] if x["scope"] == "1")
    r = ets(g.o, g.current)
    assert r["direct_emissions_tco2e"] == round(scope1 / 1000.0, 3)
    assert UNKNOWN not in " ".join(r["blockers"])


# --- the documents and the checklist ------------------------------------------------------

def _documents(g, run):
    from pypdf import PdfReader
    params = {"run_id": run, "scheme": "EU ETS", "verified": True}
    csv, pdf = (g.o.get("/export/ets_mrv", format=f, **params) for f in ("csv", "pdf"))
    assert (csv.status_code, pdf.status_code) == (200, 200), csv.text[:500]
    text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.content)).pages)
    check = g.o.ok(g.o.get("/compliance/ets_mrv", **params))
    [field] = [x["status"] for x in check["requirements"] if x["ref"] == "MRR Art. 24"]
    return csv.text, " ".join(text.split()), field


def test_the_documents_show_the_working_and_an_unknown_figure_as_not_stated(api):  # noqa: F811
    g, run = held(api, "Paper", operational_control=True)
    csv, pdf, field = _documents(g, run)
    assert "direct_emissions_tco2e,direct_emissions_tco2e,2.747\n" in csv
    assert "direct_emissions_by_entity[1],counted_tco2e,1.64844" in csv
    assert "Direct emissions = 2.747 tCO2e" in pdf and "JV, operated by the organisation" in pdf
    assert "Consolidated Scope 1 of the run = 1.758336 tCO2e" in pdf
    assert field == "present"

    g.o.ok(correct(g.o, g.jv, "Never stated.", operational_control=None))
    csv, pdf, field = _documents(g, g.compute()[1])
    assert "direct_emissions_tco2e,direct_emissions_tco2e,\n" in csv
    assert "Direct emissions = not stated" in pdf and "who operates JV is not asserted" in pdf
    assert field == "missing"

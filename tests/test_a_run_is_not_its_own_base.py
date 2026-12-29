"""A run is no base for itself, and a net reduction that is not known is not "no reduction".

Measured on 7eb19cd4, over two years of gas:

* GRI 305-5 and EcoVadis given the reporting run as its own base: a change of 0.0, "flat",
  and ready. ISO 14064-2, SECR and ESRS E1 refused it.
* ISO 14064-2 with no leakage, or a negative one: both nets null, and beside them
  `is_reduction_location_based: false`, which the PDF printed as "No".

By hand, gas at 0.18316 kg/kWh: 15,000 kWh = 2.7474 t, 10,000 kWh = 1.8316 t, a fall of
0.9158 t. Less a leakage of 0.5 t it is 0.4158 t, and less one of 1 t it is -0.0842 t.
"""
import csv
import io
import re

import pytest

from app.services.sbti import assess_ambition
from tests.claims_util import api, claims_template  # noqa: F401  (fixtures)
from tests.refusal_cases_util import compute
from tests.report_gates_util import seeded  # noqa: F401  (fixture)
from tests.test_a_sale_is_not_a_cut import (
    BIG, FALL, JUSTIFIED, PCT, SMALL, STALE, YEAR, _export, comparative, ecovadis, gri, iso,
    _set, no_evidence, withheld)
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import EDITED, Years
from tests.test_exports_agree_with_reports import _pdf_text
from tests.test_residual_mix_yoy import MARKET_REASON, _grid_to_residual

SAME = "are the same run"
BASES = ("location", "market")


def years(live, **plant):  # noqa: F811
    y = Years(live, plant_in=(2024,), **plant)
    return y, y.run(2024), y.run(2025)


# --- one run given twice --------------------------------------------------------------------

def test_a_run_is_no_base_for_itself(live):  # noqa: F811
    y, base, run = years(live)
    for ask in (gri, ecovadis, iso):
        body, *_ = asked = ask(y.o, run, run)
        withheld(asked, "same_run", SAME)
        assert len([b for b in body["blockers"] if SAME in b]) == 1, body["blockers"]
        assert not body.get("disclosure_ready", body.get("assessment_ready"))
    _, g, _ = gri(y.o, run, run)
    assert {g[f"{r}_total_{k}_based_tco2e"] for r in ("base", "reporting") for k in BASES} == {
        SMALL}
    assert (g["status"], g["market_based_status"]) == ("cannot_determine",) * 2
    e, t, _ = ecovadis(y.o, run, run)
    assert (t["baseline_tco2e"], t["current_tco2e"]) == (SMALL, SMALL)
    no_evidence(e)


@pytest.mark.parametrize("key, ask, change", [
    ("gri", gri, (FALL, FALL)), ("ecovadis", ecovadis, (-FALL, PCT, "reduction"))])
def test_the_remedy_it_prints_states_the_change(live, key, ask, change):  # noqa: F811
    y, base, run = years(live)
    said = [b for b in ask(y.o, run, run)[0]["blockers"] if SAME in b]
    assert len(said) == 1, said
    name = re.search(r"Pass the run of an earlier period as (\w+), or leave it out", said[0])[1]
    params = {"run_id": run, **(YEAR if key == "gri" else {})}
    body = y.o.report(key, **params, **{name: base})
    block = body["gri_305_5_reductions" if key == "gri" else "trend_vs_baseline"]
    assert body["blockers"] == [] and block["reason_code"] is None
    assert tuple(block[k] for k in (
        ("reduction_location_based_tco2e", "reduction_market_based_tco2e") if key == "gri"
        else ("change_tco2e", "change_pct", "direction"))) == change
    assert y.o.report(key, **params)["blockers"] == []


def test_a_run_behind_its_data_is_refused_as_its_own_base_first(live):  # noqa: F811
    """What else is wrong with the run the report says of it once, and not again as the base."""
    y, _, run = years(live)
    y.late_bill()
    for ask in (gri, ecovadis):
        body, *_ = asked = ask(y.o, run, run)
        withheld(asked, "same_run", SAME)
        assert len([b for b in body["blockers"] if STALE in b]) == 1, body["blockers"]


@pytest.mark.parametrize("fault", ["", "PARTIAL", "cannot carry the project reduction", STALE])
def test_a_project_against_itself_is_refused_for_that_alone(live, fault):  # noqa: F811
    """A fault of the one run was printed twice, as the baseline's and as the project's, and
    neither would be left once another run took the baseline's place."""
    y, base, run = years(live)
    if fault == "PARTIAL":
        y.o.upload([("2025-03-15", "mystery", "", "odd", 10, "kWh", "GB")], "odd.csv")
    elif fault.startswith("cannot"):
        y.late_bill()
        y.correct(effective_to="2024-12-31")
    run = y.run(2025) if fault else run
    if fault == STALE:
        y.late_bill()
    r, q, change = asked = iso(y.o, run, run)
    withheld(asked, "same_run", SAME)
    assert r["blockers"] == [q["reason"]] == [q["market_based_reason"]]
    names = re.search(r"Pass the run of the scenario without the project as (\w+), and the run "
                      r"of the one with it as (\w+)$", q["reason"])
    assert names, q["reason"]
    r = y.o.ok(y.o.post("/reports/iso_14064_2", JUSTIFIED, leakage_tco2e=0,
                        **dict(zip(names.groups(), (base, y.run(2025) if fault else run)))))
    if not fault:
        assert r["blockers"] == []
        assert r["quantification_tco2e"]["net_reduction_location_based"] == FALL
    elif fault != STALE:
        assert len([b for b in r["blockers"] if fault in b]) == 1, r["blockers"]


def test_the_exports_and_the_checklist_take_no_zero_from_it(live):  # noqa: F811
    y, _, run = years(live)
    for key, params, what, names in (
            ("gri", dict(run_id=run, base_run_id=run, **YEAR), "Reduction of GHG emissions",
             ("reduction_location_based_tco2e", "reduction_market_based_tco2e")),
            ("ecovadis", dict(run_id=run, baseline_run_id=run), "reduction vs baseline",
             ("change_tco2e", "change_pct", "direction"))):
        rows = {r[1].split(".")[-1]: r[-1] for r in csv.reader(io.StringIO(
            _export(y.o, key, "csv", **params).text)) if r}
        assert {n: rows[n] for n in names} == dict.fromkeys(names, ""), key
        assert rows["reason_code"] == "same_run"
        listed = y.o.ok(y.o.get(f"/compliance/{key}", **params))["requirements"]
        assert [r["status"] for r in listed if what in r["requirement"]] == ["missing"]


# --- a net that is not known ----------------------------------------------------------------

def project(o, base, run, **leakage):
    params = dict(baseline_run_id=base, project_run_id=run, **leakage)
    r = o.c.post("/reports/iso_14064_2", headers=o.h, json=JUSTIFIED, params=params)
    assert r.status_code == 200, r.text
    r = r.json()
    pdf = _pdf_text(_export(o, "iso_14064_2", "pdf", JUSTIFIED, **params))
    return r, r["quantification_tco2e"], pdf


@pytest.mark.parametrize("leakage, words", [
    ({}, "leakage_tco2e not quantified"),
    ({"leakage_tco2e": -0.5}, "leakage_tco2e is negative")])
def test_a_net_that_is_not_known_is_not_said_to_be_no_reduction(
        live, leakage, words):  # noqa: F811
    y, base, run = years(live)
    r, q, pdf = project(y.o, base, run, **leakage)
    assert not r["disclosure_ready"] and [b for b in r["blockers"] if words in b]
    for k in BASES:
        assert q[f"is_reduction_{k}_based"] is None, q
        assert q[f"net_reduction_{k}_based"] is None
        assert q[f"net_{k}_based_status"] == "cannot_determine"
        assert words in q[f"net_{k}_based_reason"]
        assert q[f"gross_reduction_{k}_based"] == FALL       # known, and still stated
        assert f"isreduction{k}basednotstated" in pdf
        assert f"netreduction{k}basednotstated" in pdf
        assert f"grossreduction{k}based0.9158" in pdf
    # Nothing withholds the gross figures, so its reason is empty rather than withheld.
    assert (q["status"], q["reason"], q["market_based_reason"]) == ("computed", None, None)
    assert "leakagenotstated" in pdf and "reasonnotstated" not in pdf


@pytest.mark.parametrize("leakage, net, reduction", [
    (0, FALL, True), (0.5, 0.4158, True), (1, -0.0842, False), (FALL, 0, False),
    # Published to six places. 0.0000001 t less than the fall left a net of 0.0 called a
    # reduction, and the least that is published is one.
    (0.9157999, 0, False), (0.915799, 0.000001, True)])
def test_a_net_that_is_known_is_answered(live, leakage, net, reduction):  # noqa: F811
    y, base, run = years(live)
    _, q, pdf = project(y.o, base, run, leakage_tco2e=leakage)
    for k in BASES:
        assert q[f"net_reduction_{k}_based"] == pytest.approx(net, abs=1e-9)
        assert q[f"is_reduction_{k}_based"] is reduction
        assert (q.get(f"net_{k}_based_status"), q.get(f"net_{k}_based_reason")) == (
            "computed", None)
        assert f"isreduction{k}based{'yes' if reduction else 'no'}" in pdf
    assert "notstated" not in pdf


@pytest.mark.parametrize("leakage", [{}, {"leakage_tco2e": 0}])
def test_each_basis_gives_its_own_reason(api, leakage):  # noqa: F811
    """A residual mix loaded between the two runs withholds the market-based figures alone."""
    o, base, run = _grid_to_residual(api, f"EachBasis{len(leakage)}", residual_in_fy25=True)
    _, q, pdf = project(o, base, run, **leakage)
    assert q["is_reduction_market_based"] is None
    assert "isreductionmarketbasednotstated" in pdf
    assert MARKET_REASON in q["net_market_based_reason"]
    if leakage:
        assert q["is_reduction_location_based"] is False      # 0.0 t: known, and none
        assert q["net_location_based_reason"] is None
    else:
        assert q["is_reduction_location_based"] is None
        assert MARKET_REASON not in q["net_location_based_reason"]
        assert "not quantified" in q["net_market_based_reason"]


def test_a_trend_of_nothing_is_no_reduction(live):  # noqa: F811
    """0.001 kWh less is 0.0000002 t. EcoVadis published a change of 0.0 as a "reduction", and
    "Measured reduction of 0.0%" as evidence. 1 kWh less is 0.000183 t, and is one."""
    y = Years(live, plant_in=(2024,))
    y.o.upload([("2025-03-15", "gas", "", "own", 4999.999, "kWh", "GB")], "most.csv")
    base, run = y.run(2024), y.run(2025)
    r, t, change = ecovadis(y.o, base, run)
    assert change == (0.0, 0.0, "flat") and "-0.0" not in str(change)
    actions = r["pillars"]["actions"]
    assert not [e for e in actions["evidence"] if "Measured reduction" in e]
    assert [g for g in actions["gaps"] if g.startswith("emissions are 0.0% vs baseline run")]
    y.o.upload([("2024-03-15", "gas", "", "own", 1, "kWh", "GB")], "one.csv")
    r, t, change = ecovadis(y.o, y.run(2024), run)
    assert change == (-0.000183, -0.01, "reduction")


@pytest.mark.parametrize("less, fall", [(1, "under 0.1%"), (7, "under 0.1%"), (8, "0.1%")])
def test_a_reduction_is_never_stated_as_none(live, less, fall):  # noqa: F811
    """1 of 15,000 kWh is 0.0067%, 7 are 0.0467% and 8 are 0.0533%. "Measured reduction of
    0.0%" was the evidence for the first two."""
    y = Years(live, plant_in=(2024,))
    y.o.upload([("2025-03-15", "gas", "", "own", 5000 - less, "kWh", "GB")], "most.csv")
    base, run = y.run(2024), y.run(2025)
    r, _, change = ecovadis(y.o, base, run)
    assert change[2] == "reduction"
    assert [e for e in r["pillars"]["actions"]["evidence"] if "eduction" in e] == [
        f"Measured reduction of {fall} vs baseline run #{base}"]


@pytest.mark.parametrize("kind, cut, eco, sbti", [
    ("near_term", 0.0003, "under 0.1%", "under 0.01%/yr linear is below the 4.2%/yr"),
    ("near_term", 0.0004, "under 0.1%", "0.01%/yr linear is below the 4.2%/yr"),
    ("near_term", 0.0, "0.0%", "0.00%/yr linear is below the 4.2%/yr"),
    ("near_term", 0.42, "42.0%", "5.25%/yr linear is at or above the 4.2%/yr"),
    ("long_term", 0.004, "0.4%", "an absolute reduction of under 1% is below 90%"),
    ("long_term", 0.0, "0.0%", "an absolute reduction of 0% is below 90%"),
    ("long_term", 0.95, "95.0%", "an absolute reduction of 95% is at or above 90%")])
def test_nor_is_one_a_target_sets(live, kind, cut, eco, sbti):  # noqa: F811
    """Over the eight years to 2032, 0.03% is 0.00375% a year and 0.04% is 0.005%. A target of
    none is still one of none."""
    y = Years(live, plant_in=(2024,))
    run = y.run(2024)
    target = y.o.ok(y.o.post("/targets", name="T", target_type=kind, base_run_id=run,
                             base_year=2024, target_year=2032, target_reduction_pct=cut,
                             ambition="1.5C"))["id"]
    [said] = y.o.report("ecovadis", run_id=run)["pillars"]["policies"]["evidence"]
    assert f"target 'T': {eco} reduction on scopes" in said
    criteria = y.o.report("sbti", target_id=target)["ambition_assessment"]["criteria"]
    about = [c["reason"] for c in criteria if c["id"] in ("ambition", "declared_ambition")]
    assert about and all(sbti in reason for reason in about), about


def test_nor_is_the_rate_of_a_target_whose_scopes_are_not_stated():
    [said] = [c["reason"] for c in assess_ambition(0.0003, 2024, 2032, None)["criteria"]
              if c["id"] == "ambition"]
    assert said.startswith("under 0.01%/yr is under every floor"), said


# --- a filed run, whose period is frozen ----------------------------------------------------

def filed(live):  # noqa: F811
    y, base, run = years(live)
    for p in y.p.values():
        y.o.ok(y.o.post(f"/reporting_periods/{p}/freeze"))
    return y, base, run


@pytest.mark.parametrize("later, words", [
    ("a bill of the year", STALE), ("a company held from the year on", EDITED),
    ("a company held from the year after", None), ("the plant sold the year after", None),
    ("a bill, and the run older than the fingerprint", None)])
def test_a_filed_change_is_withheld_only_where_the_report_refuses_the_run(
        live, later, words):  # noqa: F811
    """A frozen period takes no new run, so what is withheld over its run stays withheld. All
    four reports refused these runs before the change was withheld. They still state it over a
    filed run that nothing later touches, and over one too old to be compared with its data,
    which each of them warns of and does not refuse."""
    y, base, run = filed(live)
    asks = (gri, ecovadis, comparative,
            lambda *of: comparative(*of, report="esrs_e1"))
    stated = [ask(y.o, base, run)[2] for ask in asks]
    assert stated[:2] == [(FALL, FALL), (-FALL, PCT, "reduction")]
    if later.startswith("a bill"):
        y.late_bill()
        if words is None:
            _set(live, run, activities_fingerprint=None)
    elif later == "the plant sold the year after":
        y.correct(effective_to="2026-03-31")
    else:
        y.declare("Later", effective_from=(
            "2025-01-01" if later == "a company held from the year on" else "2026-01-01"))
    for ask, before in zip(asks, stated):
        body, *_ = asked = ask(y.o, base, run)
        if words:
            withheld(asked, "reporting_run_not_current", words)
            assert len([b for b in body["blockers"] if words in b]) == 1, body["blockers"]
        else:
            assert asked[2] == before and asked[1]["reason_code"] is None
            assert not [b for b in body["blockers"] if STALE in b or EDITED in b]


def test_a_filed_year_computed_again_in_another_period_states_its_change(live):  # noqa: F811
    """What the refusal says to do: another period over the same dates, and its run. The bill
    is 10 kWh = 0.0018316 t."""
    y, base, run = filed(live)
    y.late_bill()
    [text] = [b for b in gri(y.o, base, run)[0]["blockers"] if STALE in b]
    again = y.o.period("FY25 restated", "2025-01-01", "2025-12-31")
    y.o.screen(again)
    now = compute(y.o, text, reporting_period_id=again)
    assert gri(y.o, base, now)[2] == (0.913968, 0.913968)
    assert ecovadis(y.o, base, now)[2][0] == -0.913968
    figures = comparative(y.o, base, now)[1]["figures"]
    assert figures["total_location_based_tco2e"]["change"] == pytest.approx(-0.913968, abs=1e-6)
    assert gri(y.o, base, now)[1]["base_total_location_based_tco2e"] == BIG

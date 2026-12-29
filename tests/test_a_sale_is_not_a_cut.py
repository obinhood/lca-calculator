"""The change between two runs that cannot be compared is withheld, and each run's total stated.

Measured on 59c95f48: a plant sold on the last day of 2024 burnt 5,000 of that year's 15,000
kWh of gas. GRI 305-5 and ISO 14064-2 printed the difference as a reduction
(`is_reduction_location_based: true`), and EcoVadis counted "Measured reduction of 33.3%"
among its evidence, each beside the blocker saying that it is none. SECR and ESRS E1 already
withheld it.

By hand, gas at 0.18316 kg/kWh: 15,000 kWh = 2,747.4 kg, 10,000 kWh = 1,831.6 kg. The
difference is 915.8 kg = 0.9158 t, and 915.8 / 2,747.4 = 33.33%.
"""
import csv
import io
import re

import pytest

from app.models import CalculationRun
from app.services.boundary import base_year_recalculation
from tests.claims_util import api, claims_template  # noqa: F401  (fixtures)
from tests.refusal_cases_util import names_only_routes
from tests.report_gates_util import seeded  # noqa: F401  (fixture)
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import EDITED, MOVED, Years, found
from tests.test_exports_agree_with_reports import _pdf_text
from tests.test_residual_mix_yoy import MARKET_REASON, _grid_to_residual

BIG, SMALL, FALL, PCT = 2.7474, 1.8316, 0.9158, -33.33
JUSTIFIED = {"baseline_justification": "The boilers as they ran before the project began."}
YEAR = dict(intensity_denominator=1, intensity_denominator_period_days=365)
STALE = "STALE"
RIGHT = "If the days stated for them are right, computing either run again does not change that"
ISO = ("gross_reduction_location_based", "gross_reduction_market_based",
       "net_reduction_location_based", "net_reduction_market_based",
       "is_reduction_location_based", "is_reduction_market_based")


def gri(o, base, run):
    r = o.report("gri", run_id=run, base_run_id=base, **YEAR)
    b = r["gri_305_5_reductions"]
    return r, b, (b["reduction_location_based_tco2e"], b["reduction_market_based_tco2e"])


def iso(o, base, run):
    r = o.ok(o.post("/reports/iso_14064_2", JUSTIFIED, baseline_run_id=base,
                    project_run_id=run, leakage_tco2e=0))
    b = r["quantification_tco2e"]
    return r, b, tuple(b[k] for k in ISO)


def ecovadis(o, base, run):
    r = o.report("ecovadis", run_id=run, baseline_run_id=base)
    b = r["trend_vs_baseline"]
    return r, b, (b["change_tco2e"], b["change_pct"], b["direction"])


def comparative(o, base, run, report="secr"):
    r = o.report(report, run_id=run, comparative_run_id=base, **(YEAR if report == "secr" else {}))
    b = found(r, "comparative_run")
    return r, b, tuple(f[k] for f in b["figures"].values() for k in ("change", "change_pct"))


def withheld(asked, code, words):
    """Every figure of the change is null, and the reason says why."""
    _, block, change = asked
    assert set(change) == {None}, change
    assert block["reason_code"] == code, block["reason_code"]
    assert words in block["reason"], block["reason"]


def no_evidence(eco):
    actions = eco["pillars"]["actions"]
    assert not [e for e in actions["evidence"] if "eduction" in e], actions["evidence"]
    assert [g for g in actions["gaps"] if "cannot be determined" in g]
    assert not [g for g in actions["gaps"] if "no reduction demonstrated" in g]


def test_a_sale_is_stated_as_no_reduction(live):  # noqa: F811
    y = Years(live, plant_in=(2024,), effective_to="2024-12-31")
    base, run = y.run(2024), y.run(2025)
    for ask in (gri, iso, ecovadis, comparative):
        withheld(ask(y.o, base, run), "ownership_changed", MOVED)
    g, b, _ = gri(y.o, base, run)
    assert b["status"] == b["market_based_status"] == "cannot_determine"
    assert MOVED in b["market_based_reason"]
    assert {b[f"base_total_{k}_based_tco2e"] for k in ("location", "market")} == {BIG}
    assert {b[f"reporting_total_{k}_based_tco2e"] for k in ("location", "market")} == {SMALL}
    i, b, _ = iso(y.o, base, run)
    assert (b["baseline_scenario_location_based"], b["project_scenario_location_based"]) == (
        BIG, SMALL)
    e, b, _ = ecovadis(y.o, base, run)
    assert (b["baseline_tco2e"], b["current_tco2e"]) == (BIG, SMALL)
    no_evidence(e)
    assert not (g["disclosure_ready"] or i["disclosure_ready"] or e["assessment_ready"])


def test_a_plant_that_ran_less_is_still_a_reduction(live):  # noqa: F811
    """The control: the same kilowatt hours, and the plant held throughout."""
    y = Years(live, plant_in=(2024,))
    base, run = y.run(2024), y.run(2025)
    _, b, change = gri(y.o, base, run)
    assert change == (FALL, FALL) and (b["status"], b["reason_code"]) == ("computed", None)
    assert iso(y.o, base, run)[2] == (FALL,) * 4 + (True, True)
    e, b, change = ecovadis(y.o, base, run)
    assert change == (-FALL, PCT, "reduction") and b["reason"] is None
    assert f"Measured reduction of 33.3% vs baseline run #{base}" in (
        e["pillars"]["actions"]["evidence"])


def _set(live, run, **values):  # noqa: F811
    with live.Session() as db:
        db.query(CalculationRun).filter_by(id=run).update(values)
        db.commit()


def _vintage(y):
    base, run = y.run(2024), y.run(2025)
    _set(y.api, base, gwp_set="AR5")
    return base, run


def _quarter(y):
    y.p[2025] = y.o.period("Q1-25", "2025-01-01", "2025-03-31")
    y.o.screen(y.p[2025])
    return y.run(2024), y.run(2025)


def _unsound(y):
    base, run = y.run(2024), y.run(2025)
    _set(y.api, base, status="partial")
    return base, run


def _stale(y):
    base, run = y.run(2024), y.run(2025)
    y.o.upload([("2024-01-15", "gas", "", "late", 10, "kWh", "GB")], "late.csv")
    return base, run


def _edited(y):
    base = y.run(2024)
    y.correct(equity_share_pct=90)
    return base, y.run(2025)


@pytest.mark.parametrize("make, words, frozen", [
    (_vintage, "GWP", True), (_quarter, "elapsed time", True), (_unsound, "partial", True),
    # Not asked of a project's two scenarios, which are frozen: ISO 14064-2 still states it.
    (_stale, STALE, False), (_edited, EDITED, None)])
def test_every_refusal_withholds_the_change(live, make, words, frozen):  # noqa: F811
    y = Years(live, plant_in=(2024,))
    base, run = make(y)
    for ask in (gri, ecovadis):
        withheld(ask(y.o, base, run), "not_comparable", words)
        assert not set(ask(y.o, base, run)[2]) - {None}
    no_evidence(ecovadis(y.o, base, run)[0])
    if frozen:
        withheld(iso(y.o, base, run), "not_comparable", words)
    elif frozen is False:
        assert iso(y.o, base, run)[2] == (FALL,) * 4 + (True, True)


def test_a_residual_mix_change_withholds_the_market_based_figure_alone(api):  # noqa: F811
    o, base, run = _grid_to_residual(api, "MarketOnly", residual_in_fy25=True)
    g = o.get("/reports/gri", run_id=run, base_run_id=base, **YEAR)["gri_305_5_reductions"]
    r = o.c.post("/reports/iso_14064_2", headers=o.h, json=JUSTIFIED, params={
        "baseline_run_id": base, "project_run_id": run, "leakage_tco2e": 0})
    q = r.json()["quantification_tco2e"]
    assert (g["reduction_location_based_tco2e"], g["reduction_market_based_tco2e"]) == (0.0, None)
    assert tuple(q[k] for k in ISO) == (0.0, None, 0.0, None, False, None)
    for b in (g, q):
        assert (b["status"], b["market_based_status"]) == ("computed", "cannot_determine")
        assert b["reason_code"] == "market_based_not_comparable"
        assert MARKET_REASON in b["reason"]
    t = o.get("/reports/ecovadis", run_id=run, baseline_run_id=base)["trend_vs_baseline"]
    assert (t["change_tco2e"], t["reason_code"]) == (0.0, None)


# --- the run the report is over -----------------------------------------------------------

def test_a_change_to_a_run_its_data_has_left_behind_is_withheld_until_it_is_computed_again(
        live):  # noqa: F811
    """10 kWh loaded after the 2025 run: 15,010 kWh is 1.8316 kg more than 2024, where the
    change was stated as 0.0 and EcoVadis called it flat."""
    y = Years(live, plant_in=(2024, 2025))
    base, run = y.run(2024), y.run(2025)
    y.late_bill()
    asks = (gri, ecovadis, comparative,
            lambda o, a, b: comparative(o, a, b, "esrs_e1"))
    for ask in asks:
        body, block, _ = asked = ask(y.o, base, run)
        withheld(asked, "reporting_run_not_current", STALE)
        # Refused once, by the report itself: the change repeats no blocker.
        assert len([b for b in body["blockers"] if STALE in b]) == 1, body["blockers"]
    no_evidence(ecovadis(y.o, base, run)[0])
    # Both of a project's scenarios are frozen.
    assert iso(y.o, base, run)[2] == (0.0,) * 4 + (False, False)

    now = y.run(2025)                                # what the blocker says to do
    assert gri(y.o, base, now)[2] == (-0.001832, -0.001832)
    assert ecovadis(y.o, base, now)[2] == (0.001832, 0.07, "increase")
    figures = comparative(y.o, base, now)[1]["figures"]
    assert figures["total_location_based_tco2e"]["change"] == pytest.approx(0.001832)


def test_a_boundary_edited_since_the_reporting_run_withholds_the_change(live):  # noqa: F811
    """A company held from 2025 on is no part of 2024: only the reporting run is behind."""
    y = Years(live, plant_in=(2024,))
    base, run = y.run(2024), y.run(2025)
    y.declare("Newly told of", effective_from="2025-01-01")
    for ask in (gri, ecovadis, comparative):
        body, *_ = asked = ask(y.o, base, run)
        withheld(asked, "reporting_run_not_current", EDITED)
        assert len([b for b in body["blockers"] if EDITED in b]) == 1, body["blockers"]
    # Computed again, the company counted nothing in either year and moves no figure.
    assert gri(y.o, base, y.run(2025))[2] == (FALL, FALL)


# --- what a project reduction may rest on ----------------------------------------------------

def test_a_project_is_no_reduction_against_itself(live):  # noqa: F811
    y = Years(live, plant_in=(2024,))
    run = y.run(2024)
    withheld(iso(y.o, run, run), "same_run", "cannot be its own baseline")


def test_a_scenario_that_counted_a_company_outside_its_days_carries_no_reduction(
        live):  # noqa: F811
    """The plant's 2024 rows were counted although it was bought in 2026."""
    y = Years(live, plant_in=(2024,), effective_from="2026-06-01")
    withheld(iso(y.o, y.run(2024), y.run(2025)), "not_comparable",
             "cannot carry the project reduction")


def test_a_day_typed_wrong_is_cleared_by_what_the_reason_says(live):  # noqa: F811
    """The plant burnt 5,000 kWh in each year, and is told to have left at the end of the first.
    "Computing either run again does not change that", said all of them, and it did once the day
    was corrected, as the refusal of the run beside it said to do."""
    y = Years(live, plant_in=(2024, 2025), effective_to="2024-12-31")
    base, run = y.run(2024), y.run(2025)
    asks = (gri, iso, ecovadis, comparative, lambda *of: comparative(*of, report="esrs_e1"))
    said = [ask(y.o, base, run)[1]["reason"] for ask in asks]

    def moved(base, run):
        """What the SBTi report says of a target set on the one and tracked to the other."""
        target = y.o.ok(y.o.post(
            "/targets", name="T", target_type="near_term", base_run_id=base, base_year=2024,
            target_year=2032, target_reduction_pct=0.42, ambition="1.5C"))["id"]
        return [b for b in y.o.report("sbti", target_id=target, current_run_id=run,
                                      current_year=2025)["blockers"] if MOVED in b]
    said += moved(base, run) + [y.ask(base_year_recalculation, base, run)]
    assert len(said) == 7
    assert "and re-base the target on the new base run" in said[-1]
    for text in said:
        names_only_routes(text)
        assert text.count(RIGHT) == 1
        assert "either run again does not" not in text.replace(RIGHT, "")
        found_ = re.findall(r"If they are wrong, .*?(?=;|$)", text.replace("; null", ", null"))
        assert len(found_) == 1, text
        wrong = found_[0]
        assert f"POST /entities/{y.plant}/correct" in wrong
        assert [int(i) for i in re.findall(r"reporting_period_id=(\d+)", wrong)] == [
            y.p[2024], y.p[2025]]
    y.correct(effective_to=None)
    again = [y.o.ok(y.o.post("/calculate/run", **dict(re.findall(r"(\w+)=([\w.-]+)", call))))[
        "run"]["id"] for call in re.findall(r"POST /calculate/run with ([^)]*)\)", wrong)]
    for ask in asks:
        _, block, change = ask(y.o, *again)
        assert block["reason_code"] is None and change[0] == 0.0, block
    assert moved(*again) == []


@pytest.mark.parametrize("facts, code", [
    (dict(effective_to="2024-12-31"), "ownership_changed"),       # 2025 counted it, outside
    (dict(effective_to="2025-01-31"), "ownership_changed"),       # or on days not its own
    (dict(effective_from="2025-01-01"), "not_comparable"),        # 2024 did, the base
    (dict(effective_from="2024-12-01", effective_to="2025-01-31"), "not_comparable")])
def test_the_four_reports_give_one_code_for_one_pair(live, facts, code):  # noqa: F811
    """A base that counted a company outside its days is refused for that; the year reported
    on is refused by its own report. ISO 14064-2 gave the first code for both."""
    y = Years(live, plant_in=(2024, 2025), **facts)
    base, run = y.run(2024), y.run(2025)
    codes = {k: ask(y.o, base, run)[1]["reason_code"]
             for k, ask in (("gri", gri), ("iso", iso), ("ecovadis", ecovadis))}
    for k in ("secr", "esrs_e1"):
        codes[k] = found(y.o.report(k, run_id=run, comparative_run_id=base),
                         "comparative_run")["reason_code"]
    assert codes == dict.fromkeys(codes, code)


# --- what is made of the reports ------------------------------------------------------------

def _export(o, key, fmt, body=None, **params):
    send = o.c.post if body else o.c.get
    r = send(f"/export/{key}", headers=o.h, params={**params, "format": fmt},
             **({"json": body} if body else {}))
    assert r.status_code == 200, r.text[:300]
    return r


def test_the_exports_leave_a_withheld_change_blank_and_say_why(live):  # noqa: F811
    y = Years(live, plant_in=(2024,), effective_to="2024-12-31")
    base, run = y.run(2024), y.run(2025)
    for key, body, params, names in (
            ("gri", None, dict(run_id=run, base_run_id=base, **YEAR),
             ("reduction_location_based_tco2e", "reduction_market_based_tco2e")),
            ("iso_14064_2", JUSTIFIED, dict(baseline_run_id=base, project_run_id=run,
                                            leakage_tco2e=0), ISO),
            ("ecovadis", None, dict(run_id=run, baseline_run_id=base),
             ("change_tco2e", "change_pct", "direction"))):
        rows = {r[1].split(".")[-1]: r[-1] for r in csv.reader(io.StringIO(
            _export(y.o, key, "csv", body, **params).text)) if r}
        assert {n: rows[n] for n in names} == dict.fromkeys(names, ""), key
        assert rows["reason_code"] == "ownership_changed" and MOVED in rows["reason"]
        pdf = _pdf_text(_export(y.o, key, "pdf", body, **params))
        assert "0.9158" not in pdf and "33.3%" not in pdf
        for n in names:
            label = n.replace("_", "")
            assert f"{label}none" not in pdf and f"{label}0" not in pdf
            # Of the three, the PDF prints the block of ISO 14064-2 alone.
            assert (f"{label}notstated" in pdf) is (key == "iso_14064_2"), (key, n)


@pytest.mark.parametrize("sold", [True, False])
def test_the_checklist_does_not_tick_a_reduction_that_is_withheld(live, sold):  # noqa: F811
    y = Years(live, plant_in=(2024,), **(dict(effective_to="2024-12-31") if sold else {}))
    base, run = y.run(2024), y.run(2025)
    for key, params, what in (
            ("gri", dict(run_id=run, base_run_id=base, **YEAR), "Reduction of GHG emissions"),
            ("ecovadis", dict(run_id=run, baseline_run_id=base), "reduction vs baseline")):
        r = y.o.c.get(f"/compliance/{key}", headers=y.o.h, params=params)
        assert r.status_code == 200, r.text
        [row] = [x for x in r.json()["requirements"]
                 if what in x["requirement"]]
        assert row["status"] == ("missing" if sold else "present"), row

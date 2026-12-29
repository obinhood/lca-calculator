"""The run a change is measured from is a total of the boundary declared NOW.

A comparison asked its first run whether the two froze one boundary, which is silent when
both froze the same one, since corrected, and when the entity corrected is no part of the
later year. SECR and ESRS E1 stated a plant's year before at 100% (2,747.4 kg), ready, after
its share was corrected to 40% (2,197.92 kg).

By hand, gas at 0.18316 kg/kWh: 10,000 kWh = 1,831.6 kg, 15,000 kWh = 2,747.4 kg, and
12,000 kWh (40% of the plant's 5,000) = 2,197.92 kg.
"""
import pytest

from tests.refusal_cases_util import names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import EDITED, MOVED, NO_DAY, PART, Years, found

SOLD = dict(effective_to="2024-12-31")


def comparative(y, report, run, prior):
    """(the comparative block, the report's blockers that are about the run compared with)"""
    body = y.o.report(report, run_id=run, comparative_run_id=prior)
    return found(body, "comparative_run"), [b for b in body["blockers"] if f"#{prior}" in b]


@pytest.mark.parametrize("report", ["secr", "esrs_e1"])
@pytest.mark.parametrize("approach, facts, corrected, now_kg", [
    ("equity_share", SOLD, dict(equity_share_pct=40), 2197.92),     # its share was wrong
    ("operational_control", {}, dict(effective_to="2023-12-31"), None),     # or its days
    ("operational_control", dict(operational_control=False, **SOLD),
     dict(operational_control=True), 2747.4)])                      # or its control
def test_a_year_before_that_is_behind_is_not_stated(
        live, report, approach, facts, corrected, now_kg):  # noqa: F811
    y = Years(live, plant_in=(2024,), approach=approach, **facts)
    prior, run = y.run(2024), y.run(2025)
    y.correct(**corrected)
    if not facts:
        run = y.run(2025)
    assert not y.says(run, EDITED)              # the plant is no part of the later year
    block, said = comparative(y, report, run, prior)
    assert (block["status"], block["figures"]) == ("cannot_determine", None), block
    [once] = [b for b in said if EDITED in b]
    assert "/calculate/run" in once
    names_only_routes(" ".join(said))
    # Computed again it is the year as declared, or refused for what it counted. The 60% an
    # equity share leaves out is a Scope 3 category's (15), which the statement asks for.
    y.o.screen(y.p[2024], not_material=(3, 15))
    again = y.run(2024)
    block, said = comparative(y, report, run, again)
    if now_kg is None:
        assert block["figures"] is None and [b for b in said if NO_DAY in b], said
    else:
        assert not said and block["status"] == "computed", (said, block)
        assert now_kg / 1000 in [pytest.approx(f["prior"]) for f in block["figures"].values()]


@pytest.mark.parametrize("report", ["secr", "esrs_e1"])
def test_a_correction_taken_back_leaves_the_year_before_as_it_was(live, report):  # noqa: F811
    """This year's run froze the share in between. Of a plant sold before the year it counts
    nothing, so both totals are right and the years are stated: they were refused, and the text
    named no way out. Of one held throughout, it is this year's run that is behind."""
    for sold in (True, False):
        y = Years(live, plant_in=(2024,) if sold else (2024, 2025), name=f"Sold {sold}",
                  approach="equity_share", **(SOLD if sold else {}))
        prior = y.run(2024)
        y.correct(equity_share_pct=90)
        y.o.screen(y.p[2025], not_material=(3, 15))
        run = y.run(2025)
        y.correct(equity_share_pct=100)
        assert not y.says(prior, EDITED) and bool(y.says(run, EDITED)) != sold
        block, said = comparative(y, report, run, prior)
        if sold:
            assert not said and block["reason_code"] == "ownership_changed", (said, block)
        else:
            assert (block["reason_code"], block["figures"]) == ("not_comparable", None), block


def test_no_reduction_is_claimed_from_a_base_year_that_is_behind(live):  # noqa: F811
    """Both runs denied a control since stated: one boundary, and both of them behind."""
    y = Years(live, plant_in=(2024, 2025), operational_control=False)
    base, current = y.run(2024), y.run(2025)
    assert y.moved(base, current) is None
    y.correct(operational_control=True)
    for report, label in (("gri", "base"), ("ecovadis", "baseline")):
        said = y.o.report(report, run_id=current, **{f"{label}_run_id": base})["blockers"]
        assert len([b for b in said if EDITED in b and f"{label} run #{base}" in b]) == 1, said


@pytest.mark.parametrize("report", ["secr", "esrs_e1"])
@pytest.mark.parametrize("facts, words", [
    (dict(effective_from="2024-07-01"), PART),
    (dict(in_consolidated_accounting_group=None, **SOLD), "no financial-statement"),
    (dict(operational_control=None, **SOLD), "UNRESOLVED")])
def test_a_year_before_its_own_statement_refuses_is_not_stated(
        live, report, facts, words):  # noqa: F811
    """A change of ownership is a fact of the two years; what is missing of one of them is
    not. The later year is asked nothing of a plant sold before it."""
    y = Years(live, plant_in=(2024,), **facts)
    prior, run = y.run(2024), y.run(2025)
    assert y.says(prior, words) and MOVED in y.moved(prior, run)
    block, said = comparative(y, report, run, prior)
    assert (block["status"], block["figures"]) == ("cannot_determine", None), block
    assert len([b for b in said if words in b]) == 1, said


def test_a_scenario_that_counted_an_entity_outside_its_days_is_no_scenario(live):  # noqa: F811
    """1.097128 t of project reduction, of which 0.915 t was a plant sold the year before the
    baseline. What a run counted is frozen with it, so a scenario meant to stay fixed is asked."""
    y = Years(live, plant_in=(2024, 2025), effective_to="2023-12-31")
    counted, clean = y.run(2024), Years(live, name="Other")

    def asserted(o, base, project):
        return o.ok(o.post("/reports/iso_14064_2",
                           {"baseline_justification": "What would have been burnt."},
                           baseline_run_id=base, project_run_id=project, leakage_tco2e=0))
    said = asserted(y.o, counted, y.run(2025))
    assert said["disclosure_ready"] is False
    for label in ("baseline", "project"):
        [b] = [b for b in said["blockers"] if NO_DAY in b and f"the {label} run" in b]
        assert "/correct" in b and "/void" in b
    said = asserted(clean.o, clean.run(2024), clean.run(2025))
    assert not said["blockers"], said["blockers"]

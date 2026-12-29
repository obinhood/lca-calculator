"""A claim over a run is refused once the boundary that run was consolidated under is edited.

Eleven disclosures asked it (boundary.boundary_completeness). Neutrality, the removals
statement, both SBTi reports, ETS MRV and assurance readiness asked nothing. Measured on
5033bb75: a joint venture declared at 40% and owned at 90% was corrected, and the run that
had counted 40% of it stayed ready, neutral and on track.

By hand, gas at 0.18316 kg/kWh (Scope 1), under equity share:

               own      JV    counted at 40%             counted at 90%
    FY24    10,000   4,000    11,600 kWh = 2,124.656 kg  13,600 kWh = 2,490.976 kg
    FY25     6,000   9,000     9,600 kWh = 1,758.336 kg  14,100 kWh = 2,582.556 kg

2 t of credits are neutral against 1.758 t and not against 2.583 t. A 42% cut by 2030 from
FY24 allows 93% of the base in 2025: 1,975.930 kg at 40% (on track, 1,758 is under it) and
2,316.608 kg at 90% (not on track, 2,583 is over it).
"""
import json

import pytest

from app.models import CalculationRun
from tests.report_gates_util import (  # noqa: F401  (fixtures)
    EQUITY, FLIGHT_LONG_KG_PER_PKM, GAS_KG_PER_KWH, api, seeded,
)
from tests.test_entity_correction import correct, declared

EDITED = "boundary has been EDITED since this run froze it"
AT_40 = {24: 11_600 * GAS_KG_PER_KWH, 25: 9_600 * GAS_KG_PER_KWH}
AT_90 = {24: 13_600 * GAS_KG_PER_KWH, 25: 14_100 * GAS_KG_PER_KWH}


def edits(reasons):
    return [b for b in reasons if EDITED in b]


class Group:
    """A group that owns 40% of a joint venture, with a run of FY24 and one of FY25."""

    def __init__(self, api, name, rows=(), own=(), included=(),  # noqa: F811
                 approach="equity_share", categories=(), **facts):
        self.o = o = api.org(name)
        o.consolidate(approach, EQUITY)
        self.jv = declared(o, **facts)
        self.fy24, self.fy25 = o.period("FY24", "2024-01-01", "2024-12-31"), o.period()
        o.upload([("2024-02-15", "gas", "", "JV plant", 4000, "kWh", "GB"),
                  ("2025-02-15", "gas", "", "JV plant", 9000, "kWh", "GB"), *rows], "jv.csv")
        o.ok(o.post("/activities/entity", entity_id=self.jv))
        o.upload([("2024-02-15", "gas", "", "own", 10000, "kWh", "GB"),
                  ("2025-02-15", "gas", "", "own", 6000, "kWh", "GB"), *own], "own.csv")
        for category, ghgp in categories:
            o.ok(o.post("/activities/ghgp-categories", category=category, ghgp_category=ghgp))
        for p in (self.fy24, self.fy25):
            o.screen(p, included=included)
        self.compute()

    def compute(self):
        self.base, self.current = self.o.run(self.fy24), self.o.run(self.fy25)
        return self.base, self.current

    def owned(self, share):
        return self.o.ok(correct(self.o, self.jv, "The register of members.",
                                 equity_share_pct=share))

    def target(self, base_run):
        return self.o.ok(self.o.post(
            "/targets", name=f"42% by 2030 on {base_run}", target_type="near_term",
            base_run_id=base_run, base_year=2024, target_year=2030,
            target_reduction_pct=0.42, ambition="1.5C"))["id"]

    def sbti(self, target, current):
        return self.o.report("sbti", target_id=target, current_run_id=current,
                             current_year=2025)

    def retire(self, run, tonnes=2.0):
        c = self.o.ok(self.o.post(
            "/credits", registry="Puro", quantity_tco2e=tonnes, credit_type="removal",
            serial_number=f"MB-{run}", vintage_year=2025, ccp_approved=True))["id"]
        self.o.ok(self.o.post(f"/credits/{c}/retire", run_id=run))


# --- neutrality and removals -----------------------------------------------------------------

def test_neutrality_is_unknown_over_a_boundary_declared_no_longer(api):  # noqa: F811
    g = Group(api, "Neutral")
    filed = g.current
    g.retire(filed)

    def report(run):
        return g.o.report("neutrality", run_id=run)
    was = report(filed)
    assert was["neutral"] is True and was["disclosure_ready"] is True, was["blockers"]
    assert was["gross_tco2e"] == pytest.approx(AT_40[25] / 1000)

    g.owned(90)
    now = report(filed)
    assert (now["neutral"], now["gross_tco2e"], now["residual_tco2e"]) == (None, None, None)
    assert now["disclosure_ready"] is False and now["claim_supportable"] is False
    [said] = edits(now["blockers"])
    assert f"run #{filed}" in said and "the neutrality claim" in said
    # What the run holds is still said, under its own name.
    assert now["run_total_tco2e"] == was["run_total_tco2e"]

    # The remedy: compute the period again. The credits follow the period, and are short.
    _, again = g.compute()
    n = report(again)
    assert n["disclosure_ready"] is True, n["blockers"]
    assert n["neutral"] is False and n["credits_applied_tco2e"] == 2.0
    assert n["gross_tco2e"] == pytest.approx(AT_90[25] / 1000)
    # Declared as it was, the filed run is a claim over the declared boundary again.
    g.owned(40)
    assert report(filed) == was


def test_the_removals_statement_states_no_gross_over_an_edited_boundary(api):  # noqa: F811
    g = Group(api, "Removals")
    g.o.ok(g.o.post("/removals", removal_category="technological", method="daccs", scope="1",
                    quantity_tco2e=0.5, quantification_method="metered",
                    monitoring_method="Metered at the well", expected_durability_years=1000,
                    reporting_period_id=g.fy25))
    _, filed = g.compute()
    was = g.o.report("removals", run_id=filed)
    assert was["disclosure_ready"] is True, was["blockers"]
    assert was["gross_emissions_kg"] == pytest.approx(AT_40[25])
    assert was["net_emissions_after_removals_kg"] == pytest.approx(AT_40[25] - 500)

    g.owned(90)
    now = g.o.report("removals", run_id=filed)
    assert now["disclosure_ready"] is False and len(edits(now["blockers"])) == 1
    assert (now["gross_emissions_kg"], now["net_emissions_after_removals_kg"]) == (None, None)
    assert now["run_total_kg"] == pytest.approx(AT_40[25])
    assert now["inventory_removals_kg"] == 500        # no share enters a removal

    _, again = g.compute()
    n = g.o.report("removals", run_id=again)
    assert n["disclosure_ready"] is True, n["blockers"]
    assert n["net_emissions_after_removals_kg"] == pytest.approx(AT_90[25] - 500)


# --- SBTi --------------------------------------------------------------------------------------

def test_a_target_is_not_on_track_over_two_runs_of_one_outdated_boundary(api):  # noqa: F811
    """Both runs froze 40%, so comparing them with each other found nothing."""
    g = Group(api, "Track")
    base, current = g.base, g.current
    target = g.target(base)
    was = g.sbti(target, current)
    assert was["ok"] is True, was["blockers"]
    assert was["trajectory"]["on_track"] is True
    assert was["trajectory"]["pathway_allowed_tco2e"] == pytest.approx(0.93 * AT_40[24] / 1000)

    g.owned(90)
    now = g.sbti(target, current)
    assert now["ok"] is False and now["trajectory"] is None
    said = edits(now["blockers"])
    assert len(said) == 2, now["blockers"]
    assert f"base run #{base}" in said[0] and "POST /targets" in said[0]
    assert f"current run #{current}" in said[1]
    # The target's own base year is in question whether or not a current run is given.
    alone = g.o.report("sbti", target_id=target)
    assert alone["ok"] is False and len(edits(alone["blockers"])) == 1

    # Half the remedy is not enough: the base run is refused still.
    new_base, new_current = g.compute()
    half = g.sbti(target, new_current)
    assert half["ok"] is False and len(edits(half["blockers"])) == 1
    assert f"base run #{base}" in edits(half["blockers"])[0]
    # All of it: both periods computed again, the target re-based on the new base run.
    done = g.sbti(g.target(new_base), new_current)
    assert done["ok"] is True, done["blockers"]
    assert done["trajectory"]["on_track"] is False
    assert done["trajectory"]["actual_tco2e"] == pytest.approx(AT_90[25] / 1000)
    assert done["trajectory"]["pathway_allowed_tco2e"] == pytest.approx(
        0.93 * AT_90[24] / 1000)


def test_the_scope_3_share_of_an_edited_base_run_decides_no_criterion(api):  # noqa: F811
    """C4: at 40% of the JV's 20,000 passenger-km the base year is 29.3% Scope 3, under the
    40% that needs a Scope 3 target; at 90% it is 44.3%, over it.

    By hand, 0.1099972 kg/pkm: 20,000 pkm = 2,199.944 kg. At 40%, 879.978 kg of it beside
    2,124.656 kg of gas is 29.29%; at 90%, 1,979.950 kg beside 2,490.976 kg is 44.28%.
    """
    g = Group(api, "C4", included=(6,), rows=[
        ("2024-03-01", "flight", "long_haul_economy", "JV trips", 20000, "pkm", "Global")])

    def c4(base):
        a = g.o.report("sbti", target_id=g.target(base))["ambition_assessment"]
        [c] = [c for c in a["criteria"] if c["id"] == "scope3_coverage"]
        return c["met"], c["scope3_share_pct"], c["reason"]
    flown = 20000 * FLIGHT_LONG_KG_PER_PKM
    met, share, _ = c4(g.base)
    assert met is True and share == pytest.approx(
        100 * 0.4 * flown / (0.4 * flown + AT_40[24]), abs=1e-3)
    filed = g.base
    g.owned(90)
    met, share, why = c4(filed)
    assert (met, share) == (None, None) and "boundary" in why and "POST /targets" in why
    met, share, _ = c4(g.compute()[0])
    assert met is False and share == pytest.approx(
        100 * 0.9 * flown / (0.9 * flown + AT_90[24]), abs=1e-3)


def test_v2_significance_and_recalculation_refuse_each_edited_run(api):  # noqa: F811
    """The 5% test. By hand: the JV flies 100,000 pkm = 10,999.72 kg and the group's own waste
    is 500 kg x 0.48 = 240 kg. At 40%, 240 / (4,399.888 + 240) = 5.17%, significant; at 90%,
    240 / (9,899.748 + 240) = 2.37%, not."""
    g = Group(api, "V2", included=(5, 6), categories=(("waste", 5), ("flight", 6)),
              rows=[(f"{y}-03-01", "flight", "long_haul_economy", "JV trips", 100000, "pkm",
                     "Global") for y in (2024, 2025)],
              own=[(f"{y}-03-01", "waste", "landfill_msw", "own waste", 500, "kg", "GB")
                   for y in (2024, 2025)])

    def v2(run, base):
        return g.o.report("sbti_v2", run_id=run, base_run_id=base, turnover_eur=1e6, fte=10,
                          high_income_country=True, scope3_target_categories="5,6")
    was = v2(g.current, g.base)
    assert was["significance"]["significant"] == [5, 6]
    assert was["target_boundary"]["conformant"] is True
    assert was["recalculation"]["recalculation_required"] is False
    assert was["company_category"]["category"] == "B"

    base, current = g.base, g.current
    g.owned(90)
    now = v2(current, base)
    assert now["significance"]["determinable"] is False
    assert now["significance"]["shares"] == {} and EDITED in now["significance"]["reason"]
    assert now["target_boundary"]["determinable"] is False
    assert now["target_boundary"]["conformant"] is False
    # A.1's 10,000 t test reads the run's Scope 1 + 2, so B is not shown either.
    assert now["company_category"]["determinable"] is False
    assert now["recalculation"]["determinable"] is False
    said = edits(now["recalculation"]["blockers"])
    assert len(said) == 2 and f"base run #{base}" in said[0] and f"run #{current}" in said[1]

    new_base, new_current = g.compute()
    half = v2(new_current, base)
    assert half["significance"]["significant"] == [6]
    assert half["recalculation"]["determinable"] is False
    [only] = edits(half["recalculation"]["blockers"])
    assert f"base run #{base}" in only
    done = v2(new_current, new_base)
    assert done["recalculation"]["recalculation_required"] is False
    assert done["company_category"]["category"] == "B"


# --- ETS MRV -------------------------------------------------------------------------------------

def test_the_direct_figure_of_an_edited_boundary_is_not_ready(api):  # noqa: F811
    """A plant the group owns outright and operates: declared sold, then declared again."""
    g = Group(api, "ETS", accounting_category="subsidiary", equity_share_pct=100,
              operational_control=True)

    def ets(run, scheme="EU ETS"):
        return g.o.report("ets_mrv", run_id=run, scheme=scheme, verified=True)
    filed = g.current
    was = ets(filed)
    assert was["report_ready"] is True, was["blockers"]
    assert was["direct_emissions_tco2e"] == round(15_000 * GAS_KG_PER_KWH / 1000, 3)
    g.o.ok(correct(g.o, g.jv, "Sold.", operational_control=False, equity_share_pct=0))
    for scheme in ("EU ETS", "UK ETS"):
        now = ets(filed, scheme)
        assert now["report_ready"] is False and len(edits(now["blockers"])) == 1
    _, again = g.compute()
    n = ets(again)
    assert n["report_ready"] is True, n["blockers"]
    assert n["direct_emissions_tco2e"] == round(6_000 * GAS_KG_PER_KWH / 1000, 3)


# --- the document, and the run that froze no boundary ---------------------------------------------

def test_the_exported_documents_carry_the_refusal(api):  # noqa: F811
    g = Group(api, "Documents")
    g.retire(g.current)
    target = g.target(g.base)
    g.owned(90)
    for key, params in (
            ("neutrality", {"run_id": g.current}), ("removals", {"run_id": g.current}),
            ("ets_mrv", {"run_id": g.current, "scheme": "EU ETS", "verified": True}),
            ("sbti", {"target_id": target, "current_run_id": g.current, "current_year": 2025})):
        csv = g.o.get(f"/export/{key}", format="csv", **params)
        assert csv.status_code == 200 and EDITED in csv.text, (key, csv.text[:500])
        pdf = g.o.get(f"/export/{key}", format="pdf", **params)
        assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF", key


def test_a_run_that_froze_no_boundary_carries_no_claim_either(api):  # noqa: F811
    """The rule answers None for a run older than the boundary fingerprint. No claim passes on
    that None: the current activity fingerprint is the younger of the two, so such a run
    carries an older one, and whether it is current cannot be determined."""
    g = Group(api, "Legacy")
    g.retire(g.current)
    target = g.target(g.base)
    with api.Session() as db:
        db.query(CalculationRun).update({"consolidation_fingerprint": None,
                                         "activities_fingerprint": "v3:" + "0" * 64})
        db.commit()
    g.owned(90)
    n = g.o.report("neutrality", run_id=g.current)
    assert n["neutral"] is None and "cannot be determined" in " ".join(n["blockers"])
    r = g.o.report("removals", run_id=g.current)
    assert r["disclosure_ready"] is False and r["gross_emissions_kg"] is None
    s = g.sbti(target, g.current)
    assert s["ok"] is False and s["trajectory"] is None
    v = g.o.report("sbti_v2", run_id=g.current, base_run_id=g.base)
    assert v["significance"]["determinable"] is False
    assert v["recalculation"]["determinable"] is False


# --- ISO 14064-2: a frozen scenario --------------------------------------------------------------

def test_a_frozen_scenario_is_noted_and_not_refused(api):  # noqa: F811
    """Both scenarios are of the boundary as it was, which is what a frozen counterfactual is.
    By hand: 2,124.656 - 1,758.336 = 366.32 kg."""
    g = Group(api, "Project")

    def project(base, run):
        return g.o.ok(g.o.post("/reports/iso_14064_2", {
            "baseline_justification": "The old boilers would run on."},
            baseline_run_id=base, project_run_id=run, leakage_tco2e=0))
    base, run = g.base, g.current
    was = project(base, run)
    assert was["disclosure_ready"] is True, was["blockers"]
    assert was["project"]["scenario_notes"] is None
    g.owned(90)
    now = project(base, run)
    assert now["disclosure_ready"] is True, now["blockers"]
    assert now["quantification_tco2e"] == was["quantification_tco2e"]
    assert now["quantification_tco2e"]["net_reduction_location_based"] == pytest.approx(0.36632)
    notes = now["project"]["scenario_notes"]
    assert set(notes or ()) == {"baseline", "project"}
    assert all("boundary has been edited since" in n and "not a blocker" in n
               for n in notes.values())
    # One scenario of each boundary is no project effect, and is refused as before.
    _, again = g.compute()
    assert project(base, again)["disclosure_ready"] is False


# --- assurance -----------------------------------------------------------------------------------

BOUNDARY_CHECK = "boundary_unchanged_since_run"


def _checks(readiness):
    return {c["check"]: c["pass"] for c in readiness["checks"]}


def test_readiness_states_the_edit_and_the_run_keeps_its_stamp(api):  # noqa: F811
    from app.services.evidence_pack import _FROZEN_SECTIONS, _hash_over
    g = Group(api, "Assured")
    filed = g.current

    def readiness(run=filed):
        return g.o.report("assurance_readiness", run_id=run)

    def pack(run=filed):
        return g.o.ok(g.o.get("/assurance/evidence_pack", run_id=run))
    was, before = pack(), readiness()
    assert before["ready"] is True and _checks(before)[BOUNDARY_CHECK] is True
    # Section 10 of a run nothing has happened to is the one it was filed with.
    assert BOUNDARY_CHECK not in _checks(was["sections"]["10_readiness_and_standard"])

    g.owned(90)
    after = readiness()
    assert after["ready"] is False
    assert [c["check"] for c in after["checks"] if not c["pass"]] == [BOUNDARY_CHECK]
    assert [c["detail"] for c in after["checks"] if EDITED in c["detail"]]
    now = pack()
    ten = now["sections"]["10_readiness_and_standard"]
    assert ten["ready"] is False and _checks(ten)[BOUNDARY_CHECK] is False
    assert now["pack"]["content_hash"] == was["pack"]["content_hash"]
    assert now["pack"]["current_state_hash"] != was["pack"]["current_state_hash"]
    # The header says how to derive the stamp from this body, and it works.
    assert BOUNDARY_CHECK in now["pack"]["hash_note"]
    assert BOUNDARY_CHECK not in was["pack"]["hash_note"]
    kept = [c for c in ten["checks"] if c["check"] != BOUNDARY_CHECK]
    body = {**now["sections"], "10_readiness_and_standard": dict(
        ten, checks=kept, ready=all(c["pass"] for c in kept))}
    assert _hash_over(body, _FROZEN_SECTIONS, filed,
                      extra=now["evidence_gaps"]) == was["pack"]["content_hash"]

    # Stale as well: both answers are left out of the stamp, and the remedy clears both.
    g.o.upload([("2025-05-01", "gas", "", "late bill", 100, "kWh", "GB")], "late.csv")
    both = pack()
    assert both["pack"]["content_hash"] == was["pack"]["content_hash"]
    assert not _checks(both["sections"]["10_readiness_and_standard"])["reproducibility"]
    _, again = g.compute()
    assert readiness(again)["ready"] is True


def test_no_unqualified_opinion_is_entered_over_an_edited_boundary(api):  # noqa: F811
    g = Group(api, "Opinion")

    def engage(run):
        return g.o.ok(g.o.post("/assurance/engagements", {"assuror_name": "A LLP"}, run_id=run,
                               standard="ISAE_3410", level="limited"))["id"]
    held, open_ = engage(g.current), engage(g.current)
    g.o.ok(g.o.post(f"/assurance/engagements/{held}/conclude", opinion="unqualified"))
    g.owned(90)
    r = g.o.post(f"/assurance/engagements/{open_}/conclude", opinion="unqualified")
    assert r.status_code == 409 and "readiness" in r.json()["detail"]
    g.o.ok(g.o.post(f"/assurance/engagements/{open_}/conclude", opinion="qualified"))
    _, again = g.compute()
    g.o.ok(g.o.post(f"/assurance/engagements/{engage(again)}/conclude", opinion="unqualified"))


def test_an_engagement_concluded_before_the_check_reads_added_and_not_drifted(api):  # noqa: F811
    """Its snapshot has no such check. The run it assured did not change."""
    from app.models import AssuranceEngagement
    g = Group(api, "Concluded")
    e = g.o.ok(g.o.post("/assurance/engagements", {"assuror_name": "A LLP"}, run_id=g.current,
                        standard="ISAE_3410", level="limited"))["id"]
    g.o.ok(g.o.post(f"/assurance/engagements/{e}/conclude", opinion="unqualified"))
    with api.Session() as db:
        row = db.get(AssuranceEngagement, e)
        snapshot = json.loads(row.readiness_snapshot)
        snapshot["checks"] = [c for c in snapshot["checks"] if c["check"] != BOUNDARY_CHECK]
        row.readiness_snapshot = json.dumps(snapshot)
        db.commit()
    g.owned(90)
    v = g.o.ok(g.o.get(f"/assurance/engagements/{e}"))
    assert v["readiness"]["ready"] is True and v["readiness_is_snapshot_at_conclusion"] is True
    assert v["run_changed_since_conclusion"] is False
    assert v["readiness_checks_added_since_conclusion"] == [BOUNDARY_CHECK]


def test_a_run_that_froze_no_boundary_is_not_shown_unedited(api):  # noqa: F811
    g = Group(api, "Unfrozen")
    was = g.o.ok(g.o.get("/assurance/evidence_pack", run_id=g.current))["pack"]
    with api.Session() as db:
        db.query(CalculationRun).update({"consolidation_fingerprint": None})
        db.commit()
    r = g.o.report("assurance_readiness", run_id=g.current)
    [c] = [c for c in r["checks"] if c["check"] == BOUNDARY_CHECK]
    assert r["ready"] is False and c["pass"] is False and "cannot be determined" in c["detail"]
    now = g.o.ok(g.o.get("/assurance/evidence_pack", run_id=g.current))["pack"]
    assert now["content_hash"] == was["content_hash"]

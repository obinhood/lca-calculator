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

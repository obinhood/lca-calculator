"""A target's sbti_validated flag is the caller's own statement, and EcoVadis says so.

POST /targets takes sbti_validated=true with no reference and no validation date, and a
target has no field to hold either. The Policies evidence printed the flag as "SBTi
VALIDATED" and dropped the 'no SBTi-validated target' gap, beside the policy flag the
same pack labels SELF-ATTESTED. Until a target can carry validation evidence, the flag is
shown as self-attested and the gap stays.
"""
from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)

GAP = "no SBTi-validated target"


def _policies(api, name, validated):  # noqa: F811
    org = api.org(name)
    org.consolidate()
    org.upload([("2025-03-15", "electricity", "", "site electricity", 10000, "kWh", "GB")])
    p = org.period()
    org.screen(p)
    run = org.run(p)
    org.ok(org.post("/targets", name="halve by 2030", target_type="near_term",
                    base_run_id=run, base_year=2025, target_year=2030,
                    target_reduction_pct=0.5, ambition="1.5C",
                    sbti_validated=str(validated).lower()))
    r = org.report("ecovadis", run_id=run, has_environmental_policy="true")
    return r["pillars"]["policies"], r


def test_a_validation_flag_with_no_evidence_is_shown_as_self_attested(api):  # noqa: F811
    pol, r = _policies(api, "Flagged", True)
    target = [e for e in pol["evidence"] if "halve by 2030" in e]
    assert len(target) == 1, pol["evidence"]
    assert "50.0% reduction" in target[0]
    assert "SBTi VALIDATED" not in target[0]
    assert "SBTi validation SELF-ATTESTED" in target[0], target[0]
    # The pillar's other self-attested input is labelled the same way beside it.
    assert "Formal environmental/climate policy in place (SELF-ATTESTED)" in pol["evidence"]
    gap = [g for g in pol["gaps"] if g.startswith(GAP)]
    assert len(gap) == 1, pol["gaps"]
    assert "self-attested" in gap[0].lower()
    assert pol["status"] == "partial"
    assert "SBTi-validation flag" in r["note"]


def test_an_unflagged_target_keeps_the_gap_it_always_had(api):  # noqa: F811
    pol, _r = _policies(api, "Unflagged", False)
    target = [e for e in pol["evidence"] if "halve by 2030" in e]
    assert target and target[0].endswith(" — not SBTi-validated"), target
    assert [g for g in pol["gaps"] if g.startswith(GAP)] == [
        "no SBTi-validated target — external validation strengthens the Policies pillar"]

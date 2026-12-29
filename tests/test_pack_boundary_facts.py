"""Section 3 of the evidence pack prints the two facts a joint venture's share rests on.

Under financial control a jointly controlled venture is counted at its equity share, and the
reader was shown the share (0.5), its basis (joint_financial_control_equity_share) and
`financial_control: false`, but not that joint control was asserted, nor why the interest is
50%: the run froze both and the section left them out. A share of 0% rests on the same fact
the other way round, joint control asserted absent.

Derived by hand: 1,000 kWh of GB electricity at 50% is half of 1,000 x the seeded grid factor.
"""
import pytest

from app.models import RunEntityBoundary
from app.services import evidence_pack
from tests.report_gates_util import ELEC_KG_PER_KWH, api, seeded  # noqa: F401  (fixtures)

S3 = "3_organisational_boundary"
FACTS = ("joint_financial_control", "equity_share_basis")
BASIS = "50% of the ordinary shares, per the shareholders' agreement."
# What section 3 said of an entity up to evp-v15, key for key.
BEFORE = {"entity_key", "entity_id", "entity_name", "entity_ref", "accounting_category",
          "group_class", "share_factor", "share_basis", "share_resolved", "line_count",
          "equity_share_pct", "financial_control", "operational_control",
          "in_consolidated_accounting_group", "control_rationale", "effective_from",
          "effective_to"}


def _venture(api, *, rows=1, body=None, approach="financial_control", **facts):  # noqa: F811
    """An organisation, its venture and a run, as the pack states them."""
    o = api.org("Group")
    o.consolidate(approach)
    jv = o.ok(o.post("/entities", body, name="Venture", equity_share_pct=50,
                     accounting_category="joint_venture_incorporated",
                     in_consolidated_accounting_group="false", **facts))["id"]
    if rows:
        o.upload([("2025-02-15", "electricity", "", "plant", 1000, "kWh", "GB")])
        o.ok(o.post("/activities/entity", entity_id=jv))
    run = o.run()
    return o, run


def _pack(o, run):
    return o.ok(o.get("/assurance/evidence_pack", run_id=run))


def _entity(pack, name="Venture"):
    [e] = [e for e in pack["sections"][S3]["entities"] if e["entity_name"] == name]
    return e


def test_a_joint_ventures_share_is_shown_with_what_it_rests_on(api):  # noqa: F811
    o, run = _venture(api, body={"equity_share_basis": BASIS}, financial_control="false",
                      joint_financial_control="true")
    pack = _pack(o, run)
    e = _entity(pack)
    assert (e["share_factor"], e["share_basis"]) == (
        0.5, "joint_financial_control_equity_share")
    assert (e["joint_financial_control"], e["equity_share_basis"]) == (True, BASIS)
    assert pack["sections"]["1_inventory_statement"]["total_co2e_kg_location_based"] == \
        pytest.approx(0.5 * 1000 * ELEC_KG_PER_KWH)
    # The reporting organisation states neither: null, beside an entity that does.
    assert {k: _entity(pack, "Group")[k] for k in FACTS} == dict.fromkeys(FACTS)
    assert pack["pack"]["pack_version"] == "evp-v16"


@pytest.mark.parametrize("facts, body, shown", [
    ({"joint_financial_control": "false"}, None, (False, None)),    # a no is a statement
    ({}, {"equity_share_basis": BASIS}, (None, BASIS))])
def test_either_fact_alone_is_shown(api, facts, body, shown):  # noqa: F811
    o, run = _venture(api, body=body, financial_control="false", **facts)
    pack = _pack(o, run)
    e = _entity(pack)
    assert tuple(e[k] for k in FACTS) == shown
    assert e["share_factor"] == (0.0 if facts else 1.0)     # 1.0: not asserted, unresolved
    assert pack["pack"]["pack_version"] == "evp-v16"


@pytest.mark.parametrize("body", [None, {"equity_share_basis": "  "}])
def test_a_run_whose_entities_state_neither_keeps_its_pack(api, body):  # noqa: F811
    """Its content did not change, so neither may its stamp: that is inside content_hash. A
    basis of blanks states nothing."""
    o, run = _venture(api, body=body, approach="operational_control",
                      operational_control="true")
    pack = _pack(o, run)
    assert [set(e) for e in pack["sections"][S3]["entities"]] == [BEFORE, BEFORE]
    assert pack["pack"]["pack_version"] == evidence_pack.PACK_VERSION == "evp-v13"


def test_the_latest_stamp_whose_condition_holds_is_the_packs(api):  # noqa: F811
    """A run over no activity is evp-v14 for its null coverage. With a venture that states
    its joint control it is evp-v16, and the key evp-v14 added still says the other."""
    o, run = _venture(api, rows=0, financial_control="false", joint_financial_control="true")
    pack = _pack(o, run)
    assert pack["sections"]["7_completeness_controls"]["coverage_pct_reason"]
    assert pack["pack"]["pack_version"] == "evp-v16"
    sections = pack["sections"]
    sections["8_data_quality_and_uncertainty"]["method_types_reread"] = {"Hybrid": "hybrid"}
    assert evidence_pack._pack_version(sections) == "evp-v16"           # and over evp-v15
    with api.Session() as db:                   # the same run, had nobody stated either
        db.query(RunEntityBoundary).filter_by(run_id=run).update(
            {"joint_financial_control": None})
        db.commit()
    assert _pack(o, run)["pack"]["pack_version"] == "evp-v14"

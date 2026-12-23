"""Category 15 counts as 'included' only when the run puts a figure in it.

scope3_completeness refuses every category declared INCLUDED with no emission lines in
it, and exempted Cat 15 because it "carries PCAF financed lines rather than
EmissionLineItem rows". It exempted Cat 15 when the run had no financed lines either:
with no position and no Cat 15 activity, IFRS S2 and the Scope 3 inventory were ready,
publishing Cat 15 as included at 0.0, while Cat 7 declared the same way was refused.

boundary B8 says the residual a boundary excludes must be "declared and quantified" in
Scope 3, and checked only the status, so declaring Cat 15 included with nothing in it
cleared the blocker and the excluded kilograms appeared nowhere.

Figures, from the seeded DEFRA demo factors:
  own       electricity 10,000 kWh x 0.169972 = 1,699.72 kg; flight 20,000 pkm x
            0.1099972 = 2,199.944 kg
  associate 30%, not operated: diesel 2,000 L x 2.67572 = 5,351.44 kg, all of it excluded
            under operational control
  position  outstanding / denominator x investee Scope 1+2:
            1,000,000 / 10,000,000 x (500 + 100) t = 60 t;  300,000 / 1,000,000 x 5.352 t
"""
import hashlib
import json

import pytest

from app.services.evidence_pack import PACK_VERSION
from tests.report_gates_util import DIESEL_KG_PER_L, METHOD, api, seeded  # noqa: F401

EXCLUDED_KG = round(2000 * DIESEL_KG_PER_L, 3)      # as boundary B8 prints it

EMPTY = "declared INCLUDED but the run contains no emission lines in it"
B8 = "kgCO2e were EXCLUDED from the inventory"


def _org(api, name, cat15=None, position=None, associate=False,  # noqa: F811
         exposure=None):
    org = api.org(name)
    org.consolidate()
    rows = [("2025-03-15", "electricity", "", "site electricity", 10000, "kWh", "GB"),
            ("2025-05-20", "flight", "long_haul_economy", "flight", 20000, "pkm", "GB")]
    org.upload(rows)
    org.ok(org.post("/activities/ghgp-categories", category="flight", ghgp_category=6))
    if associate:
        e = org.ok(org.post("/entities", name="Assoc", accounting_category="associate",
                            equity_share_pct=30, in_consolidated_accounting_group=False,
                            financial_control=False, operational_control=False))
        org.upload([("2025-02-01", "diesel", "", "associate diesel", 2000, "L", "GB")],
                   name="assoc.csv")
        org.ok(org.post("/activities/entity", entity_id=e["id"], source_file="assoc.csv"))
    if position:
        org.ok(org.post("/finance/positions", investee_name=position[0],
                        asset_class="listed_equity", currency="GBP",
                        outstanding_amount=position[1], attribution_denominator=position[2],
                        investee_scope1_tco2e=position[3], investee_scope2_tco2e=position[4],
                        data_quality_score=3, as_of_date="2025-12-31"))
    p = org.period()
    org.screen(p, included=(6,) + ((cat15,) if cat15 else ()))
    params = {"reporting_period_id": p}
    if position or exposure:
        # IFRS S2 B62 asks for the share of gross exposure covered: the book is this one
        # position, so all of it (or the exposure given, over no position at all).
        org.ok(org.post("/scope3/declarations", {"method_description": METHOD},
                        reporting_period_id=p, category=15, status="included",
                        gross_exposure_total=position[1] if position else exposure,
                        gross_exposure_currency="GBP"))
        params["include_financed"] = "true"
    run = org.ok(org.post("/calculate/run", **params))["run"]["id"]
    return org, run


def _reports(org, run):
    issb = org.report("issb_s2", run_id=run)
    inv = org.report("scope3_inventory", run_id=run)
    return issb, inv


def test_an_empty_included_category_15_is_refused_like_any_other(api):  # noqa: F811
    # The reference: Cat 7 declared included with nothing in it is refused.
    org, run = _org(api, "Cat7", cat15=7)
    issb, inv = _reports(org, run)
    assert any(b.startswith(f"category 7 {EMPTY}") for b in issb["blockers"])

    org, run = _org(api, "Cat15", cat15=15)
    issb, inv = _reports(org, run)
    assert inv["scope3"]["categories"]["15"]["co2e_kg"] == 0.0
    assert issb["ghg_emissions_tco2e"]["scope3_cat15_financed"] is None
    mine = [b for b in issb["blockers"] if b.startswith(f"category 15 {EMPTY}")]
    assert mine, issb["blockers"]
    assert "froze no financed position" in mine[0]
    assert issb["disclosure_ready"] is False
    assert inv["disclosure_ready"] is False
    assert mine[0] in inv["blockers"]


def test_category_15_with_a_frozen_financed_figure_is_quantified(api):  # noqa: F811
    # The case the exemption exists for: no Cat 15 line, one PCAF position.
    org, run = _org(api, "Pcaf", cat15=15,
                    position=("Investee plc", 1_000_000, 10_000_000, 500, 100))
    issb, inv = _reports(org, run)
    assert issb["ghg_emissions_tco2e"]["scope3_cat15_financed"]["tco2e"] == pytest.approx(
        60.0)
    assert not any(EMPTY in b for b in issb["blockers"]), issb["blockers"]
    assert not any(EMPTY in b for b in inv["blockers"]), inv["blockers"]
    assert issb["disclosure_ready"] is True, issb["blockers"]


def _b8(issb):
    return [b for b in issb["blockers"] if B8 in b]


def test_b8_wants_the_excluded_residual_quantified_not_only_declared(api):  # noqa: F811
    org, run = _org(api, "Na", associate=True)
    s = org.ok(org.get("/results/summary", run_id=run))
    assert s["consolidation"]["excluded_by_boundary_kg"] == pytest.approx(2000 * DIESEL_KG_PER_L)
    na = _b8(org.report("issb_s2", run_id=run))
    assert len(na) == 1 and na[0].startswith(f"{EXCLUDED_KG} kgCO2e were EXCLUDED"), na

    # Declared included, nothing in it: the residual is still nowhere.
    org, run = _org(api, "Empty", cat15=15, associate=True)
    empty = org.report("issb_s2", run_id=run)
    assert _b8(empty) == [na[0] + "; category [15] is declared included but this run holds "
                                  "nothing in it"], empty["blockers"]
    sb = org.report("sb253", run_id=run, assurance_level="limited")
    assert _b8(sb) == _b8(empty) and sb["filing_ready"] is False

    # Quantified: the associate's 30% share as a financed position clears it.
    org, run = _org(api, "Held", cat15=15, associate=True,
                    position=("Assoc", 300_000, 1_000_000, 5.352, 0.0))
    held = org.report("issb_s2", run_id=run)
    assert held["ghg_emissions_tco2e"]["scope3_cat15_financed"]["tco2e"] == pytest.approx(
        0.3 * 5.352)
    assert _b8(held) == [], held["blockers"]


def test_a_financed_figure_summed_over_no_position_quantifies_nothing(api):  # noqa: F811
    """include_financed=true over an organisation that holds no position evaluates the
    portfolio and freezes financed_co2e = 0.0 with no financed line: a sum over nothing.
    Counted as a figure, it let Cat 15 stand as included at 0.0 in IFRS S2, the Scope 3
    inventory and SB 253, all ready, and it cleared B8, so the associate's 5,351.44 kg
    (2,000 L x 2.67572, excluded under operational control) appeared nowhere: the audited
    failure, reached through one documented parameter."""
    org, run = _org(api, "NoBook", cat15=15, associate=True, exposure=1_000_000)
    issb = org.report("issb_s2", run_id=run)
    inv = org.report("scope3_inventory", run_id=run)
    sb = org.report("sb253", run_id=run, assurance_level="limited")
    # The run did evaluate financed emissions, over zero positions.
    f = issb["ghg_emissions_tco2e"]["scope3_cat15_financed"]
    assert (f["tco2e"], f["positions"]) == (0.0, 0), f
    assert inv["scope3"]["categories"]["15"]["line_count"] == 0
    empty = (f"category 15 {EMPTY} and froze no financed position")
    b8 = (f"{EXCLUDED_KG} kgCO2e were EXCLUDED from the inventory by the operational_control "
          "boundary")
    for name, r, ready in (("issb_s2", issb, "disclosure_ready"),
                           ("scope3_inventory", inv, "disclosure_ready"),
                           ("sb253", sb, "filing_ready")):
        assert empty in r["blockers"], (name, r["blockers"])
        mine = _b8(r)
        assert len(mine) == 1 and mine[0].startswith(b8), (name, mine)
        assert mine[0].endswith("; category [15] is declared included but this run holds "
                                "nothing in it"), (name, mine)
        assert r[ready] is False, name
    # Nothing else holds IFRS S2 back: these two are the whole refusal.
    assert sorted(issb["blockers"]) == sorted([empty, _b8(issb)[0]]), issb["blockers"]


# The words these two gates give inside the evidence pack's content_hash (section 7's Scope
# 3 completeness blockers, section 9's consolidation blockers), under the PACK_VERSION that
# ships them. evp-v11 and evp-v12 gave neither for this run, so an assuror holding either
# stamp for it would see the hash move with nothing to attribute it to. A change to them is a new
# stamp and a new line here, never an edit to the line of a stamp that has shipped.
_CAT15_GATES_BY_PACK_VERSION = {
    "evp-v13": "b07f4914e8a18593cb965339a8655a98ff97f4a4317d6c949db0e40c4a3dcfac",
}


def test_the_cat15_gates_inside_the_pack_hash_change_only_with_the_pack_version(api):  # noqa: F811
    org, run = _org(api, "Packed", cat15=15, associate=True)
    pack = org.ok(org.get("/assurance/evidence_pack", run_id=run))
    assert pack["pack"]["pack_version"] == PACK_VERSION
    sections = pack["sections"]
    s7 = sections["7_completeness_controls"]["scope3_completeness"]["blockers"]
    s9 = sections["9_methodology"]["consolidation"]["blockers"]
    rendered = [[b for b in s7 if b.startswith("category 15")], _b8({"blockers": s9})]
    assert rendered[0] == [f"category 15 {EMPTY} and froze no financed position"], s7
    assert len(rendered[1]) == 1 and rendered[1][0].endswith(
        "; category [15] is declared included but this run holds nothing in it"), s9
    digest = hashlib.sha256(json.dumps(rendered, sort_keys=True).encode()).hexdigest()
    assert _CAT15_GATES_BY_PACK_VERSION.get(PACK_VERSION) == digest, (
        PACK_VERSION, digest, rendered)

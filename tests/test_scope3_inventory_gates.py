"""The 15-category Scope 3 statement is refused over a run that is partial, stale, or
whose organisational boundary is unresolved or has moved, as every sibling renderer is.

`scope3_inventory_report` added only the Scope 3 completeness and scope-declaration gates.
Measured on the tree this was fixed on: with one Cat 6 hotel stay that no factor prices
beside a priced flight, the run was PARTIAL at 75% coverage and the statement was
disclosure_ready with blockers [], publishing Cat 6 at 2,200 kg (the flight alone) while
IFRS S2 refused the same run. After a post-run upload (STALE) and a post-run change of
consolidation approach it stayed ready too.

The statement BODY still reads only what the run froze (the module's reproduction
contract); the gates beside it read the live state they exist to compare against, as
issb_s2_report's do. The claims stream's shared run-integrity gate was not on main when
this was written, so the checks follow issb_s2_report's.

Each case varies one cause against CTRL, which stays ready:
  flight 20,000 pkm long-haul economy x 0.110 kg/pkm = 2,200 kg in Cat 6.
"""
import pytest

from tests.report_gates_util import EQUITY, api, seeded  # noqa: F401  (fixtures)


def _org(api, name, hotel=False):  # noqa: F811
    org = api.org(name)
    org.consolidate()
    rows = [("2025-03-15", "electricity", "", "site electricity", 10000, "kWh", "GB"),
            ("2025-03-15", "gas", "", "site gas", 8000, "kWh", "GB"),
            ("2025-05-20", "flight", "long_haul_economy", "flight", 20000, "pkm", "GB")]
    if hotel:          # nothing prices a room-night, so it stays unmapped
        rows.append(("2025-06-01", "hotel", "uk_room_night", "hotel stay", 12, "night", "GB"))
    org.upload(rows)
    if hotel:
        org.ok(org.post("/activities/scope", scope="3", category="hotel"))
        org.ok(org.post("/activities/ghgp-categories", category="hotel", ghgp_category=6))
    org.ok(org.post("/activities/ghgp-categories", category="flight", ghgp_category=6))
    p = org.period()
    org.screen(p, included=(6,))
    return org, p, org.run(p)


def _inventory(org, run):
    inv = org.report("scope3_inventory", run_id=run)
    cat6 = inv["scope3"]["categories"]["6"]
    assert cat6["co2e_kg"] == pytest.approx(20000 * 0.110)
    return inv


def test_the_control_is_ready(api):  # noqa: F811
    org, _p, run = _org(api, "Ctrl")
    inv = _inventory(org, run)
    assert inv["disclosure_ready"] is True, inv["blockers"]
    assert inv["blockers"] == []


def test_a_partial_run_is_refused(api):  # noqa: F811
    org, _p, run = _org(api, "Gap", hotel=True)
    s = org.ok(org.get("/results/summary", run_id=run))
    assert s["partial"] is True
    assert s["coverage"]["coverage_pct"] == pytest.approx(100.0 * 3 / 4)
    inv = _inventory(org, run)
    assert inv["disclosure_ready"] is False
    assert any(b.startswith("run is PARTIAL") for b in inv["blockers"]), inv["blockers"]
    assert any(b.startswith("coverage is 75.0%") for b in inv["blockers"]), inv["blockers"]
    # IFRS S2 said the same of the same run before this report did.
    issb = org.report("issb_s2", run_id=run)["blockers"]
    assert any(b.startswith("run is PARTIAL") for b in issb)
    # The export files the same refusal.
    ex = org.c.get("/export/scope3_inventory", params={"run_id": run, "format": "csv"},
                   headers=org.h)
    assert ex.status_code == 200
    assert "disclosure_ready,disclosure_ready,False" in ex.text
    assert "run is PARTIAL" in ex.text


def test_a_stale_run_is_refused(api):  # noqa: F811
    org, _p, run = _org(api, "Stale")
    assert _inventory(org, run)["disclosure_ready"] is True
    org.upload([("2025-09-15", "electricity", "", "late invoice", 500, "kWh", "GB")],
               name="late.csv")
    inv = _inventory(org, run)
    assert inv["disclosure_ready"] is False
    assert any(b.startswith("run is STALE") for b in inv["blockers"]), inv["blockers"]


def test_a_boundary_moved_since_the_run_is_refused(api):  # noqa: F811
    org, _p, run = _org(api, "Moved")
    assert _inventory(org, run)["disclosure_ready"] is True
    org.consolidate(approach="equity_share", reason=EQUITY)
    inv = _inventory(org, run)
    assert inv["disclosure_ready"] is False
    issb = set(org.report("issb_s2", run_id=run)["blockers"])
    moved = [b for b in inv["blockers"] if b in issb and "boundary" in b.lower()]
    assert moved, (inv["blockers"], sorted(issb))

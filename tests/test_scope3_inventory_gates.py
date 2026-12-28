"""The 15-category Scope 3 statement is refused over a run that is partial, stale, or
whose organisational boundary is unresolved or has moved, as every sibling renderer is.

`scope3_inventory_report` added only the Scope 3 completeness and scope-declaration gates.
Measured on the tree this was fixed on: with one Cat 6 hotel stay that no factor prices
beside a priced flight, the run was PARTIAL at 75% coverage and the statement was
disclosure_ready with blockers [], publishing Cat 6 at the flight alone while
IFRS S2 refused the same run. After a post-run upload (STALE) and a post-run change of
consolidation approach it stayed ready too.

The statement BODY still reads only what the run froze (the module's reproduction
contract); the gates beside it read the live state they exist to compare against, as
issb_s2_report's do. The claims stream's shared run-integrity gate was not on main when
this was written, so the checks follow issb_s2_report's.

Each case varies one cause against CTRL, which stays ready:
  flight 20,000 pkm long-haul economy x 0.1099972 kg/pkm = 2,199.944 kg in Cat 6.
"""
import pytest

from tests.report_gates_util import (  # noqa: F401  (fixtures)
    EQUITY, FLIGHT_LONG_KG_PER_PKM, METHOD, api, seeded)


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
    assert cat6["co2e_kg"] == pytest.approx(20000 * FLIGHT_LONG_KG_PER_PKM)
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


_NO_RECORDS = ("the run holds no activity records (0 of 0), so activity-data coverage "
               "cannot be measured")


def test_a_run_over_no_activity_record_is_refused_for_what_it_is(api):  # noqa: F811
    """Coverage is the share of the run's activity records priced. A run over none
    published 0 of 0 as 0.0%, and every renderer refused it with "resolve unmapped/errored
    activities or document exclusions": activities this organisation does not have.

    Still refused, because the Scope 1 and 2 figures each report shows (the Scope 3
    statement's materiality terms included) are an absence of data, not a measured zero;
    but for that reason. The organisation holds one PCAF position (1,000,000 /
    10,000,000 x (500 + 100) t = 60 t in Cat 15) and no activity record at all."""
    org = api.org("BankOnly")
    org.consolidate()
    org.ok(org.post("/finance/positions", investee_name="Investee plc",
                    asset_class="listed_equity", currency="GBP", outstanding_amount=1_000_000,
                    attribution_denominator=10_000_000, investee_scope1_tco2e=500,
                    investee_scope2_tco2e=100, data_quality_score=3, as_of_date="2025-12-31"))
    p = org.period()
    org.screen(p, included=(15,))
    org.ok(org.post("/scope3/declarations", {"method_description": METHOD},
                    reporting_period_id=p, category=15, status="included",
                    gross_exposure_total=1_000_000, gross_exposure_currency="GBP"))
    run = org.ok(org.post("/calculate/run", reporting_period_id=p,
                          include_financed="true"))["run"]["id"]
    s = org.ok(org.get("/results/summary", run_id=run))
    assert (s["coverage"]["activities_total"], s["coverage"]["coverage_pct"]) == (0, None)
    assert not s.get("partial")
    inv = org.report("scope3_inventory", run_id=run)
    assert inv["scope3"]["categories"]["15"]["financed_emissions"]["tco2e"] == \
        pytest.approx(60.0)
    terms = inv["scope3"]["completeness"]["materiality"]["terms"]
    assert (terms["scope1_tco2e"], terms["scope2_location_tco2e"]) == (0.0, 0.0)
    words = set()
    for key, params, ready in (
            ("scope3_inventory", {}, "disclosure_ready"),
            ("issb_s2", {}, "disclosure_ready"),
            ("sb253", {"assurance_level": "limited"}, "filing_ready"),
            ("cdp", {}, "submission_ready"),
            ("gri", {}, "disclosure_ready"),
            ("esrs_e1", {"net_revenue_millions": 10, "revenue_period_days": 365},
             "disclosure_ready"),
            ("secr", {}, "disclosure_ready")):
        r = org.report(key, run_id=run, **params)
        said = [b for b in r["blockers"] if b.startswith(_NO_RECORDS)]
        assert len(said) == 1, (key, r["blockers"])
        words.add(said[0])
        assert "an absence of data, not a measured zero" in said[0], said[0]
        assert not any(b.startswith("coverage is") for b in r["blockers"]), (key, r["blockers"])
        assert r[ready] is False, key
    # One rule, so one sentence; EcoVadis lists the same one as a Results gap.
    assert len(words) == 1, words
    gaps = org.report("ecovadis", run_id=run)["pillars"]["results"]["gaps"]
    assert [g for g in gaps if "coverage" in g] == sorted(words), gaps

"""CSDDD Article 22 climate transition-plan CARBON INPUTS readiness map.

CSDDD is a due-diligence process directive; the platform touches only the Art 22 carbon
inputs. These tests pin: readiness requires BOTH a sound GHG inventory (ISSB S2) and a sound,
1.5°C-aligned science-based target (SBTi); the loud out-of-scope framing; that a target which
merely exists but is not ambitious is NOT ready; graceful no-target handling; tenant isolation;
and that no bare whole-directive 'ready' flag is ever published.
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from app.database import Base
from app import main as main_mod
from app.models import Organisation, EmissionFactor, ActivityRecord, EmissionsTarget
from app.services.calc import compute_co2e
from app.reports.csddd import csddd_report


def _org(db, name="DueDilCo"):
    o = Organisation(name=name); db.add(o); db.commit(); db.refresh(o)
    return o


def _factor(db, category, unit, value):
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024, category=category,
                       subcategory="", unit=unit, gwp_set="AR6", value=value)
    db.add(f); db.commit(); db.refresh(f)
    return f


def _activity(db, org_id, factor_id, category, qty, unit):
    a = ActivityRecord(organisation_id=org_id, date="2025-01-01", category=category,
                       subcategory="", description="", quantity=qty, unit=unit, geo="GB",
                       factor_id=factor_id)
    db.add(a); db.commit(); db.refresh(a)
    return a


def _ready_org(db):
    """Org with a disclosure-ready run (electricity + gas + screened waste)."""
    from tests.scope3_util import ready_run
    org = _org(db)
    _activity(db, org.id, _factor(db, "electricity", "kWh", 0.170).id, "electricity", 1200, "kWh")
    _activity(db, org.id, _factor(db, "gas", "kWh", 0.184).id, "gas", 800, "kWh")
    waste = _activity(db, org.id, _factor(db, "waste", "kg", 0.480).id, "waste", 250, "kg")
    waste.ghgp_category = 5
    db.commit()
    run, _period = ready_run(db, org.id)
    return org, run


def _target(db, org_id, base_run_id, reduction_pct=0.42, base_year=2025, target_year=2035):
    t = EmissionsTarget(organisation_id=org_id, name="NT", target_type="near_term",
                        scope_coverage="1+2", base_run_id=base_run_id, base_year=base_year,
                        target_year=target_year, target_reduction_pct=reduction_pct,
                        ambition="1.5C")
    db.add(t); db.commit(); db.refresh(t)
    return t


def test_both_inputs_ready(db):
    org, run = _ready_org(db)
    t = _target(db, org.id, run.id)                        # 42% over 10y -> 1.5C-aligned
    r = csddd_report(db, org.id, run_id=run.id, target_id=t.id)
    inv = r["article_22_carbon_inputs"]["ghg_inventory"]
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert inv["ready"] is True and inv["ghg_emissions_tco2e"] is not None
    assert tgt["present"] is True and tgt["ready"] is True and tgt["meets_1p5c_minimum"] is True
    assert r["climate_transition_plan_carbon_inputs_ready"] is True


def test_scope_is_loud_and_no_bare_ready_flag(db):
    org, run = _ready_org(db)
    r = csddd_report(db, org.id, run_id=run.id)
    assert "NOT the transition plan" in r["report_scope"]
    assert "due-diligence process" in r["report_scope"]
    assert "disclosure_ready" not in r                     # no misreadable whole-directive flag
    assert len(r["not_produced"]) >= 6


def test_no_target_means_inputs_not_ready(db):
    org, run = _ready_org(db)
    r = csddd_report(db, org.id, run_id=run.id)             # no target_id
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert tgt["present"] is False and tgt["ready"] is False
    assert "NO emissions target" in tgt["note"]
    assert r["climate_transition_plan_carbon_inputs_ready"] is False


def test_unambitious_target_is_not_ready(db):
    """Art 22 requires 1.5°C alignment: a target that merely exists but misses the minimum
    ambition is NOT a ready Art 22 input, even with a sound inventory."""
    org, run = _ready_org(db)
    weak = _target(db, org.id, run.id, reduction_pct=0.05)  # 5% over 10y -> not 1.5C
    r = csddd_report(db, org.id, run_id=run.id, target_id=weak.id)
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert tgt["present"] is True
    assert tgt["meets_1p5c_minimum"] is False
    assert tgt["ready"] is False
    assert r["climate_transition_plan_carbon_inputs_ready"] is False


def test_wb2c_target_is_not_1p5c_aligned(db):
    """A well-below-2°C target clears its OWN 2.5%/yr floor, but Art 22 requires 1.5°C (4.2%/yr).
    A WB2C target below the 1.5°C floor must NOT read as meeting the 1.5°C minimum or as ready."""
    org, run = _ready_org(db)
    # 30% over 10y = 3.0%/yr: clears WB2C (2.5%) but below the 1.5°C floor (4.2%)
    t = EmissionsTarget(organisation_id=org.id, name="WB2C", target_type="near_term",
                        scope_coverage="1+2", base_run_id=run.id, base_year=2025,
                        target_year=2035, target_reduction_pct=0.30, ambition="WB2C")
    db.add(t); db.commit(); db.refresh(t)
    r = csddd_report(db, org.id, run_id=run.id, target_id=t.id)
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert tgt["present"] is True
    assert tgt["meets_1p5c_minimum"] is False              # 3.0%/yr < 4.2%/yr, despite meeting WB2C
    assert tgt["ready"] is False
    assert r["climate_transition_plan_carbon_inputs_ready"] is False


def test_trajectory_placement_blocker_does_not_drag_input_readiness(db):
    """A sound, 1.5°C-aligned target + a sound inventory stay READY even when a supplementary
    trajectory cannot be placed (e.g. current_year before the base year) — that is a pathway
    issue, not a carbon-input readiness issue."""
    org, run = _ready_org(db)
    t = _target(db, org.id, run.id)                        # sound 1.5°C target, base_year 2025
    r = csddd_report(db, org.id, run_id=run.id, target_id=t.id, current_year=2024)  # < base year
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert tgt["ready"] is True                            # trajectory blocker does not drag readiness
    assert r["climate_transition_plan_carbon_inputs_ready"] is True
    assert any("before the base year" in b for b in tgt["blockers"])   # surfaced for transparency
    assert tgt["blockers_note"] is not None


def test_target_ready_without_current_year(db):
    """Passing a run for the inventory but no current_year must NOT spuriously block the target
    (SBTi errors on a current run with no year — csddd must not forward it in that case)."""
    org, run = _ready_org(db)
    t = _target(db, org.id, run.id)
    r = csddd_report(db, org.id, run_id=run.id, target_id=t.id)  # no current_year
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert tgt["ready"] is True                            # not blocked by a missing year
    assert not any("current_year" in b for b in tgt.get("blockers", []))


def test_inventory_not_ready_blocks(db):
    """An AR5 run is not ISSB-S2-ready; the inventory input is not ready and neither are the
    carbon inputs as a whole."""
    org = _org(db)
    _activity(db, org.id, _factor(db, "gas", "kWh", 0.184).id, "gas", 1000, "kWh")
    run5 = compute_co2e(db, org.id, gwp_set="AR5")
    t = _target(db, org.id, run5.id)
    r = csddd_report(db, org.id, run_id=run5.id, target_id=t.id)
    inv = r["article_22_carbon_inputs"]["ghg_inventory"]
    assert inv["ready"] is False and len(inv["blockers"]) > 0
    assert r["climate_transition_plan_carbon_inputs_ready"] is False


def test_tenant_isolation_on_target(db):
    org_a, run_a = _ready_org(db)
    org_b = _org(db, "B")
    t = _target(db, org_a.id, run_a.id)
    # org_b references org_a's target
    r = csddd_report(db, org_b.id, target_id=t.id)
    tgt = r["article_22_carbon_inputs"]["science_based_targets"]
    assert tgt["present"] is False
    assert any("not found" in b for b in tgt.get("blockers", []))


# --- endpoint ---

@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def override():
        d = Session()
        try:
            yield d
        finally:
            d.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    c = TestClient(main_mod.app)
    key = c.post("/organisations", params={"name": "DueDilCo"}).json()["api_key"]
    yield c, {"X-API-Key": key}, Session
    main_mod.app.dependency_overrides.clear()


def test_endpoint_and_guidance(client):
    c, hdr, Session = client
    db = Session()
    org = db.query(Organisation).first()
    _activity(db, org.id, _factor(db, "electricity", "kWh", 0.170).id, "electricity", 1200, "kWh")
    run = compute_co2e(db, org.id, gwp_set="AR6")
    run_id = run.id
    db.close()
    resp = c.get("/reports/csddd", headers=hdr, params={"run_id": run_id})
    assert resp.status_code == 200
    body = resp.json()
    assert body["framework"].startswith("EU CSDDD")
    assert "article_22_carbon_inputs" in body
    assert body.get("guidance", {}).get("key") == "csddd"


def _api_run(c, Session, name, lines):
    """(headers, run_id) for a new org whose activities are `lines`, computed by the API
    with no Scope 3 screen."""
    r = c.post("/organisations", params={"name": name})
    assert r.status_code == 200, r.text
    hdr, org_id = {"X-API-Key": r.json()["api_key"]}, r.json()["id"]
    db = Session()
    for cat, unit, value, qty in lines:
        _activity(db, org_id, _factor(db, cat, unit, value).id, cat, qty, unit)
    db.close()
    r = c.post("/calculate/run", headers=hdr)
    assert r.status_code == 200, r.text
    return hdr, r.json()["run"]["id"]


def test_a_long_term_targets_alignment_reads_only_its_own_figures(client):
    """Art 22 alignment of a long-term target is its own depth (90% absolute) and year
    (no later than 2050). SBTi's meets_minimum also judges the base run's Scope 3 coverage
    now, and is None where that cannot be read: CSDDD read the None as 'not aligned' and
    a Scope 3 coverage failure as a 1.5°C failure. Gas 10,000 kWh x 0.184 = 1.84 t (S1);
    waste 1,000 kg x 0.5 = 0.5 t (S3); neither run's Scope 3 is screened."""
    c, _hdr, Session = client
    gas, waste = ("gas", "kWh", 0.184, 10_000), ("waste", "kg", 0.5, 1_000)

    def art22(hdr, run, year, pct):
        r = c.post("/targets", headers=hdr, params={
            "name": f"NZ {year} {pct}", "target_type": "net_zero", "base_run_id": run,
            "base_year": 2025, "target_year": year, "target_reduction_pct": pct,
            "scope_coverage": "1+2", "ambition": "1.5C"})
        assert r.status_code == 200, r.text
        r = c.get("/reports/csddd", headers=hdr,
                  params={"run_id": run, "target_id": r.json()["id"]})
        assert r.status_code == 200, r.text
        return r.json()["article_22_carbon_inputs"]["science_based_targets"]

    hdr, run = _api_run(c, Session, "NoScope3", [gas])
    t = art22(hdr, run, 2050, 0.90)
    assert t["ambition_assessment"]["meets_minimum"] is None        # C4 cannot be read
    assert t["meets_1p5c_minimum"] is True and t["ready"] is True, t

    hdr2, run2 = _api_run(c, Session, "WithScope3", [gas, waste])
    t2 = art22(hdr2, run2, 2050, 0.90)
    assert t2["ambition_assessment"]["criteria_failed"] == ["scope3_coverage"], t2
    assert t2["meets_1p5c_minimum"] is True and t2["ready"] is True, t2

    # Controls: each of the target's own figures still decides it.
    for year, pct in ((2050, 0.85), (2060, 0.95)):
        t3 = art22(hdr, run, year, pct)
        assert t3["meets_1p5c_minimum"] is False and t3["ready"] is False, (year, pct, t3)


def test_a_long_term_assessment_missing_a_criterion_is_not_alignment(db, monkeypatch):
    """Fail closed: a long-term assessment that does not carry the target-year result
    has not shown 1.5°C alignment. It is None (not shown), never True, and never ready."""
    import app.reports.csddd as csddd
    org = _org(db)
    for crit, want in (([{"id": "ambition", "met": True}], None),
                       ([{"id": "ambition", "met": True},
                         {"id": "long_term_target_year", "met": True}], True)):
        fake = {"target": {"id": 1}, "blockers": [], "ambition_assessment": {
            "target_type": "net_zero", "criteria": crit}}
        monkeypatch.setattr(csddd, "sbti_report", lambda *a, _f=fake, **k: _f)
        t = csddd.csddd_report(db, org.id, target_id=1)[
            "article_22_carbon_inputs"]["science_based_targets"]
        assert t["meets_1p5c_minimum"] is want, (crit, t)
        assert t["ready"] is (want is True), (crit, t)


def _near_term_csddd(c, hdr, run, pct):
    r = c.post("/targets", headers=hdr, params={
        "name": f"NT {pct}", "target_type": "near_term", "base_run_id": run,
        "base_year": 2025, "target_year": 2030, "target_reduction_pct": pct,
        "scope_coverage": "1+2", "ambition": "1.5C"})
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    r = c.get("/reports/csddd", headers=hdr, params={"run_id": run, "target_id": tid})
    assert r.status_code == 200, r.text
    sb = c.get("/reports/sbti", headers=hdr, params={"target_id": tid}).json()
    crit = {x["id"]: x for x in sb["ambition_assessment"]["criteria"]}
    return r.json()["article_22_carbon_inputs"]["science_based_targets"], crit


def test_a_near_term_rate_just_under_the_floor_is_not_aligned(client):
    """20.99% over 2025-2030 is 4.198%/yr. The published rate is rounded to 4 dp (0.042),
    and CSDDD compared the rounded figure: aligned and ready, while SBTi's own ambition
    criterion judged the same target below 4.2%/yr. One comparison for both."""
    c, _hdr, Session = client
    hdr, run = _api_run(c, Session, "JustUnder", [("gas", "kWh", 0.184, 10_000)])
    t, crit = _near_term_csddd(c, hdr, run, 0.2099)
    assert crit["ambition"]["met"] is False, crit["ambition"]
    assert t["meets_1p5c_minimum"] is False and t["ready"] is False, t
    # Control: 21% is exactly 4.2%/yr, at the floor for both.
    t2, crit2 = _near_term_csddd(c, hdr, run, 0.21)
    assert crit2["ambition"]["met"] is True, crit2["ambition"]
    assert t2["meets_1p5c_minimum"] is True and t2["ready"] is True, t2


def test_a_named_target_that_is_not_found_is_not_a_no(client):
    """A target_id that is missing, or another tenant's, read as 'not aligned'. Nothing was
    judged: the alignment is unknown, with the reason, and the two ids answer alike."""
    c, _hdr, Session = client
    hdr, run = _api_run(c, Session, "Asker", [("gas", "kWh", 0.184, 10_000)])
    hdr2, run2 = _api_run(c, Session, "Other", [("gas", "kWh", 0.184, 10_000)])
    theirs = c.post("/targets", headers=hdr2, params={
        "name": "theirs", "target_type": "near_term", "base_run_id": run2, "base_year": 2025,
        "target_year": 2030, "target_reduction_pct": 0.42, "scope_coverage": "1+2",
        "ambition": "1.5C"}).json()["id"]
    seen = []
    for tid in (theirs, theirs + 1000):
        r = c.get("/reports/csddd", headers=hdr, params={"run_id": run, "target_id": tid})
        assert r.status_code == 200, r.text
        t = r.json()["article_22_carbon_inputs"]["science_based_targets"]
        assert t["present"] is False and t["ready"] is False, t
        assert t["meets_1p5c_minimum"] is None, f"an unread target read as not aligned: {t}"
        assert "not found" in (t.get("meets_1p5c_reason") or ""), t
        seen.append({k: v for k, v in t.items() if k != "blockers"})
    assert seen[0] == seen[1]

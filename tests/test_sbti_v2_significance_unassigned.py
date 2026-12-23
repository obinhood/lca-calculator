"""SBTi V2 significance counts every Scope 3 tonne and only the categories screened.

Two ways the C5.7 / C14.1 answer was built on an absence, each driven here through the
real app over a run the real engine computed:

  * a Scope 3 line with no GHGP category (car travel, which the engine will not guess
    between Cat 6 and Cat 7) left the categories 1-14 denominator, so the run's largest
    category was reported at 0% and dropped from the required target boundary;
  * a category the run's frozen screen never decided on (frozen 'undeclared', or
    declared 'not_measured') counted as inventoried, because every run freezes fifteen
    rows and the report read the rows rather than their status.

Figures, from the factors below: waste 10,000 kg x 0.5 = 5.0 t (Cat 5), flight
10,000 km x 0.1 = 1.0 t (Cat 6), car 100,000 km x 0.2 = 20.0 t (Cat 6 or Cat 7).
"""
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import ActivityRecord, EmissionFactor, RunScope3Declaration

JUST = ("Screened against the 2025 procurement ledger and site register: the organisation "
        "has no activity of this kind anywhere in its boundary.")
METHOD = ("Activity data from the waste contractor's weighbridge tickets and the travel "
          "agent's booking export, priced with the period's factors.")
LINES = {"waste": ("kg", 0.5, 10_000), "flight": ("km", 0.1, 10_000),
         "car": ("km", 0.2, 100_000), "gas": ("kWh", 0.184, 10_000),     # gas: Scope 1
         "water": ("m3", 1.0, 100)}
SEVEN = ("size", "influence", "risk", "stakeholders", "outsourcing", "sector_guidance",
         "other")


def _not_material(estimate_t):
    """A screened exclusion: an estimate, a 1% threshold and all seven criteria."""
    return ({"status": "not_material", "screening_estimate_tco2e": estimate_t,
             "materiality_threshold_pct": 1.0,
             "criteria_json": json.dumps({k: {"met": False, "note": "low"} for k in SEVEN})},
            {"justification": JUST})


@pytest.fixture
def app_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        yield TestClient(main_mod.app), Session
    finally:
        main_mod.app.dependency_overrides.clear()


def _run(app_db, name, lines=("waste", "flight", "car"), assign=None, others="not_applicable",
         included=(5, 6, 7), overrides=None):
    """(headers, run_id): `lines` seeded, `assign` {activity category: GHGP category} set
    through the API, the screen declared through the API (`overrides` replaces one
    category's declaration: {category: (params, body)}), the run computed by the API."""
    c, Session = app_db
    r = c.post("/organisations", params={"name": name})
    assert r.status_code == 200, r.text
    hdr, org_id = {"X-API-Key": r.json()["api_key"]}, r.json()["id"]
    s = Session()
    for cat in lines:
        unit, value, qty = LINES[cat]
        f = EmissionFactor(source="T", version="1", geography="GB", year=2024, category=cat,
                           subcategory="", unit=unit, gwp_set="AR6", value=value)
        s.add(f); s.commit(); s.refresh(f)
        s.add(ActivityRecord(organisation_id=org_id, date="2025-06-01", category=cat,
                             subcategory="", description="", quantity=qty, unit=unit,
                             geo="GB", factor_id=f.id))
    s.commit(); s.close()
    for cat, ghgp in {"waste": 5, **(assign or {})}.items():
        r = c.post("/activities/ghgp-categories", headers=hdr,
                   params={"category": cat, "ghgp_category": ghgp})
        assert r.status_code == 200, r.text
    fy = c.post("/reporting_periods", headers=hdr, params={
        "label": "FY25", "start_date": "2025-01-01", "end_date": "2025-12-31"}).json()["id"]
    for cat in range(1, 16):
        if cat in included:
            p, body = {"status": "included"}, {"method_description": METHOD}
        elif others is None:
            continue                       # never screened: frozen as 'undeclared'
        else:
            p, body = {"status": others}, {"justification": JUST}
        p, body = (overrides or {}).get(cat, (p, body))
        r = c.post("/scope3/declarations", headers=hdr,
                   params={"reporting_period_id": fy, "category": cat, **p}, json=body)
        assert r.status_code == 200, (cat, r.text)
    r = c.post("/calculate/run", headers=hdr, params={"reporting_period_id": fy})
    assert r.status_code == 200, r.text
    return hdr, r.json()["run"]["id"]


def _report(app_db, hdr, **params):
    r = app_db[0].get("/reports/sbti_v2", headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# --- T6: a Scope 3 line with no category is unplaced tonnage, not zero ------------------

def test_unassigned_scope3_tonnage_suspends_significance(app_db):
    hdr, run = _run(app_db, "CarUnassigned")
    j = _report(app_db, hdr, run_id=run)
    sig = j["significance"]
    # Without the car: 5.0 + 1.0 = 6.0 t, Cat 5 at 83.33%, Cat 6 at 16.67%, both
    # "significant" — and the 20 t the run holds in Cat 6 or 7 at 0%.
    assert sig["determinable"] is False, f"significance over a denominator missing 20 t: {sig}"
    assert sig["denominator_tco2e"] is None
    assert sig["significant"] == [] and sig["shares"] == {}
    assert sig["unassigned_scope3_tco2e"] == pytest.approx(20.0)
    assert sig["unassigned_scope3_lines"] == 1
    assert sig["unassigned_scope3_by_source"] == {"ambiguous_unassigned": 1}
    assert sig["unassigned_scope3_candidates"] == {"car": [6, 7]}
    assert "20" in sig["reason"] and "car" in sig["reason"]
    # The verdict built on it falls with it.
    assert j["target_boundary"]["determinable"] is False
    assert j["target_boundary"]["conformant"] is False


def test_the_same_tonnage_assigned_is_counted(app_db):
    """Control: the one cause varied is the car line's category."""
    hdr, run = _run(app_db, "CarAssigned", assign={"car": 7})
    sig = _report(app_db, hdr, run_id=run)["significance"]
    assert sig["determinable"] is True, sig
    # 5.0 + 1.0 + 20.0 = 26.0 t; 5/26 = 19.2308%, 1/26 = 3.8462%, 20/26 = 76.9231%.
    assert sig["denominator_tco2e"] == pytest.approx(26.0)
    assert sig["shares"]["5"] == pytest.approx(19.2308)
    assert sig["shares"]["6"] == pytest.approx(3.8462)
    assert sig["shares"]["7"] == pytest.approx(76.9231)
    assert sig["significant"] == [5, 7]
    assert "unassigned_scope3_tco2e" not in sig


def test_recalculation_is_not_answered_over_a_refused_significance(app_db):
    """C8.3's crossing test runs only when both significance results are determinable, so
    a refusal yielded zero triggers and the block stamped 'no recalculation is due'. The
    refusal withholds that test alone (a per-scope trigger would still decide), so with
    nothing firing the answer is None, and the reason is named."""
    hdr, run = _run(app_db, "CarUnassignedRecalc")
    rec = _report(app_db, hdr, run_id=run, base_run_id=run)["recalculation"]
    assert rec["determinable"] is False, f"C8.3 answered over a refused significance: {rec}"
    assert "recalculation_required" in rec and rec["recalculation_required"] is None, rec
    assert rec.get("significance_crossing", {}).get("tested") is False, rec
    assert any("significance" in b for b in rec["blockers"]), rec["blockers"]
    # Control: the assigned run compares with itself and is answered.
    hdr2, run2 = _run(app_db, "CarAssignedRecalc", assign={"car": 7})
    rec2 = _report(app_db, hdr2, run_id=run2, base_run_id=run2)["recalculation"]
    assert rec2["determinable"] is True and rec2["recalculation_required"] is False, rec2


@pytest.mark.parametrize("cat3", ["not_material", "not_applicable"])
def test_a_screened_inventory_with_no_scope3_crosses_nothing(app_db, cat3):
    """Every category screened out and nothing measured in them: no category is
    significant in either year, a comparison C8.3 can make. It was refused as
    'significance cannot be determined', so a company with no value chain could never be
    told that no recalculation is due. Only over a screen the completeness gate accepts:
    Cat 3 declared not applicable beside a gas bill is refused (B9, upstream fuel
    exists), and a zero over a refused screen is not a measurement."""
    hdr, run = _run(app_db, f"NoValueChain{cat3}", lines=("gas",), included=(),
                    overrides={3: _not_material(0.001)} if cat3 == "not_material" else None)
    rec = _report(app_db, hdr, run_id=run, base_run_id=run)["recalculation"]
    if cat3 == "not_material":
        assert rec["determinable"] is True and rec["recalculation_required"] is False, rec
        assert rec.get("significance_crossing") == {"tested": True, "blockers": []}, rec
    else:
        assert rec["determinable"] is False and rec["recalculation_required"] is None, rec
        assert any("completeness gate" in b for b in rec["blockers"]), rec["blockers"]


# --- the sibling: a category the screen never decided on is not measured at zero --------

@pytest.mark.parametrize("others", [None, "not_measured"])
def test_a_category_never_decided_is_not_inventoried(app_db, others):
    hdr, run = _run(app_db, f"Undecided{others}", lines=("waste",), included=(5,),
                    others=others)
    sig = _report(app_db, hdr, run_id=run)["significance"]
    assert sig["determinable"] is False, (
        f"categories frozen {others or 'undeclared'} were read as measured at zero: {sig}")
    assert sig["categories_not_inventoried"] == [c for c in range(1, 15) if c != 5]
    assert sig["denominator_tco2e"] is None


def test_a_screen_that_decided_every_category_is_answered(app_db):
    """Control: the same run with the other thirteen declared not applicable."""
    hdr, run = _run(app_db, "AllDecided", lines=("waste",), included=(5,))
    sig = _report(app_db, hdr, run_id=run)["significance"]
    assert sig["determinable"] is True, sig
    assert sig["denominator_tco2e"] == pytest.approx(5.0)      # 10,000 kg x 0.5
    assert sig["significant"] == [5] and sig["shares"]["5"] == pytest.approx(100.0)


def test_a_run_with_no_frozen_screen_keeps_the_legacy_reading(app_db):
    """The anti-cliff stays: a run computed before screens were frozen has no rows, and is
    answered on its lines with the caveat, not retroactively refused."""
    hdr, run = _run(app_db, "Legacy", lines=("waste",), included=(5,))
    s = app_db[1]()
    s.query(RunScope3Declaration).filter(RunScope3Declaration.run_id == run).delete()
    s.commit(); s.close()
    j = _report(app_db, hdr, run_id=run)
    assert j["significance"]["determinable"] is True, j["significance"]
    assert j["significance"]["significant"] == [5]
    assert "predates frozen Scope 3 declarations" in j["significance_basis"]


# --- a screen the completeness gate refuses decides nothing it got wrong ----------------

@pytest.mark.parametrize("case", ["included_without_lines", "exclusion_over_its_threshold"])
def test_a_screen_the_completeness_gate_refuses_is_not_a_significance_basis(app_db, case):
    """Waste is 10,000 kg x 0.5 = 5.0 t in Cat 5. Cat 1 is declared INCLUDED with no line
    under it (B8), or excluded as not material on a 100 t estimate against a 1% threshold
    of a 105 t screened inventory (B6b, material by the preparer's own test). Either way
    Cat 1 counted as decided, so as measured at zero: Cat 5 took a 100% share and Cat 1
    left the C14.1 boundary, over a run GET /reports/scope3_inventory refuses. Each
    control varies only the cause."""
    if case == "included_without_lines":
        bad = dict(lines=("waste",), included=(1, 5))
        good = dict(lines=("waste", "water"), included=(1, 5), assign={"water": 1})
        finding = "category 1 declared INCLUDED but the run contains no emission lines"
    else:
        bad = dict(lines=("waste",), included=(5,), overrides={1: _not_material(100.0)})
        good = dict(lines=("waste",), included=(5,), overrides={1: _not_material(0.001)})
        finding = "category 1 (" 
    hdr, run = _run(app_db, f"Refused{case}", **bad)
    gate = app_db[0].get("/reports/scope3_inventory", headers=hdr,
                         params={"run_id": run}).json()["blockers"]
    assert any(b.startswith(finding) for b in gate), gate
    j = _report(app_db, hdr, run_id=run)
    sig = j["significance"]
    assert sig["determinable"] is False, f"significance over a refused screen: {sig}"
    assert sig["denominator_tco2e"] is None and sig["significant"] == [], sig
    assert any(b.startswith(finding) for b in sig.get("scope3_screen_blockers") or []), sig
    assert "completeness gate" in sig["reason"], sig["reason"]
    assert j["target_boundary"]["determinable"] is False
    hdr2, run2 = _run(app_db, f"Accepted{case}", **good)
    sig2 = _report(app_db, hdr2, run_id=run2)["significance"]
    assert sig2["determinable"] is True, sig2

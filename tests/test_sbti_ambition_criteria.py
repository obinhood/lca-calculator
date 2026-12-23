"""GET /reports/sbti judges a target against the SBTi criteria it cites, one by one.

`meets_minimum` used to be one test: the target's linear rate against the floor of the
ambition LABEL it was given. So a well-below-2°C Scope 1+2 target passed at 2.5%/yr, a
3-year or a 20-year "near-term" target passed, a 2010 base year passed, a long-term
target to 2060 passed, and a company whose Scope 3 is most of its footprint passed with
a Scope 1+2 target alone. Each is refused by a numbered criterion in the SBTi documents
(pypdf extracts of refs/sbti_nt.pdf and refs/cnzs.pdf):

  Corporate Near-Term Criteria V5.3.1
    C4   relevant Scope 3 >= 40% of S1+2+3 must be in near-term targets
    C13  near-term targets cover 5 to 10 years from the date SUBMITTED; base year no
         earlier than 2015 (R5: more than 10 years is a long-term target;
         R7: a 2030 target year is exempt from the 5-10 year window)
    C15/C16  S1+2 at a minimum of 1.5°C;  C18  S3 at a minimum of well-below 2°C;
    C20 fn 23  a combined target's S1+2 portion at 1.5°C, its S3 portion at WB2C;
    fn 27  target boundary coverage is met company-wide, not target by target
  Corporate Net-Zero Standard Criteria V1.3.1
    C4   all relevant Scope 3 categories in long-term targets;  C16  base year >= 2015;
    C17  long-term target year no later than 2050

Every figure here is hand-derived: gas 10,000 kWh x 0.184 = 1,840 kg (Scope 1);
waste x 0.5 kg/kg (Scope 3, Cat 5).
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
from app.models import ActivityRecord, EmissionFactor

JUST = ("Screened against the period's procurement ledger and site register: the "
        "organisation has no activity of this kind anywhere in its boundary.")
METHOD = "Weighbridge tickets from the waste contractor, priced with the period's factor."
SEVEN = ("size", "influence", "risk", "stakeholders", "outsourcing", "sector_guidance",
         "other")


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


def _org(app_db, name, waste_kg, year=2025, screened=True, lines=(), assign=None,
         overrides=None):
    """(headers, base_run_id): gas 1,840 kg S1 plus `waste_kg` x 0.5 kg S3 in `year`.

    `lines` adds (category, unit, factor, quantity) activities, `assign` maps an activity
    category to the GHGP category set through the API, and `overrides` replaces one
    category's declaration: {category: (params, body)}."""
    c, Session = app_db
    r = c.post("/organisations", params={"name": name})
    assert r.status_code == 200, r.text
    hdr, org_id = {"X-API-Key": r.json()["api_key"]}, r.json()["id"]
    s = Session()
    for cat, unit, value, qty in (("gas", "kWh", 0.184, 10_000), ("waste", "kg", 0.5, waste_kg),
                                  *lines):
        f = EmissionFactor(source="T", version="1", geography="GB", year=2024, category=cat,
                           subcategory="", unit=unit, gwp_set="AR6", value=value)
        s.add(f); s.commit(); s.refresh(f)
        s.add(ActivityRecord(organisation_id=org_id, date=f"{year}-06-01", category=cat,
                             subcategory="", description="", quantity=qty, unit=unit,
                             geo="GB", factor_id=f.id))
    s.commit(); s.close()
    for cat, ghgp in {"waste": 5, **(assign or {})}.items():
        assert c.post("/activities/ghgp-categories", headers=hdr,
                      params={"category": cat, "ghgp_category": ghgp}).status_code == 200
    fy = c.post("/reporting_periods", headers=hdr, params={
        "label": f"FY{year}", "start_date": f"{year}-01-01",
        "end_date": f"{year}-12-31"}).json()["id"]
    for cat in range(1, 16) if screened else ():
        p, body = {"status": "not_applicable"}, {"justification": JUST}
        if cat == 5:
            p, body = {"status": "included"}, {"method_description": METHOD}
        elif cat == 3:      # upstream energy exists wherever fuel is burnt (rule B9)
            p = {"status": "not_material", "screening_estimate_tco2e": 0.001,
                 "materiality_threshold_pct": 1.0,
                 "criteria_json": json.dumps({k: {"met": False, "note": "low"}
                                              for k in SEVEN})}
        p, body = (overrides or {}).get(cat, (p, body))
        r = c.post("/scope3/declarations", headers=hdr,
                   params={"reporting_period_id": fy, "category": cat, **p}, json=body)
        assert r.status_code == 200, (cat, r.text)
    r = c.post("/calculate/run", headers=hdr, params={"reporting_period_id": fy})
    assert r.status_code == 200, r.text
    return hdr, r.json()["run"]["id"]


def _target(app_db, hdr, run, *, base_year=2025, target_year, pct, coverage="1+2",
            ambition="1.5C", target_type="near_term"):
    r = app_db[0].post("/targets", headers=hdr, params={
        "name": f"{target_type} {coverage} {base_year}-{target_year} {pct}",
        "target_type": target_type, "base_run_id": run, "base_year": base_year,
        "target_year": target_year, "target_reduction_pct": pct,
        "scope_coverage": coverage, "ambition": ambition})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _assess(app_db, hdr, target_id, **params):
    r = app_db[0].get("/reports/sbti", headers=hdr,
                      params={"target_id": target_id, **params})
    assert r.status_code == 200, r.text
    aa = r.json()["ambition_assessment"]
    assert aa.get("criteria"), f"no named criterion results, only one label-relative test: {aa}"
    return aa, {c["id"]: c for c in aa["criteria"]}


# Scope 3 share of the base run: 500 / (1,840 + 500) = 21.37% under C4's 40%;
# 5,000 / (1,840 + 5,000) = 73.10% over it.
LIGHT, HEAVY = 1_000, 10_000


def test_the_control_target_meets_every_criterion(app_db):
    """1.5°C, S1+2, 2025 -> 2030 (R7), 21% = 4.2%/yr, Scope 3 at 21.37%: met."""
    hdr, run = _org(app_db, "Control", LIGHT)
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21))
    assert aa["meets_minimum"] is True, aa
    assert set(crit) == {"base_year", "near_term_timeframe", "ambition", "declared_ambition",
                         "scope3_coverage"}
    assert all(c["met"] is True for c in crit.values()), crit
    assert crit["scope3_coverage"]["scope3_share_pct"] == pytest.approx(21.3675)
    assert "R7" in crit["near_term_timeframe"]["clause"]


def test_scope_1_2_below_1_5c_fails_c15(app_db):
    """WB2C on S1+2: 25% over 10 years = 2.5%/yr, under the 4.2%/yr 1.5°C floor."""
    hdr, run = _org(app_db, "WB2C", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2035, pct=0.25, ambition="WB2C")
    aa, crit = _assess(app_db, hdr, tid, submission_year=2026)
    assert aa["meets_minimum"] is False, aa
    assert crit["ambition"]["met"] is False
    assert crit["ambition"]["minimum_annual_rate"] == pytest.approx(0.042)
    assert "C15" in crit["ambition"]["clause"]
    assert crit["near_term_timeframe"]["met"] is True       # 2035 - 2026 = 9 years
    assert "C15" in aa["criterion"]


def test_scope_3_alone_is_held_to_well_below_2c(app_db):
    """C18: the same 2.5%/yr on a Scope-3-only WB2C target meets its floor."""
    hdr, run = _org(app_db, "S3Only", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2030, pct=0.125, coverage="3",
                  ambition="WB2C")                          # 12.5% / 5 = 2.5%/yr
    aa, crit = _assess(app_db, hdr, tid)
    assert crit["ambition"]["met"] is True, crit["ambition"]
    assert crit["ambition"]["minimum_annual_rate"] == pytest.approx(0.025)
    assert crit["scope3_coverage"]["met"] is True and aa["meets_minimum"] is True, aa


def test_a_near_term_target_under_five_years_fails_c13(app_db):
    """2025 -> 2028 is 3 years from the base year, and a target is submitted no earlier
    than its base year, so it is at most 3 years from submission."""
    hdr, run = _org(app_db, "ThreeYear", LIGHT)
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2028, pct=0.15))
    assert crit["near_term_timeframe"]["met"] is False, crit["near_term_timeframe"]
    assert aa["meets_minimum"] is False


def test_a_twenty_year_near_term_target_is_a_long_term_target(app_db):
    """2045 - 2026 = 19 years from submission, over C13's 10; R5 makes it long-term."""
    hdr, run = _org(app_db, "TwentyYear", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2045, pct=0.84)    # 84% / 20 = 4.2%/yr
    aa, crit = _assess(app_db, hdr, tid, submission_year=2026)
    assert crit["near_term_timeframe"]["met"] is False, crit["near_term_timeframe"]
    assert "R5" in crit["near_term_timeframe"]["reason"]
    assert aa["meets_minimum"] is False
    # Unknown is not a pass: C13 counts from submission, which is not stored anywhere.
    aa2, crit2 = _assess(app_db, hdr, tid)
    assert crit2["near_term_timeframe"]["met"] is None, crit2["near_term_timeframe"]
    assert "submission_year" in crit2["near_term_timeframe"]["reason"]
    assert aa2["meets_minimum"] is None


def test_a_base_year_before_2015_fails_c13_and_c16(app_db):
    hdr, run = _org(app_db, "Base2014", LIGHT, year=2014)
    tid = _target(app_db, hdr, run, base_year=2014, target_year=2030, pct=0.70)
    aa, crit = _assess(app_db, hdr, tid)                    # 70% / 16 = 4.375%/yr
    assert crit["base_year"]["met"] is False, crit["base_year"]
    assert crit["ambition"]["met"] is True and aa["meets_minimum"] is False, aa


@pytest.mark.parametrize("target_type", ["long_term", "net_zero"])
def test_a_long_term_target_after_2050_fails_c17(app_db, target_type):
    hdr, run = _org(app_db, f"LT{target_type}", LIGHT)
    late = _target(app_db, hdr, run, target_year=2060, pct=0.95, coverage="1+2+3",
                   target_type=target_type)
    aa, crit = _assess(app_db, hdr, late)
    assert set(crit) == {"base_year", "long_term_target_year", "ambition", "scope3_coverage"}
    assert crit["long_term_target_year"]["met"] is False, crit
    assert crit["ambition"]["met"] is True                  # 95% >= 90%
    assert aa["meets_minimum"] is False
    ok = _target(app_db, hdr, run, target_year=2050, pct=0.90, coverage="1+2+3",
                 target_type=target_type)
    aa2, _ = _assess(app_db, hdr, ok)
    assert aa2["meets_minimum"] is True, aa2


def test_a_long_term_target_must_include_scope_3(app_db):
    """Net-Zero Standard C4: all relevant Scope 3 categories in long-term targets. The
    base run holds 0.5 t of Scope 3 and no long-term target covers it."""
    hdr, run = _org(app_db, "LTNoS3", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2050, pct=0.90, target_type="net_zero")
    aa, crit = _assess(app_db, hdr, tid)
    assert crit["scope3_coverage"]["met"] is False, crit["scope3_coverage"]
    assert aa["meets_minimum"] is False


def test_scope_3_over_40_percent_needs_a_scope_3_target(app_db):
    """73.10% of the base run is Scope 3 and the only near-term target is S1+2."""
    hdr, run = _org(app_db, "Heavy", HEAVY)
    s12 = _target(app_db, hdr, run, target_year=2030, pct=0.21)
    aa, crit = _assess(app_db, hdr, s12)
    assert crit["scope3_coverage"]["met"] is False, crit["scope3_coverage"]
    assert crit["scope3_coverage"]["scope3_share_pct"] == pytest.approx(73.0994)
    assert "C4" in crit["scope3_coverage"]["clause"]
    assert aa["meets_minimum"] is False
    # Coverage is company-wide (fn 27): a near-term Scope 3 target discharges it.
    s3 = _target(app_db, hdr, run, target_year=2030, pct=0.125, coverage="3",
                 ambition="WB2C")
    aa2, crit2 = _assess(app_db, hdr, s12)
    assert crit2["scope3_coverage"]["met"] is True, crit2["scope3_coverage"]
    assert s3 in crit2["scope3_coverage"]["covered_by_targets"]
    assert aa2["meets_minimum"] is True, aa2


def test_an_unscreened_scope_3_cannot_be_shown_under_40_percent(app_db):
    """21.37% measured, but no category was screened: what was never measured may be
    the larger part of Scope 3, so C4 cannot be passed on the lines alone."""
    hdr, run = _org(app_db, "Unscreened", LIGHT, screened=False)
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21))
    assert crit["scope3_coverage"]["met"] is None, crit["scope3_coverage"]
    assert aa["meets_minimum"] is None, aa
    # Over 40% is a failure however much more Scope 3 there is.
    hdr2, run2 = _org(app_db, "UnscreenedHeavy", HEAVY, screened=False)
    aa2, crit2 = _assess(app_db, hdr2, _target(app_db, hdr2, run2, target_year=2030,
                                               pct=0.21))
    assert crit2["scope3_coverage"]["met"] is False, crit2["scope3_coverage"]
    assert aa2["meets_minimum"] is False


def test_the_criteria_reach_the_compliance_checklist(app_db):
    """The checklist reads meets_minimum and names the criterion that failed."""
    hdr, run = _org(app_db, "Checklist", HEAVY)
    tid = _target(app_db, hdr, run, target_year=2030, pct=0.21)
    r = app_db[0].get("/compliance/sbti", headers=hdr, params={"target_id": tid})
    assert r.status_code == 200, r.text
    row = next(t for t in r.json()["thresholds"] if t["metric"].startswith("Target ambition"))
    assert row["status"] == "short", row
    assert "C4" in row["explanation"], row


def test_the_submission_year_reaches_the_checklist(app_db):
    """/compliance/sbti builds the report through the export builder, so that builder must
    pass submission_year on, or the checklist and the report disagree about one target."""
    hdr, run = _org(app_db, "ChecklistSubmission", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2045, pct=0.84)    # 84% / 20 = 4.2%/yr

    def row(**params):
        r = app_db[0].get("/compliance/sbti", headers=hdr,
                          params={"target_id": tid, **params})
        assert r.status_code == 200, r.text
        return next(t for t in r.json()["thresholds"]
                    if t["metric"].startswith("Target ambition"))

    assert row()["status"] == "not_assessable", row()        # C13 counts from submission
    late = row(submission_year=2026)                         # 2045 - 2026 = 19 years
    assert late["status"] == "short" and "C13" in late["explanation"], late


def test_a_target_four_years_from_submission_fails_c13(app_db):
    """With a submission year, fewer than 5 years to the target year fails C13. The target
    year is 2031, so R7 (a 2030 target year) does not exempt it: 6 years x 4.2% = 25.2%."""
    hdr, run = _org(app_db, "FourYears", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2031, pct=0.252)
    _, crit = _assess(app_db, hdr, tid, submission_year=2027)        # 2031 - 2027 = 4
    assert crit["near_term_timeframe"]["met"] is False, crit["near_term_timeframe"]
    assert crit["near_term_timeframe"]["years_from_submission"] == 4
    _, crit5 = _assess(app_db, hdr, tid, submission_year=2026)       # 2031 - 2026 = 5
    assert crit5["near_term_timeframe"]["met"] is True, crit5["near_term_timeframe"]
    _, unknown = _assess(app_db, hdr, tid)                           # 6 years from base
    assert unknown["near_term_timeframe"]["met"] is None
    # R7 exempts a 2030 target year from the window: 2027 -> 2030 is met.
    r7 = _target(app_db, hdr, run, target_year=2030, pct=0.21)
    _, crit_r7 = _assess(app_db, hdr, r7, submission_year=2027)
    assert crit_r7["near_term_timeframe"]["met"] is True, crit_r7["near_term_timeframe"]


@pytest.mark.parametrize("path", ["/reports/sbti", "/export/sbti", "/compliance/sbti"])
def test_a_submission_year_outside_the_targets_years_is_refused(app_db, path):
    """A target is submitted once its base-year inventory exists and before its target
    year. Outside that window C13 counted from a date that cannot be one: 3000 for a 2035
    target read as -965 years and failed, and 2031 for a 2030 target passed through R7."""
    hdr, run = _org(app_db, "Submission" + path.replace("/", "_"), LIGHT)
    y35 = _target(app_db, hdr, run, target_year=2035, pct=0.42)
    y30 = _target(app_db, hdr, run, target_year=2030, pct=0.21)
    c = app_db[0]
    for tid, sub in ((y35, 2024), (y35, 2035), (y35, 3000), (y30, 2031), (y30, 2030)):
        r = c.get(path, headers=hdr, params={"target_id": tid, "submission_year": sub})
        assert r.status_code == 400, (sub, r.status_code, r.text[:300])
        assert "submission_year" in r.json()["detail"], r.text
    for tid, sub in ((y35, 2025), (y35, 2034), (y30, 2029)):
        r = c.get(path, headers=hdr, params={"target_id": tid, "submission_year": sub})
        assert r.status_code == 200, (sub, r.text[:300])


def test_a_guessed_base_run_split_leaves_c4_open(db):
    """The scope split defines both halves of C4's share. On a run whose every category
    missed SCOPE_RULES, the whole inventory sits in Scope 3 by assumption: the share would
    read 100% and fail C4 on a guess. Control: the same sources under recognised names."""
    from app.models import EmissionsTarget
    from app.reports.sbti import sbti_report
    from tests.scope3_util import assumed_scope_run, declared_scope_run

    def c4(maker, name):
        org, run = maker(db, name=name)
        t = EmissionsTarget(organisation_id=org.id, name="NT", target_type="near_term",
                            base_run_id=run.id, base_year=2025, target_year=2030,
                            target_reduction_pct=0.21, scope_coverage="1+2", ambition="1.5C")
        db.add(t); db.commit(); db.refresh(t)
        aa = sbti_report(db, org.id, t.id)["ambition_assessment"]
        return aa, next(c for c in aa["criteria"] if c["id"] == "scope3_coverage")

    aa, guessed = c4(assumed_scope_run, "Guessed")
    assert guessed["met"] is None and "scope split" in guessed["reason"], guessed
    assert guessed["scope3_share_pct"] is None and aa["meets_minimum"] is None, aa
    aa2, declared = c4(declared_scope_run, "Declared")
    assert declared["met"] is True, declared
    assert aa2["meets_minimum"] is True, aa2


def test_a_label_shortfall_is_its_own_result_not_c18(app_db):
    """NT C18 holds Scope 3 to well-below 2°C: 30% over 10 years is 3.0%/yr, over its 2.5%
    floor. Labelled 1.5C, the same target is under that label's 4.2%/yr. The shortfall is
    against the target's own claim and is reported as its own result; C18 is met."""
    hdr, run = _org(app_db, "S3Label", LIGHT)
    tid = _target(app_db, hdr, run, target_year=2035, pct=0.30, coverage="3", ambition="1.5C")
    aa, crit = _assess(app_db, hdr, tid, submission_year=2026)      # 2035 - 2026 = 9 years
    assert crit["ambition"]["met"] is True, crit["ambition"]          # C18: 3.0 >= 2.5
    assert crit["ambition"]["minimum_annual_rate"] == pytest.approx(0.025)
    assert crit["declared_ambition"]["met"] is False, crit["declared_ambition"]
    assert crit["declared_ambition"]["label_floor"] == pytest.approx(0.042)
    assert aa["meets_minimum"] is False and aa["criteria_failed"] == ["declared_ambition"], aa
    assert "C18" not in aa["criterion"], aa["criterion"]
    # The rate the verdict asks for is the label's, so 3.0%/yr under it reconciles.
    assert aa["minimum_annual_rate"] == pytest.approx(0.042), aa
    # Control: labelled WB2C, the target claims only what C18 asks.
    wb = _target(app_db, hdr, run, target_year=2035, pct=0.30, coverage="3", ambition="WB2C")
    aa2, crit2 = _assess(app_db, hdr, wb, submission_year=2026)
    assert crit2["declared_ambition"]["met"] is True and aa2["meets_minimum"] is True, aa2
    assert aa2["minimum_annual_rate"] == pytest.approx(0.025), aa2


def test_the_checklist_note_and_guidance_name_every_clause_judged():
    """The checklist note and the SBTi guidance described only the 4.2%/yr floor and the 90%
    depth. Every clause the engine cites for a near-term and a long-term target is named."""
    import re
    from app.reports.compliance import THRESHOLDS
    from app.reports.framework_guidance import FRAMEWORKS
    from app.services.sbti import assess_ambition
    note = THRESHOLDS["sbti"][0]["note"]
    guide = " ".join(FRAMEWORKS["sbti"]["key_points"])
    cited = set()
    for args, kw in (((0.21, 2025, 2030, "1.5C"), {"scope_coverage": "1+2"}),
                     ((0.90, 2025, 2050, "1.5C"), {"target_type": "net_zero",
                                                   "scope_coverage": "1+2+3"})):
        for c in assess_ambition(*args, **kw)["criteria"]:
            m = re.search(r"\bC\d+\b", c["clause"])
            if m:
                cited.add(m.group(0))
    assert {"C4", "C13", "C14", "C15", "C16", "C17"} <= cited, cited
    for clause in sorted(cited):
        assert re.search(rf"\b{clause}\b", note), (clause, note)
        assert re.search(rf"\b{clause}\b", guide), (clause, guide)


def test_an_ambition_label_with_no_floor_is_not_a_pass(app_db):
    """POST /targets takes any ambition string. '2C' names no floor the platform holds,
    and the declared-floor test was skipped without a word: 21% over five years met every
    criterion. The label is judged as unreadable, and the verdict stays open."""
    hdr, run = _org(app_db, "UnknownLabel", LIGHT)
    aa, crit = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21,
                                            ambition="2C"))
    da = crit.get("declared_ambition")
    assert da is not None, f"a declared label went unjudged: {sorted(crit)}"
    assert da["met"] is None and "2C" in da["reason"], da
    assert aa["meets_minimum"] is None and aa["minimum_annual_rate"] is None, aa
    # Control: unlabelled, nothing is declared and nothing is skipped.
    aa2, crit2 = _assess(app_db, hdr, _target(app_db, hdr, run, target_year=2030, pct=0.21,
                                              ambition=""))
    assert "declared_ambition" not in crit2 and aa2["meets_minimum"] is True, aa2

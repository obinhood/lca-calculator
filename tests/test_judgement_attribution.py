"""Every human judgement names the authenticated principal who made it.

#114 recorded the principal on the mapping journal and #115 made "attributed" mean a
NAMED PERSON. The evidence pack then answered ISSA 5000's "who made each judgement" from
that journal alone, while a misstatement disposition, a Scope 3 exclusion, the
consolidation approach, an entity's control assertion, the resolution of an assuror's
finding and the opinion itself all named nobody — so a CLOSED read off the journal closed
a control over records it never looked at.

THE TESTS ACT THROUGH THE REAL ENDPOINTS, as a named person AND as a credential that names
nobody. Two earlier tests in this area passed for the wrong reason: one supplied
`actor="engine"` to the function it was checking, and one made its override with the
organisation key and so pinned the misleading verdict. Every positive case here has its
negative control beside it, and no test hands the code under test the actor it checks.
"""
import pytest

from app.models import (
    ActivityFinding, ActivityRecord, AssuranceEngagement, AssuranceFinding,
    EmissionFactor, Organisation, ReportingEntity, Scope3CategoryDeclaration,
)
from app.services.attribution import (
    IMPERSONAL, NAMED_PERSON, NO_ACTOR, JUDGEMENT_RECORDS, actor_kind,
    judgement_attribution,
)
from app.services.evidence_pack import _identity_gap

PERSON = "preparer@a.test"
GOOD_NOTE = "Traced to the source invoice; a credit note, correctly negative."


def _factor(db, value=0.2):
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh",
                       gwp_set="AR6", value=value, method_type="average_data")
    db.add(f); db.commit(); db.refresh(f)
    return f


def _act(db, org, factor, quantity=1000.0, description="metered"):
    a = ActivityRecord(organisation_id=org.id, date="2025-01-15",
                       category="electricity", subcategory="", description=description,
                       quantity=quantity, unit="kWh", geo="GB", factor_id=factor.id,
                       mapping_basis="exact", mapping_status="approved")
    db.add(a); db.commit(); db.refresh(a)
    return a


# --- the one definition -------------------------------------------------------------------

def test_only_a_named_user_is_a_person():
    assert actor_kind("user:p@a.test") == NAMED_PERSON
    for impersonal in ("org_key", "token:7", "engine"):
        assert actor_kind(impersonal) == IMPERSONAL, impersonal
    for nobody in (None, ""):
        assert actor_kind(nobody) == NO_ACTOR


# --- the pack's guard: an absent figure is NOT MEASURED, never a pass ----------------------

def _counts(**kw):
    base = {"judgements": 1, "by_a_named_person": 1, "by_an_impersonal_credential": 0,
            "no_actor_recorded": 0, "not_captured": {"activities": 0}, "by_record": []}
    base.update(kw)
    return base


def test_a_well_formed_measurement_closes():
    """The control for the refusals below: the same shape, complete, does close."""
    assert _identity_gap(_counts())["why_absent"].startswith("CLOSED")


@pytest.mark.parametrize("bad, why", [
    (None, "nothing supplied"),
    # The JOURNAL-ONLY dict #114 passed here. Its keys are `human_decisions` etc., so
    # `.get("judgements") or 0` would read it as zero judgements and serve NOT APPLICABLE
    # — a gate passing over a figure nobody measured.
    ({"human_decisions": 3, "attributed": 0, "unattributed": 3,
      "by_a_named_person": 0, "by_an_impersonal_credential": 3,
      "no_actor_recorded": 0}, "journal-only shape"),
    (_counts(judgements=None), "missing total"),
    (_counts(by_an_impersonal_credential=True), "a bool is not a count"),
    (_counts(not_captured=None), "uncaptured declarations not counted"),
    (_counts(not_captured={}), "uncaptured count absent"),
    (_counts(judgements=5), "kinds do not reconcile to the total"),
])
def test_an_unreadable_measurement_is_not_measured_never_closed(bad, why):
    text = _identity_gap(bad)["why_absent"]
    assert text.startswith("NOT MEASURED"), (why, text)


def test_an_organisation_with_no_judgement_is_not_applicable(db):
    """The empty-collection pass: nothing to attribute must not read as all attributed."""
    org = Organisation(name="Empty"); db.add(org); db.commit()
    att = judgement_attribution(db, org.id)
    assert att["judgements"] == 0 and att["not_captured"]["activities"] == 0
    assert _identity_gap(att)["why_absent"].startswith("NOT APPLICABLE")


def test_a_reopened_finding_does_not_keep_its_old_decider(db):
    """WHO disposed it is part of the disposition. When a superseded defect comes back,
    `screen` clears the reason, note and time — and must clear the decider, or the open
    finding names somebody for a judgement it no longer carries."""
    from app.services.screening import dispose, screen
    org = Organisation(name="Reopen"); db.add(org); db.commit()
    f = _factor(db)
    _act(db, org, f)
    bad = _act(db, org, f, quantity=-5.0, description="bad")
    screen(db, org.id)
    row = db.query(ActivityFinding).filter(
        ActivityFinding.check_code == "non_physical_quantity").one()
    assert dispose(db, org.id, row.id, status="accepted",
                   reason_code="accepted_immaterial", note=GOOD_NOTE,
                   actor="user:p@a.test")["disposed"]

    bad.quantity = 5.0; db.commit()
    screen(db, org.id)
    db.refresh(row)
    assert row.status == "superseded"
    assert row.disposition_actor == "user:p@a.test"     # superseded KEEPS its disposition

    bad.quantity = -5.0; db.commit()
    screen(db, org.id)
    db.refresh(row)
    assert row.status == "open"
    assert row.disposition_reason_code is None
    assert row.disposition_actor is None, row.disposition_actor
    assert row.disposition_actor_user_id is None
    rec = {r["record"]: r for r in judgement_attribution(db, org.id)["by_record"]}
    assert rec["misstatement_disposition"]["judgements"] == 0


# --- through the endpoints ----------------------------------------------------------------

class Env:
    pass


@pytest.fixture
def env():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from fastapi.testclient import TestClient
    from app.database import Base
    from app import main as main_mod

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
    c = TestClient(main_mod.app)
    e = Env()
    e.c, e.Session = c, Session
    key = c.post("/organisations", params={"name": "A"}).json()["api_key"]
    e.admin = {"X-API-Key": key}                      # the shared organisation key

    def token(label, scopes, user_id=None):
        params = {"label": label, "scopes": scopes}
        if user_id is not None:
            params["user_id"] = user_id
        r = c.post("/tokens", headers=e.admin, params=params).json()
        return {"X-API-Key": r["api_key"]}, r["id"]

    e.person_uid = c.post("/users", headers=e.admin,
                          json={"email": PERSON, "role": "member"}).json()["id"]
    e.person, _ = token("preparer", "write", e.person_uid)
    # A write credential with NO user behind it — a firm, a CI job. It names nobody.
    e.firm, e.firm_tid = token("consultancy", "write")
    auditor_uid = c.post("/users", headers=e.admin,
                         json={"email": "auditor@firm.test", "role": "auditor"}).json()["id"]
    e.auditor, _ = token("auditor", "read", auditor_uid)

    s = Session()
    org = s.query(Organisation).filter(Organisation.name == "A").one()
    e.org_id = org.id
    f = _factor(s)
    e.factor2 = _factor(s, 0.9).id
    e.act = _act(s, org, f).id
    _act(s, org, f, quantity=-5.0, description="bad")
    s.close()

    e.creds = {"person": e.person, "org_key": e.admin, "firm": e.firm}
    e.expect = {"person": f"user:{PERSON}", "org_key": "org_key",
                "firm": f"token:{e.firm_tid}"}
    yield e
    main_mod.app.dependency_overrides.clear()


def _row(e, model, rid):
    s = e.Session()
    try:
        return s.get(model, rid)
    finally:
        s.close()


def _engagement(e):
    run = e.c.post("/calculate/run", headers=e.admin).json()["run"]["id"]
    return e.c.post("/assurance/engagements", headers=e.admin,
                    params={"run_id": run, "standard": "ISSA_5000",
                            "level": "limited"}).json()["id"]


# Each makes ONE judgement of its kind with `who`, doing every non-judgement setup step
# with the organisation key. Returns (response, model, row id, actor column).

def _dispose(e, who):
    e.c.post("/activities/screen", headers=e.admin)
    fid = [f for f in e.c.get("/activities/findings", headers=e.admin).json()["findings"]
           if f["check_code"] == "non_physical_quantity"][0]["id"]
    r = e.c.post(f"/activities/findings/{fid}/dispose", headers=who,
                 params={"status": "accepted", "reason_code": "accepted_immaterial"},
                 json={"note": GOOD_NOTE})
    return r, ActivityFinding, fid, "disposition_actor"


def _scope3(e, who, declared_by=None):
    pid = e.c.post("/reporting_periods", headers=e.admin,
                   params={"label": "FY25", "start_date": "2025-01-01",
                           "end_date": "2025-12-31"}).json()["id"]
    body = {"justification": "The group grants no franchises anywhere, so category 14 "
                             "has no emissions source to report."}
    if declared_by is not None:
        body["declared_by"] = declared_by
    r = e.c.post("/scope3/declarations", headers=who,
                 params={"reporting_period_id": pid, "category": 14,
                         "status": "not_applicable"}, json=body)
    return r, Scope3CategoryDeclaration, (r.json() or {}).get("id"), "declared_actor"


def _consolidation(e, who):
    r = e.c.post("/organisations/consolidation", headers=who,
                 params={"approach": "operational_control"},
                 json={"reason": "We hold full authority to introduce and implement "
                                 "operating policies at every site we run."})
    return r, Organisation, e.org_id, "consolidation_approach_actor"


def _entity(e, who):
    r = e.c.post("/entities", headers=who,
                 params={"name": "Sub A", "accounting_category": "subsidiary",
                         "equity_share_pct": 100.0, "operational_control": True},
                 json={"control_rationale": "Wholly owned; we appoint the board."})
    return r, ReportingEntity, (r.json() or {}).get("id"), "declared_actor"


def _resolve(e, who):
    eid = _engagement(e)
    fid = e.c.post(f"/assurance/engagements/{eid}/findings", headers=e.admin,
                   params={"severity": "minor"},
                   json={"description": "Two March invoices are counted twice."}).json()["id"]
    r = e.c.post(f"/assurance/findings/{fid}/resolve", headers=who,
                 json={"resolution_note": "Duplicate removed and the run recomputed."})
    return r, AssuranceFinding, fid, "resolved_actor"


def _conclude(e, who):
    eid = _engagement(e)
    r = e.c.post(f"/assurance/engagements/{eid}/conclude", headers=who,
                 params={"opinion": "qualified"},
                 json={"opinion_note": "Scope 3 category 1 relies on spend factors."})
    return r, AssuranceEngagement, eid, "concluded_actor"


JUDGEMENTS = {
    "misstatement_disposition": _dispose,
    "scope3_screen": _scope3,
    "consolidation_approach": _consolidation,
    "boundary_entity": _entity,
    "assurance_finding_resolution": _resolve,
    "assurance_conclusion": _conclude,
}


def test_every_measured_record_kind_has_an_endpoint_test():
    """A judgement kind added to the measurement without a test below would be measured
    on faith. The journal's kind is covered by tests/test_mapping_audit.py."""
    measured = {k for k, _, _ in JUDGEMENT_RECORDS} - {"binding_decision"}
    assert measured == set(JUDGEMENTS)


@pytest.mark.parametrize("kind", JUDGEMENTS)
@pytest.mark.parametrize("cred", ["person", "org_key", "firm"])
def test_the_judgement_records_the_principal_that_made_it(kind, cred, env):
    r, model, rid, col = JUDGEMENTS[kind](env, env.creds[cred])
    assert r.status_code == 200, r.text
    row = _row(env, model, rid)
    assert getattr(row, col) == env.expect[cred], getattr(row, col)
    # The joinable id is set for a named user and ONLY for one.
    uid = getattr(row, col + "_user_id")
    assert uid == (env.person_uid if cred == "person" else None), uid


@pytest.mark.parametrize("kind", JUDGEMENTS)
def test_one_judgement_by_a_person_closes_and_the_same_by_a_credential_does_not(kind, env):
    """Positive case and negative control in one org per kind: the ONLY judgement the
    organisation holds is the one made here. A kind the measurement did not read would
    leave the gap NOT APPLICABLE in both halves, and a measurement that counted any
    credential as a person would close both."""
    JUDGEMENTS[kind](env, env.person)
    s = env.Session()
    try:
        att = judgement_attribution(s, env.org_id)
    finally:
        s.close()
    rec = {r["record"]: r for r in att["by_record"]}[kind]
    assert (rec["judgements"], rec["by_a_named_person"]) == (1, 1), rec
    gap = _identity_gap(att)
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]


@pytest.mark.parametrize("kind", JUDGEMENTS)
@pytest.mark.parametrize("cred", ["org_key", "firm"])
def test_a_credential_naming_nobody_keeps_the_gap_open(kind, cred, env):
    JUDGEMENTS[kind](env, env.creds[cred])
    s = env.Session()
    try:
        att = judgement_attribution(s, env.org_id)
    finally:
        s.close()
    rec = {r["record"]: r for r in att["by_record"]}[kind]
    assert rec["judgements"] == 1 and rec["by_a_named_person"] == 0, rec
    assert rec["by_an_impersonal_credential"] == 1, rec
    gap = _identity_gap(att)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "shared organisation key" in gap["why_absent"]
    assert kind in {r["record"] for r in gap["judgements_by_record"]}


@pytest.mark.parametrize("kind", JUDGEMENTS)
def test_a_read_only_credential_cannot_make_the_judgement(kind, env):
    """Moving these handlers from `current_org` to `current_principal` must not loosen
    write enforcement: an auditor's read token is refused, and nothing is recorded."""
    r, model, rid, col = JUDGEMENTS[kind](env, env.auditor)
    assert r.status_code == 403, (r.status_code, r.text)
    if rid is not None:
        row = _row(env, model, rid)
        assert row is None or getattr(row, col) is None


def test_a_typed_name_is_not_attribution(env):
    """`declared_by` is whatever the caller types. The shared key typing a person's name
    must record the shared key, and must not count as a person."""
    r, model, rid, col = _scope3(env, env.admin, declared_by="Jane Smith, CFO")
    assert r.status_code == 200, r.text
    row = _row(env, model, rid)
    assert row.declared_by == "Jane Smith, CFO"        # kept: it says who is accountable
    assert row.declared_actor == "org_key"             # ...but it is not who declared
    s = env.Session()
    try:
        att = judgement_attribution(s, env.org_id)
    finally:
        s.close()
    assert att["by_a_named_person"] == 0
    assert _identity_gap(att)["why_absent"].startswith("OPEN")


# The three activity-level declarations the platform does not attribute at all.
def _declare_scope(e):
    return e.c.post("/activities/scope", headers=e.person,
                    params={"scope": "2", "activity_ids": str(e.act)})


def _declare_category(e):
    return e.c.post("/activities/ghgp-categories", headers=e.person,
                    params={"category": "electricity", "ghgp_category": 3})


def _declare_entity(e):
    eid = _entity(e, e.person)[0].json()["id"]
    return e.c.post("/activities/entity", headers=e.person, params={"entity_id": eid})


@pytest.mark.parametrize("declare", [_declare_scope, _declare_category, _declare_entity],
                         ids=["scope", "ghgp_category", "entity"])
def test_a_declaration_nobody_can_attribute_keeps_the_gap_open(declare, env):
    """Made by a NAMED PERSON, and still OPEN: the platform records no actor for an
    activity's declared scope, GHGP category or entity, so it cannot say who made them.
    The control half is the same person's override, which on its own closes the gap."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    s = env.Session()
    try:
        before = _identity_gap(judgement_attribution(s, env.org_id))["why_absent"]
    finally:
        s.close()
    assert before.startswith("CLOSED"), before

    assert declare(env).status_code == 200
    s = env.Session()
    try:
        att = judgement_attribution(s, env.org_id)
    finally:
        s.close()
    assert att["not_captured"]["activities"] >= 1, att["not_captured"]
    assert att["by_a_named_person"] == att["judgements"]      # every RECORDED one is named
    gap = _identity_gap(att)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "does not record who declares" in gap["why_absent"]
    assert gap["activity_declarations_not_captured"] == att["not_captured"]["activities"]


def test_the_pack_measures_every_judgement_not_only_the_journal(env):
    """End to end through GET /assurance/evidence_pack: a named person makes one of
    every judgement, and the pack closes the gap over all seven kinds."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    for kind, make in JUDGEMENTS.items():
        r = make(env, env.person)[0]
        assert r.status_code == 200, (kind, r.text)
    body = env.c.get("/assurance/evidence_pack", headers=env.admin,
                     params={"uncertainty_iterations": 1000}).json()
    gap = {g["item"]: g for g in body["evidence_gaps"]}["Reviewer identity"]
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    kinds = {r["record"] for r in gap["judgements_by_record"]}
    assert kinds == {k for k, _, _ in JUDGEMENT_RECORDS}, kinds
    att = body["judgement_attribution"]
    assert att["by_a_named_person"] == att["judgements"] >= 7


def test_the_same_judgements_by_the_shared_key_leave_the_pack_open(env):
    """The negative control for the test above: every journal decision is made by a
    named person, so a pack that still read the journal alone would say CLOSED."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    for make in JUDGEMENTS.values():
        make(env, env.admin)
    body = env.c.get("/assurance/evidence_pack", headers=env.admin,
                     params={"uncertainty_iterations": 1000}).json()
    gap = {g["item"]: g for g in body["evidence_gaps"]}["Reviewer identity"]
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert gap["decisions_naming_a_person"] == 1             # the override, and only it
    assert gap["decisions_naming_no_person"] == len(JUDGEMENTS)


def test_the_engagement_shows_who_entered_the_opinion_and_answered_the_finding(env):
    """Including to the assuror, reading with the engagement's own read-only token: the
    opinion was entered in their name by a tenant credential, and they are the reader
    most entitled to know which."""
    eid = _engagement(env)
    fid = env.c.post(f"/assurance/engagements/{eid}/findings", headers=env.admin,
                     params={"severity": "minor"},
                     json={"description": "Two March invoices are counted twice."}
                     ).json()["id"]
    env.c.post(f"/assurance/findings/{fid}/resolve", headers=env.person,
               json={"resolution_note": "Duplicate removed and the run recomputed."})
    env.c.post(f"/assurance/engagements/{eid}/conclude", headers=env.firm,
               params={"opinion": "qualified"})
    tok = env.c.post(f"/assurance/engagements/{eid}/grant_access",
                     headers=env.admin).json()["assurance_token"]
    view = env.c.get(f"/assurance/engagements/{eid}",
                     headers={"X-Assurance-Token": tok}).json()
    assert view["engagement"]["concluded_by"] == env.expect["firm"]
    f = {x["id"]: x for x in view["findings"]}[fid]
    assert f["resolved_by"] == f"user:{PERSON}" and f["resolved_at"]


def test_the_register_shows_who_disposed_each_finding(env):
    _dispose(env, env.person)
    findings = env.c.get("/activities/findings", headers=env.admin).json()["findings"]
    disposed = [f for f in findings if f["status"] == "accepted"]
    assert disposed and disposed[0]["disposition"]["by"] == f"user:{PERSON}"
    # ...and an undisposed one says so with an explicit null, not a missing key.
    open_ = [f for f in findings if f["status"] == "open"]
    assert all("by" in f["disposition"] and f["disposition"]["by"] is None for f in open_)

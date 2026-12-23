"""Every human judgement names the authenticated principal who made it — and a run's
evidence pack says who made the judgements THAT RUN rests on, as they stood when it was
computed.

#114 recorded the principal on the mapping journal and #115 made "attributed" mean a
NAMED PERSON. #117 widened the record to every judgement; its review then reproduced, by
execution, that measuring those records LIVE misstates a filed run: a person re-declaring
an org-key screen rewrote an older run's verdict, an `unset` removed a declaration the run
had used, a pre-journal human binding was skipped, and resolving a finding or entering
the opinion moved the run's content_hash.

THE TESTS ACT THROUGH THE REAL ENDPOINTS, as a named person AND as a credential that names
nobody. Two earlier tests in this area passed for the wrong reason: one supplied
`actor="engine"` to the function it checked, and one made its override with the
organisation key and so pinned the misleading verdict. Every positive case here has its
negative control beside it, and no test hands the code under test the actor it checks.
"""
import pytest

from app.models import (
    ActivityFinding, ActivityRecord, ApiToken, AssuranceEngagement, AssuranceFinding,
    CrosswalkMapping, EmissionFactor, Organisation, ReportingEntity, ReportingPeriod,
    RunEntityBoundary, RunScope3Declaration, Scope3CategoryDeclaration, User,
)
from app.services.attribution import (
    ENGINE, IMPERSONAL, NAMED_PERSON, NO_ACTOR, RECORDS, RUN_RECORDS, actor_kind,
    judgement_attribution,
)
from app.services.evidence_pack import _identity_gap

PERSON = "preparer@a.test"
GOOD_NOTE = "Traced to the source invoice; a credit note, correctly negative."
EXCLUSION = ("The group grants no franchises anywhere, so category 14 has no emissions "
             "source to report.")


def _factor(db, value=0.2):
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh",
                       gwp_set="AR6", value=value, method_type="average_data")
    db.add(f); db.commit(); db.refresh(f)
    return f


def _act(db, org_id, factor, quantity=1000.0, description="metered", status="auto"):
    """A MACHINE binding by default. A human-bound activity is made explicitly below."""
    a = ActivityRecord(organisation_id=org_id, date="2025-01-15",
                       category="electricity", subcategory="", description=description,
                       quantity=quantity, unit="kWh", geo="GB", factor_id=factor.id,
                       mapping_basis="exact", mapping_status=status)
    db.add(a); db.commit(); db.refresh(a)
    return a


def _rec(att, kind):
    return {r["record"]: r for r in att["by_record"]}[kind]


# --- the one definition -------------------------------------------------------------------

def test_four_kinds_and_only_a_named_user_is_a_person():
    assert actor_kind("user:p@a.test") == NAMED_PERSON
    for impersonal in ("org_key", "token:7"):
        assert actor_kind(impersonal) == IMPERSONAL, impersonal
    # A machine is not a credential: reported as itself, never as "the shared key".
    assert actor_kind("engine") == ENGINE
    for nobody in (None, ""):
        assert actor_kind(nobody) == NO_ACTOR


# --- the pack's guard: an absent figure is NOT MEASURED, never a pass ----------------------

def _counts(**kw):
    base = {"judgements": 1, "by_a_named_person": 1, "by_an_impersonal_credential": 0,
            "by_the_engine": 0, "no_actor_recorded": 0,
            "not_captured": {"activities": 0}, "by_record": []}
    base.update(kw)
    return base


def test_a_well_formed_measurement_closes():
    """The control for the refusals below: the same shape, complete, does close."""
    assert _identity_gap(_counts())["why_absent"].startswith("CLOSED")


@pytest.mark.parametrize("bad, why", [
    (None, "a run computed before the statement was frozen"),
    ({"human_decisions": 3, "attributed": 0, "unattributed": 3,
      "by_a_named_person": 0, "by_an_impersonal_credential": 3,
      "no_actor_recorded": 0}, "the journal-only shape #114 passed"),
    (_counts(judgements=None), "missing total"),
    (_counts(by_the_engine=None), "missing engine count"),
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
    """WHO disposed it is part of the disposition, and is cleared with it on re-open."""
    from app.services.screening import dispose, screen
    org = Organisation(name="Reopen"); db.add(org); db.commit()
    f = _factor(db)
    _act(db, org.id, f)
    bad = _act(db, org.id, f, quantity=-5.0, description="bad")
    screen(db, org.id)
    row = db.query(ActivityFinding).filter(
        ActivityFinding.check_code == "non_physical_quantity").one()
    assert dispose(db, org.id, row.id, status="accepted",
                   reason_code="accepted_immaterial", note=GOOD_NOTE,
                   actor="user:p@a.test")["disposed"]
    bad.quantity = 5.0; db.commit()
    screen(db, org.id)
    db.refresh(row)
    assert row.status == "superseded" and row.disposition_actor == "user:p@a.test"
    bad.quantity = -5.0; db.commit()
    screen(db, org.id)
    db.refresh(row)
    assert row.status == "open" and row.disposition_reason_code is None
    assert row.disposition_actor is None and row.disposition_actor_user_id is None
    assert _rec(judgement_attribution(db, org.id), "misstatement_disposition")["judgements"] == 0


def test_a_machine_written_screen_is_reported_as_the_engine(db):
    """The demo seed writes Scope 3 screens. They are the ENGINE's, and the pack says so —
    not that a shared credential made them, and not that nobody is known."""
    from app.services.calc import compute_co2e
    from app.services.demo_seed import seed_scope3_declarations
    org = Organisation(name="Demo"); db.add(org); db.commit()
    _act(db, org.id, _factor(db))
    p = ReportingPeriod(organisation_id=org.id, label="FY25",
                        start_date="2025-01-01", end_date="2025-12-31")
    db.add(p); db.commit()
    seed_scope3_declarations(db, org.id, p.id)
    run = compute_co2e(db, org.id, reporting_period_id=p.id)
    from app.services.attribution import run_statement
    st = run_statement(run)
    s3 = _rec(st, "scope3_screen")
    assert s3["judgements"] == 15 and s3["by_the_engine"] == 15, s3
    text = _identity_gap(st)["why_absent"]
    assert text.startswith("OPEN") and "written by the engine" in text, text
    assert "shared organisation key" not in text, text


# --- through the endpoints ----------------------------------------------------------------

class Env:
    pass


def _tenant(c, Session, name, email):
    """One tenant: its org key, a named person's write token, a firm's write token (no
    user), an auditor's read token, a reporting period and two MACHINE-bound activities."""
    e = Env()
    e.c, e.Session = c, Session
    e.admin = {"X-API-Key": c.post("/organisations", params={"name": name}).json()["api_key"]}

    def token(label, scopes, user_id=None, headers=None):
        params = {"scopes": scopes}
        if user_id is not None:
            params["user_id"] = user_id
        r = c.post("/tokens", headers=headers or e.admin, params=params,
                   json={"label": label}).json()
        return {"X-API-Key": r["api_key"]}, r["id"]

    e.token = token
    e.person_uid = c.post("/users", headers=e.admin,
                          json={"email": email, "role": "member"}).json()["id"]
    e.person, e.person_tid = token("preparer", "write", e.person_uid)
    e.firm, e.firm_tid = token("consultancy", "write")
    auditor_uid = c.post("/users", headers=e.admin,
                         json={"email": f"auditor.{email}", "role": "auditor"}).json()["id"]
    e.auditor, _ = token("auditor", "read", auditor_uid)
    e.pid = c.post("/reporting_periods", headers=e.admin,
                   params={"label": "FY25", "start_date": "2025-01-01",
                           "end_date": "2025-12-31"}).json()["id"]
    s = Session()
    org = s.query(Organisation).filter(Organisation.name == name).one()
    e.org_id = org.id
    f = _factor(s)
    e.factor2 = _factor(s, 0.9).id
    e.act = _act(s, org.id, f).id
    e.bad = _act(s, org.id, f, quantity=-5.0, description="bad").id
    s.close()
    e.creds = {"person": e.person, "org_key": e.admin, "firm": e.firm}
    e.expect = {"person": f"user:{email}", "org_key": "org_key",
                "firm": f"token:{e.firm_tid}"}
    e.email = email
    return e


@pytest.fixture
def client():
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
    yield TestClient(main_mod.app), Session
    main_mod.app.dependency_overrides.clear()


@pytest.fixture
def env(client):
    return _tenant(*client, "A", PERSON)


@pytest.fixture
def other(client, env):
    """A second tenant on the same database — for the tenant-isolation controls."""
    return _tenant(*client, "B", "someone@b.test")


def _row(e, model, rid):
    s = e.Session()
    try:
        return s.get(model, rid)
    finally:
        s.close()


def _run(e):
    """A run over the tenant's FY25 period, computed with the organisation key."""
    return e.c.post("/calculate/run", headers=e.admin,
                    params={"reporting_period_id": e.pid}).json()["run"]["id"]


def _pack(e, run_id):
    r = e.c.get("/assurance/evidence_pack", headers=e.admin,
                params={"uncertainty_iterations": 1000, "run_id": run_id})
    assert r.status_code == 200, r.text
    return r.json()


def _gap(body):
    return {g["item"]: g for g in body["evidence_gaps"]}["Reviewer identity"]


def _live(e):
    s = e.Session()
    try:
        return judgement_attribution(s, e.org_id)
    finally:
        s.close()


def _engagement(e):
    run = e.c.post("/calculate/run", headers=e.admin).json()["run"]["id"]
    return e.c.post("/assurance/engagements", headers=e.admin,
                    params={"run_id": run, "standard": "ISSA_5000",
                            "level": "limited"}).json()["id"]


# Each makes ONE judgement of its kind with `who`; every non-judgement setup step uses the
# organisation key. Returns (response, model, row id, actor column).

def _dispose(e, who):
    e.c.post("/activities/screen", headers=e.admin)
    fid = [f for f in e.c.get("/activities/findings", headers=e.admin).json()["findings"]
           if f["check_code"] == "non_physical_quantity"][0]["id"]
    r = e.c.post(f"/activities/findings/{fid}/dispose", headers=who,
                 params={"status": "accepted", "reason_code": "accepted_immaterial"},
                 json={"note": GOOD_NOTE})
    return r, ActivityFinding, fid, "disposition_actor"


def _scope3(e, who, declared_by=None):
    body = {"justification": EXCLUSION}
    if declared_by is not None:
        body["declared_by"] = declared_by
    r = e.c.post("/scope3/declarations", headers=who,
                 params={"reporting_period_id": e.pid, "category": 14,
                         "status": "not_applicable"}, json=body)
    return r, Scope3CategoryDeclaration, (r.json() or {}).get("id"), "declared_actor"


def _consolidation(e, who):
    r = e.c.post("/organisations/consolidation", headers=who,
                 params={"approach": "operational_control"},
                 json={"reason": "We hold full authority to introduce and implement "
                                 "operating policies at every site we run."})
    return r, Organisation, e.org_id, "consolidation_approach_actor"


def _entity(e, who, name="Sub A"):
    r = e.c.post("/entities", headers=who,
                 params={"name": name, "accounting_category": "subsidiary",
                         "equity_share_pct": 100.0, "operational_control": True},
                 json={"control_rationale": "Wholly owned; we appoint the board."})
    return r, ReportingEntity, (r.json() or {}).get("id"), "declared_actor"


def _raise(e, who):
    eid = _engagement(e)
    r = e.c.post(f"/assurance/engagements/{eid}/findings", headers=who,
                 params={"severity": "material"},
                 json={"description": "Two March invoices are counted twice."})
    return r, AssuranceFinding, (r.json() or {}).get("id"), "raised_actor"


def _resolve(e, who):
    eid = _engagement(e)
    # Raised by the named person: raising is itself a judgement now, so a raise by the
    # org key would be a second, impersonal one in an org meant to hold only `who`'s.
    fid = e.c.post(f"/assurance/engagements/{eid}/findings", headers=e.person,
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


# An activity's declarations (attr-v3). Each lands on ONE activity in the FY25 run, so a
# run resting on it carries exactly one judgement of its kind.

def _own(e, **marker):
    """A MACHINE-bound activity of the tenant's own, in the FY25 run, selected by a
    category or source file nothing else carries. The same one on every call, so making
    a declaration twice re-makes it rather than adding a second activity."""
    s = e.Session()
    try:
        q = s.query(ActivityRecord).filter(ActivityRecord.organisation_id == e.org_id)
        for col, val in marker.items():
            q = q.filter(getattr(ActivityRecord, col) == val)
        a = q.first()
        if a is None:
            a = ActivityRecord(organisation_id=e.org_id, date="2025-01-15",
                               category=marker.get("category", "electricity"),
                               subcategory="", description="declared", quantity=10.0,
                               unit="kWh", geo="GB", factor_id=e.factor2,
                               mapping_basis="exact", mapping_status="auto",
                               source_file=marker.get("source_file"))
            s.add(a); s.commit()
        return a.id
    finally:
        s.close()


def _declare_scope(e, who):
    r = e.c.post("/activities/scope", headers=who,
                 params={"scope": "2", "activity_ids": str(e.act)})
    return r, ActivityRecord, e.act, "scope_actor"


def _declare_ghgp_category(e, who):
    aid = _own(e, category="freight")
    r = e.c.post("/activities/ghgp-categories", headers=who,
                 params={"category": "freight", "ghgp_category": 4})
    return r, ActivityRecord, aid, "ghgp_category_actor"


def _attribute_entity(e, who):
    """The entity is a judgement of its own (boundary_entity), so `who` asserts it too and
    the org holds only `who`'s judgements. A read-only credential cannot assert one, so
    for it the person does, and the refusal under test is the attribution's."""
    r = _entity(e, e.person if who is e.auditor else who)[0]
    if r.status_code == 409:                                  # "Sub A" already asserted
        eid = [x["id"] for x in e.c.get("/entities", headers=e.admin).json()["items"]
               if x["name"] == "Sub A"][0]
    else:
        eid = r.json()["id"]
    aid = _own(e, source_file="attributed.csv")
    r = e.c.post("/activities/entity", headers=who,
                 params={"entity_id": eid, "source_file": "attributed.csv"})
    return r, ActivityRecord, aid, "entity_actor"


def _declare_window(e, who):
    r = e.c.post("/activities/coverage_window", headers=who,
                 params={"activity_ids": str(e.act), "coverage_start": "2025-01-01",
                         "coverage_end": "2025-01-31"})
    return r, ActivityRecord, e.act, "coverage_window_actor"


def _declare_chain(e, who):
    r = e.c.post("/activities/crosswalk_chain", headers=who,
                 params={"activity_ids": str(e.act)},
                 json=[{"from_scheme": "GL", "from_code": "6100", "to_scheme": "UNSPSC"}])
    return r, ActivityRecord, e.act, "crosswalk_chain_actor"


def _declare_series(e, who):
    r = e.c.post("/activities/series_key", headers=who,
                 params={"series_key": "hq-meter", "activity_ids": str(e.act)})
    return r, ActivityRecord, e.act, "series_key_actor"


def _crosswalk_row(e, who):
    """One row of the tenant's own chart-of-accounts table, added by `who`, which the FY25
    activity's chain resolves through. Registering the table is setup (a table is not a
    row), so the organisation key does it; the chain is declared by `who` as well, so an
    org meant to hold only `who`'s judgements still does (as `_attribute_entity` does)."""
    xw = e.c.post("/crosswalks/own", headers=e.admin, params={
        "from_scheme": "CHART_OF_ACCOUNTS", "to_scheme": "UNSPSC", "table_version": "fy25"},
        json={"source": "our ledger"}).json()["id"]
    r = e.c.post(f"/crosswalks/own/{xw}/mappings", headers=who,
                 json=[{"from_code": "6100", "to_code": "44121600"}])
    e.c.post("/activities/crosswalk_chain", headers=who, params={"activity_ids": str(e.act)},
             json=[{"from_scheme": "CHART_OF_ACCOUNTS", "from_code": "6100",
                    "to_scheme": "UNSPSC"}])
    s = e.Session()
    try:
        row = s.query(CrosswalkMapping).filter(CrosswalkMapping.crosswalk_id == xw).first()
        return r, CrosswalkMapping, row.id if row is not None else None, "actor"
    finally:
        s.close()


JUDGEMENTS = {
    "misstatement_disposition": _dispose,
    "scope3_screen": _scope3,
    "consolidation_approach": _consolidation,
    "boundary_entity": _entity,
    "assurance_finding_raised": _raise,
    "assurance_finding_resolution": _resolve,
    "assurance_conclusion": _conclude,
    "activity_scope": _declare_scope,
    "activity_ghgp_category": _declare_ghgp_category,
    "activity_entity": _attribute_entity,
    "activity_coverage_window": _declare_window,
    "activity_crosswalk_chain": _declare_chain,
    "activity_series_key": _declare_series,
    "crosswalk_mapping": _crosswalk_row,
}
PRE_RUN = [k for k in JUDGEMENTS if k in RUN_RECORDS]
# Written out, not derived from RUN_RECORDS: derived, a kind dropped from RUN_RECORDS
# would leave the tests parametrized over it with nothing to run, which reads as a skip.
RUN_DECLARATIONS = ["activity_scope", "activity_ghgp_category", "activity_entity",
                    "activity_coverage_window", "activity_crosswalk_chain"]


def test_every_declaration_a_run_rests_on_is_measured_on_the_run():
    """The five that move a run's figures or its frozen lineage are run records; the
    screening series, which no run computes, is measured live only."""
    assert set(RUN_DECLARATIONS) <= set(RUN_RECORDS), set(RUN_DECLARATIONS) - set(RUN_RECORDS)
    assert "activity_series_key" in RECORDS and "activity_series_key" not in RUN_RECORDS


def test_every_measured_record_kind_has_an_endpoint_test():
    """A kind measured without a test below would be measured on faith. The binding kind
    is covered by tests/test_mapping_audit.py and the binding tests here."""
    assert set(RECORDS) - {"binding_decision"} == set(JUDGEMENTS)


@pytest.mark.parametrize("kind", JUDGEMENTS)
@pytest.mark.parametrize("cred", ["person", "org_key", "firm"])
def test_the_judgement_records_the_principal_that_made_it(kind, cred, env):
    r, model, rid, col = JUDGEMENTS[kind](env, env.creds[cred])
    assert r.status_code == 200, r.text
    row = _row(env, model, rid)
    assert getattr(row, col) == env.expect[cred], getattr(row, col)
    uid = getattr(row, col + "_user_id")
    assert uid == (env.person_uid if cred == "person" else None), uid


@pytest.mark.parametrize("kind", JUDGEMENTS)
def test_one_judgement_by_a_person_closes_and_the_same_by_a_credential_does_not(kind, env):
    """Live measurement, one org per kind, where the ONLY judgement is the one made here.
    A kind the measurement did not read would read NOT APPLICABLE; one that counted any
    credential as a person would close the negative half (next test)."""
    JUDGEMENTS[kind](env, env.person)
    att = _live(env)
    rec = _rec(att, kind)
    assert (rec["judgements"], rec["by_a_named_person"]) == (1, 1), rec
    assert _identity_gap(att)["why_absent"].startswith("CLOSED"), att


@pytest.mark.parametrize("kind", JUDGEMENTS)
@pytest.mark.parametrize("cred", ["org_key", "firm"])
def test_a_credential_naming_nobody_keeps_the_gap_open(kind, cred, env):
    JUDGEMENTS[kind](env, env.creds[cred])
    att = _live(env)
    rec = _rec(att, kind)
    assert (rec["judgements"], rec["by_a_named_person"],
            rec["by_an_impersonal_credential"]) == (1, 0, 1), rec
    gap = _identity_gap(att)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "shared organisation key" in gap["why_absent"]
    assert kind in {r["record"] for r in gap["judgements_by_record"]}


@pytest.mark.parametrize("kind", JUDGEMENTS)
def test_another_tenants_judgement_is_never_counted(kind, env, other):
    """Tenant B's org-key judgement of every kind must not appear in tenant A's count —
    the M1a/M1b mutations (a tenant filter dropped) survived the whole suite until this."""
    JUDGEMENTS[kind](other, other.admin)
    assert _rec(_live(other), kind)["judgements"] == 1          # B's own count sees it
    assert _rec(_live(env), kind)["judgements"] == 0, _live(env)


@pytest.mark.parametrize("kind", JUDGEMENTS)
def test_a_read_only_credential_cannot_make_the_judgement(kind, env):
    """Moving these handlers to `current_principal` must not loosen write enforcement."""
    r, model, rid, col = JUDGEMENTS[kind](env, env.auditor)
    assert r.status_code == 403, (r.status_code, r.text)
    if rid is not None:
        row = _row(env, model, rid)
        assert row is None or getattr(row, col) is None


def test_a_typed_name_is_not_attribution(env):
    """`declared_by` is whatever the caller types. The shared key typing a person's name
    records the shared key — on the live row AND the run's frozen copy — and never counts."""
    r, model, rid, col = _scope3(env, env.admin, declared_by="Jane Smith, CFO")
    assert r.status_code == 200, r.text
    row = _row(env, model, rid)
    assert (row.declared_by, row.declared_actor) == ("Jane Smith, CFO", "org_key")
    run = _run(env)
    gap = _gap(_pack(env, run))
    s3 = {r["record"]: r for r in gap["judgements_by_record"]}["scope3_screen"]
    assert (s3["by_a_named_person"], s3["by_an_impersonal_credential"]) == (0, 1), s3
    assert gap["why_absent"].startswith("OPEN")


# --- the run's own measurement: frozen, so nothing after the run rewrites it ---------------

def test_the_pack_measures_what_the_run_rests_on_and_closes_when_a_person_made_it(env):
    """A named person makes every judgement a run can rest on; the run's pack CLOSES over
    all five kinds, read from what the run froze."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    for kind in PRE_RUN:
        assert JUDGEMENTS[kind](env, env.person)[0].status_code == 200, kind
    body = _pack(env, _run(env))
    gap = _gap(body)
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    assert {r["record"] for r in gap["judgements_by_record"]} == set(RUN_RECORDS)
    st = body["judgement_attribution"]
    assert st["by_a_named_person"] == st["judgements"] == len(RUN_RECORDS)
    # The assurance kinds are named as measured live, not silently missing.
    assert {r["record"] for r in st["measured_live_only"]} == \
        {k for k in RECORDS if k not in RUN_RECORDS}


def test_the_same_judgements_by_the_shared_key_leave_the_run_open(env):
    """Negative control: only the binding is a person's. A pack that read the journal
    alone would close; this one names the four org-key judgements."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    for kind in PRE_RUN:
        JUDGEMENTS[kind](env, env.admin)
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert gap["decisions_naming_a_person"] == 1                  # the override only
    assert gap["decisions_naming_no_person"] == len(PRE_RUN)


def test_a_binding_made_before_the_journal_existed_names_nobody(env):
    """BLOCKER found in review. 'approved' is only ever written by a person, the journal's
    migration back-filled nothing, so a pre-journal approval has no event — and was
    skipped, letting the pack close over it. It counts as no actor recorded."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    control = _gap(_pack(env, _run(env)))
    assert control["why_absent"].startswith("CLOSED"), control["why_absent"]

    s = env.Session()
    f = s.get(EmissionFactor, env.factor2)
    _act(s, env.org_id, f, quantity=50.0, status="approved")    # what a pre-journal row is
    s.close()
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    b = {r["record"]: r for r in gap["judgements_by_record"]}["binding_decision"]
    assert (b["judgements"], b["by_a_named_person"], b["no_actor_recorded"]) == (2, 1, 1), b
    assert "name no actor at all" in gap["why_absent"]


def test_one_unattributed_judgement_among_named_ones_keeps_it_open(env):
    """M6: one named + one no-actor judgement must be OPEN. The no-actor one here is a
    finding disposed before attribution existed (its decider column NULL)."""
    _dispose(env, env.person)
    s = env.Session()
    row = s.query(ActivityFinding).filter(ActivityFinding.organisation_id == env.org_id,
                                          ActivityFinding.disposition_actor.isnot(None)).one()
    row.disposition_actor = None                       # what a pre-attribution row is
    row.disposition_actor_user_id = None
    s.commit(); s.close()
    _consolidation(env, env.person)
    gap = _gap(_pack(env, _run(env)))
    assert gap["decisions_naming_a_person"] == 1
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]


@pytest.mark.parametrize("kind", RUN_DECLARATIONS)
def test_a_persons_declaration_closes_the_run_and_the_shared_keys_is_named(kind, env):
    """Until attr-v3 this test pinned the opposite: the platform recorded no actor for an
    activity's declarations, so a run carrying one stayed OPEN whoever made it. Now the
    person's declaration closes the run it rests on; re-made by the shared key, the NEXT
    run is OPEN and names it; and the first run, frozen, still says the person."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")   # control
    assert JUDGEMENTS[kind](env, env.person)[0].status_code == 200
    by_person = _run(env)
    gap = _gap(_pack(env, by_person))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    rec = {r["record"]: r for r in gap["judgements_by_record"]}[kind]
    assert (rec["judgements"], rec["by_a_named_person"]) == (1, 1), rec

    assert JUDGEMENTS[kind](env, env.admin)[0].status_code == 200
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    rec = {r["record"]: r for r in gap["judgements_by_record"]}[kind]
    assert (rec["judgements"], rec["by_an_impersonal_credential"]) == (1, 1), rec
    assert (f"{RECORDS[kind][0]} — 1 of 1 name no person (1 by a credential naming no "
            f"person)") in gap["why_absent"], gap["why_absent"]
    assert "does not record who declares" not in gap["why_absent"]
    assert gap["activity_declarations_not_captured"] == 0
    assert _gap(_pack(env, by_person))["why_absent"].startswith("CLOSED")


def test_a_run_resting_only_on_an_unattributed_declaration_is_open_not_not_applicable(env):
    """M2: the run's only judgement is a scope declared BEFORE deciders were recorded (the
    actor column NULL, as on every pre-attr-v3 row). It is a judgement with no actor —
    OPEN, named — never NOT APPLICABLE, and nothing back-fills a decider for it."""
    s = env.Session()
    s.get(ActivityRecord, env.act).scope = "2"
    s.commit(); s.close()
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "name no actor at all" in gap["why_absent"]
    assert ("activities' declared GHG Protocol scopes — 1 of 1 name no person (1 with no "
            "actor recorded)") in gap["why_absent"], gap["why_absent"]
    a = _row(env, ActivityRecord, env.act)
    assert (a.scope_actor, a.scope_actor_user_id, a.scope_declared_at) == (None, None, None)


def test_clearing_a_declaration_after_the_run_does_not_rewrite_the_run(env):
    """probe_unset: the run froze an explicit scope declared by the shared key; `unset`
    afterwards must leave THAT run's verdict alone. A run computed after the unset sees
    no declaration."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    env.c.post("/activities/scope", headers=env.admin,
               params={"scope": "2", "activity_ids": str(env.act)})
    r1 = _run(env)
    before = _gap(_pack(env, r1))
    env.c.post("/activities/scope", headers=env.person,
               params={"scope": "unset", "activity_ids": str(env.act)})
    after = _gap(_pack(env, r1))
    assert after["why_absent"] == before["why_absent"]
    assert after["why_absent"].startswith("OPEN")
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


def test_a_re_declaration_does_not_rewrite_who_stood_behind_an_older_run(env):
    """probe_inplace: an org-key screen frozen onto R1, then a person re-saves the SAME
    screen. R1 still says the shared key made it — on its frozen row and in its pack."""
    _scope3(env, env.admin)
    r1 = _run(env)
    _scope3(env, env.person)
    s = env.Session()
    frozen = s.query(RunScope3Declaration).filter(RunScope3Declaration.run_id == r1,
                                                  RunScope3Declaration.category == 14).one()
    assert frozen.declared_actor == "org_key"
    s.close()
    s3 = {r["record"]: r for r in _gap(_pack(env, r1))["judgements_by_record"]}["scope3_screen"]
    assert (s3["by_an_impersonal_credential"], s3["by_a_named_person"]) == (1, 0), s3
    s3_new = {r["record"]: r for r in _gap(_pack(env, _run(env)))["judgements_by_record"]}
    assert s3_new["scope3_screen"]["by_a_named_person"] == 1


def test_an_entity_assertion_is_frozen_with_its_decider(env):
    rid = _entity(env, env.firm)[2]
    run = _run(env)
    s = env.Session()
    row = s.query(RunEntityBoundary).filter(RunEntityBoundary.run_id == run,
                                            RunEntityBoundary.entity_id == rid).one()
    assert row.declared_actor == env.expect["firm"]
    s.close()


def test_nothing_done_after_the_run_moves_its_content_hash(env):
    """probe_hash, pinned. Each post-run step — an engagement, a finding raised, resolved,
    the OPINION on this very run, a disposition, a Scope 3 screen for another period, an
    entity — leaves content_hash alone, while current_state_hash shows the change."""
    env.c.post("/activities/screen", headers=env.admin)
    run = _run(env)
    first = _pack(env, run)["pack"]
    eid = env.c.post("/assurance/engagements", headers=env.admin,
                     params={"run_id": run, "standard": "ISSA_5000",
                             "level": "limited"}).json()["id"]
    fid = env.c.post(f"/assurance/engagements/{eid}/findings", headers=env.person,
                     params={"severity": "minor"},
                     json={"description": "Two March invoices are counted twice."}).json()["id"]
    env.c.post(f"/assurance/findings/{fid}/resolve", headers=env.person,
               json={"resolution_note": "Duplicate removed."})
    env.c.post(f"/assurance/engagements/{eid}/conclude", headers=env.person,
               params={"opinion": "qualified"})
    hashes = [_pack(env, run)["pack"]["content_hash"]]
    _dispose(env, env.person)
    hashes.append(_pack(env, run)["pack"]["content_hash"])
    pid2 = env.c.post("/reporting_periods", headers=env.admin,
                      params={"label": "FY26"}).json()["id"]
    env.c.post("/scope3/declarations", headers=env.person,
               params={"reporting_period_id": pid2, "category": 14,
                       "status": "not_applicable"}, json={"justification": EXCLUSION})
    hashes.append(_pack(env, run)["pack"]["content_hash"])
    _entity(env, env.person, name="Sub B")
    last = _pack(env, run)
    hashes.append(last["pack"]["content_hash"])
    assert hashes == [first["content_hash"]] * 4, hashes
    assert last["pack"]["current_state_hash"] != first["current_state_hash"]
    # The boundary edit is still reported — as current state, not inside section 9.
    drift = last["current_state"]["boundary_drift"]
    assert drift and "EDITED since this run" in drift
    # ...and in the pack header, where a reader looks first; empty before the edit.
    assert last["pack"]["changed_since_this_run"] == [drift]
    assert first["changed_since_this_run"] == []
    assert drift not in (last["sections"]["9_methodology"]["consolidation"]["blockers"] or [])
    live = last["current_state"]["judgement_attribution"]
    assert _rec(live, "assurance_conclusion")["by_a_named_person"] == 1


def test_a_re_map_after_the_run_leaves_its_measured_gaps_alone(env):
    """The journal-coverage gaps were measured live inside content_hash, so a re-map after
    the run rewrote 'Override log' and 'Reviewer timestamp' for a run that had not changed."""
    env.c.post(f"/mappings/{env.act}/override", headers=env.person,
               params={"factor_id": env.factor2})
    s = env.Session()
    third = _act(s, env.org_id, s.get(EmissionFactor, env.factor2), quantity=50.0).id
    s.close()                       # machine-bound, in the run, with no journal entry
    run = _run(env)
    measured = ("Reviewer identity", "Override log with before/after values",
                "Reviewer timestamp")
    before = {g["item"]: g for g in _pack(env, run)["evidence_gaps"] if g["item"] in measured}
    assert before["Override log with before/after values"]["why_absent"].startswith("OPEN")
    # After the run, the shared key re-maps that activity: the journal now covers it, and
    # a binding by the shared key now stands on it. Neither is what the RUN rested on.
    env.c.post(f"/mappings/{third}/override", headers=env.admin,
               params={"factor_id": env.factor2})
    body = _pack(env, run)
    after = {g["item"]: g for g in body["evidence_gaps"] if g["item"] in measured}
    assert after == before
    # ...while current_state shows the journal as it stands now: `third` is journalled.
    assert body["current_state"]["journal_coverage"]["journalled_activities"] == 2


# --- who vouched for the identity: disclosed, never a verdict on its own --------------------
#
# Followed TRANSITIVELY. The first version checked only who minted the judging person's own
# token, so the shared key could create an owner, mint the owner's token, use THAT to mint
# a second user's token, and act as the second user with nothing disclosed (probe_mint3).

def _minted(env, minter, email, role="owner", scopes="admin"):
    """A user created and given a token BY `minter`, through the real endpoints."""
    uid = env.c.post("/users", headers=minter,
                     json={"email": email, "role": role}).json()["id"]
    tok, tid = env.token(email, scopes, uid, headers=minter)
    return tok, uid, tid


def _issuance_of_a_disposition_by(env, who):
    _dispose(env, who)
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]   # never flips it
    return gap


def test_the_shared_key_minting_a_persons_own_token_is_one_hop(env):
    cfo, uid, tid = _minted(env, env.admin, "cfo@a.test")
    assert _row(env, User, uid).created_by == "org_key"
    assert _row(env, ApiToken, tid).issued_by == "org_key"
    gap = _issuance_of_a_disposition_by(env, cfo)
    iss = gap["credential_issuance"]
    assert iss["by_hops_to_a_credential_naming_no_person"] == {"1": 1}, iss
    assert iss["passing_through_an_unrecorded_minter"] == 0, iss
    assert "DISCLOSED" in gap["why_absent"] and "at 1 hop" in gap["why_absent"]


def test_a_one_hop_launder_through_an_owner_is_disclosed_at_two_hops(env):
    """probe_mint3 (c): org key -> owner (+ token) -> owner mints a member's token -> act
    as the member. Disclosed — as the bootstrap it is, two hops from the shared key."""
    owner, _, _ = _minted(env, env.admin, "owner@a.test")
    member, m_uid, m_tid = _minted(env, owner, "m@a.test", role="member", scopes="write")
    assert _row(env, ApiToken, m_tid).issued_by == "user:owner@a.test"
    assert _row(env, User, m_uid).created_by == "user:owner@a.test"
    gap = _issuance_of_a_disposition_by(env, member)
    iss = gap["credential_issuance"]
    assert iss["by_hops_to_a_credential_naming_no_person"] == {"2": 1}, iss
    assert "at 2 hops" in gap["why_absent"] and "at 1 hop" not in gap["why_absent"]


def test_two_people_between_the_shared_key_and_the_judge_is_three_hops(env):
    owner, _, _ = _minted(env, env.admin, "owner@a.test")
    admin, _, _ = _minted(env, owner, "admin@a.test", role="admin", scopes="admin")
    member, _, _ = _minted(env, admin, "m@a.test", role="member", scopes="write")
    iss = _issuance_of_a_disposition_by(env, member)["credential_issuance"]
    assert iss["by_hops_to_a_credential_naming_no_person"] == {"3": 1}, iss


def test_an_unrecorded_minter_at_hop_two_is_unknown_not_clean(env):
    """The member's own credentials are recorded; their minter's are not. Unknown at ANY
    hop is disclosed — and with the creator also unrecorded, there is no root at all."""
    from app.services.attribution_issuance import trace_to_root
    owner, o_uid, o_tid = _minted(env, env.admin, "owner@a.test")
    member, m_uid, _ = _minted(env, owner, "m@a.test", role="member", scopes="write")
    s = env.Session()
    s.get(ApiToken, o_tid).issued_by = None              # a pre-migration token
    s.commit()
    t = trace_to_root(s, env.org_id, m_uid)
    assert (t["hops_to_no_person"], t["unrecorded_at_hop"]) == (2, 2), t
    s.get(User, o_uid).created_by = None                 # ...and a pre-migration user
    s.commit()
    t = trace_to_root(s, env.org_id, m_uid)
    assert (t["hops_to_no_person"], t["unrecorded_at_hop"]) == (None, 2), t
    s.close()
    iss = _issuance_of_a_disposition_by(env, member)["credential_issuance"]
    assert iss["passing_through_an_unrecorded_minter"] == 1, iss
    assert iss["traced_to_a_credential_naming_no_person"] == 0, iss


def test_people_vouching_only_for_each_other_end_unknown_not_in_a_loop(env):
    """A cycle — A's credentials minted by C, C's by A — terminates, and with no root
    anyone can name it is disclosed as unknown rather than read as clean."""
    from app.services.attribution_issuance import trace_to_root
    a_tok, a_uid, a_tid = _minted(env, env.admin, "a@a.test")
    c_tok, c_uid, _ = _minted(env, a_tok, "c@a.test", role="admin", scopes="admin")
    s = env.Session()
    s.get(ApiToken, a_tid).issued_by, s.get(ApiToken, a_tid).issued_by_user_id = \
        "user:c@a.test", c_uid
    s.get(User, a_uid).created_by, s.get(User, a_uid).created_by_user_id = \
        "user:c@a.test", c_uid
    s.commit()
    t = trace_to_root(s, env.org_id, c_uid)
    s.close()
    assert t["hops_to_no_person"] is None and t["unrecorded_at_hop"] is not None, t
    iss = _issuance_of_a_disposition_by(env, c_tok)["credential_issuance"]
    assert iss["passing_through_an_unrecorded_minter"] == 1, iss


def test_a_token_minted_before_issuance_was_recorded_is_unknown_not_clean(env):
    """Unknown is never a no: the fixture person's token loses its recorded minter."""
    s = env.Session()
    s.get(ApiToken, env.person_tid).issued_by = None
    s.commit(); s.close()
    iss = _issuance_of_a_disposition_by(env, env.person)["credential_issuance"]
    assert iss["passing_through_an_unrecorded_minter"] == 1, iss


# --- what the engagement and the register show --------------------------------------------

def test_the_engagement_shows_who_raised_answered_and_concluded(env):
    """To the tenant as recorded; to the assuror, reading with the engagement's read-only
    token, as roles, never a person's email (tests/test_assuror_sees_role_only.py)."""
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
    for hdr, expect in (
            (env.admin, (env.expect["firm"], "org_key", f"user:{PERSON}")),
            ({"X-Assurance-Token": tok}, ("tenant API token (no named user)",
                                          "tenant organisation key", "tenant member"))):
        view = env.c.get(f"/assurance/engagements/{eid}", headers=hdr).json()
        f = {x["id"]: x for x in view["findings"]}[fid]
        assert (view["engagement"]["concluded_by"], f["raised_by"], f["resolved_by"]) \
            == expect
        assert f["resolved_at"]


def test_the_register_shows_who_disposed_each_finding(env):
    _dispose(env, env.person)
    findings = env.c.get("/activities/findings", headers=env.admin).json()["findings"]
    disposed = [f for f in findings if f["status"] == "accepted"]
    assert disposed and disposed[0]["disposition"]["by"] == f"user:{PERSON}"
    open_ = [f for f in findings if f["status"] == "open"]
    assert all("by" in f["disposition"] and f["disposition"]["by"] is None for f in open_)

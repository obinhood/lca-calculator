"""A PACT footprint its supplier has superseded prices nothing new (pact-1).

pact_factor's third refusal stops a Deprecated footprint becoming a factor: materialising
it "would put a withdrawn figure into a future inventory". The factor minted BEFORE the
correction arrived stayed usable all the same: bound by POST /pact/factors/{id}/bind, by
POST /mappings/{id}/override, by approving a suggestion made while it was Active, and
AUTOMATICALLY by POST /activities/upload_csv, because the resolver excluded only catalogue
supersession (`supersedes_id`), which PACT supersession never sets. An activity bound
while the footprint was Active kept it too. Each way the next run reported the withdrawn
4.2 kg/kg as 100% supplier-specific primary data, where the correction says 3.8.

Every case is paired with its control, which differs in the CAUSE alone: the second
import is a correction of a footprint this tenant does not hold, so A stays Active.
"""
import io
import pathlib

import pytest

from app.models import ActivityRecord, MappingAuditEvent, Organisation, ProductFootprint
from tests.meter_register_util import api
from tests.test_pact_factor import _activity, _doc

UNHELD = "ffffffff-0000-4000-8000-000000000000"     # a footprint this tenant never held
ROOT = pathlib.Path(__file__).resolve().parents[1]
CASES = pytest.mark.parametrize("superseded", [True, False],
                                ids=["superseded", "control_still_active"])


@pytest.fixture
def env():
    yield from api()


def _import(env, doc):
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"], json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _footprint(env, superseded, **materialise):
    """Footprint A (4.2 kg/kg) held and materialised, then a second import: A's
    correction B (3.8 kg/kg), or — the control — a correction of an unheld footprint."""
    c, hdr = env["client"], env["hdr"]
    a = _import(env, _doc())
    m = c.post(f"/pact/footprints/{a['id']}/materialise", headers=hdr, params=materialise)
    assert m.status_code == 200, m.text
    second = _import(env, _doc(precedingPfIds=[a["pf_id"] if superseded else UNHELD],
                               pcf={"pcfExcludingBiogenicUptake": "38.0"}))
    with env["Session"]() as db:
        assert db.get(ProductFootprint, a["id"]).status == (
            "Deprecated" if superseded else "Active")
    return {"a": a["pf_id"], "b": second["pf_id"], "fid": m.json()["factor_id"],
            "second": second}


def _purchase(env, quantity=100.0):
    """A 100 kg purchase on an industry-average factor (1.5 kg/kg)."""
    with env["Session"]() as db:
        return _activity(db, db.get(Organisation, env["org_id"]), quantity=quantity).id


def _activity_row(env, aid):
    with env["Session"]() as db:
        a = db.get(ActivityRecord, aid)
        return {"factor_id": a.factor_id, "status": a.mapping_status,
                "basis": a.mapping_basis, "suggested": a.suggested_factor_id}


def _journal(env, aid):
    with env["Session"]() as db:
        return [(e.action, e.from_factor_id, e.to_factor_id, e.to_status, e.actor, e.note)
                for e in db.query(MappingAuditEvent).filter(
                    MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id)]


def _run(env):
    r = env["client"].post("/calculate/run", headers=env["hdr"])
    assert r.status_code == 200, r.text
    return r.json()


def _assert_names_the_correction(r, fp):
    assert r.status_code == 409, (r.status_code, r.text)
    body = r.json()
    ctx = body["error"]["context"]
    assert ctx["pf_id"] == fp["a"] and ctx["superseded_by"] == [fp["b"]], ctx
    assert ctx["current"] == [fp["b"]], ctx
    assert fp["b"] in body["detail"] and "superseded" in body["detail"], body["detail"]


# --- the four ways a NEW line reached the withdrawn figure ------------------------------

@CASES
def test_bind_refuses_a_superseded_footprint_and_binds_nothing(env, superseded):
    fp = _footprint(env, superseded)
    one, two = _purchase(env), _purchase(env)
    before = {aid: _activity_row(env, aid) for aid in (one, two)}
    r = env["client"].post(f"/pact/factors/{fp['fid']}/bind", headers=env["hdr"],
                           params={"activity_ids": f"{one},{two}"})
    if not superseded:
        assert r.status_code == 200 and r.json()["bound"] == 2, r.text
        return
    _assert_names_the_correction(r, fp)
    for aid in (one, two):                      # the whole batch: nothing bound, unjournalled
        assert _activity_row(env, aid) == before[aid]
        assert before[aid]["factor_id"] != fp["fid"]
        assert [e for e in _journal(env, aid) if e[0] == "pact_bound"] == []


@CASES
def test_override_refuses_a_superseded_footprint(env, superseded):
    fp = _footprint(env, superseded)
    aid = _purchase(env)
    before = _activity_row(env, aid)
    r = env["client"].post(f"/mappings/{aid}/override", headers=env["hdr"],
                           params={"factor_id": fp["fid"]})
    if not superseded:
        assert r.status_code == 200 and r.json()["factor_id"] == fp["fid"], r.text
        return
    _assert_names_the_correction(r, fp)
    assert _activity_row(env, aid) == before
    assert [e for e in _journal(env, aid) if e[0] == "overridden"] == []


def _upload(env, line):
    csv = f"date,category,subcategory,description,quantity,unit,geo\n{line}\n".encode()
    r = env["client"].post("/activities/upload_csv", headers=env["hdr"],
                           files={"file": ("a.csv", io.BytesIO(csv), "text/csv")})
    assert r.status_code == 200, r.text
    with env["Session"]() as db:
        aid = db.query(ActivityRecord.id).filter(
            ActivityRecord.description == line.split(",")[3]).one()[0]
    return r.json()["mapping"], aid


@CASES
def test_approve_refuses_a_suggestion_its_supplier_has_withdrawn_since(env, superseded):
    """Suggested while Active (the row names the supplier), approved after."""
    c, hdr = env["client"], env["hdr"]
    a = _import(env, _doc())
    fid = c.post(f"/pact/footprints/{a['id']}/materialise", headers=hdr,
                 params={"category": "polymer"}).json()["factor_id"]
    mapping, aid = _upload(env, "2027-03-01,polymer,Acme Chemicals GmbH,named PP purchase,"
                                "100,kg,GB")
    assert mapping["needs_review"] == 1 and _activity_row(env, aid)["suggested"] == fid
    b = _import(env, _doc(precedingPfIds=[a["pf_id"] if superseded else UNHELD]))
    r = c.post(f"/mappings/{aid}/approve", headers=hdr)
    if not superseded:
        assert r.status_code == 200 and r.json()["factor_id"] == fid, r.text
        return
    _assert_names_the_correction(r, {"a": a["pf_id"], "b": b["pf_id"]})
    assert _activity_row(env, aid)["factor_id"] is None
    assert [e for e in _journal(env, aid) if e[0] == "approved"] == []


@CASES
def test_upload_does_not_auto_bind_a_superseded_footprint(env, superseded):
    fp = _footprint(env, superseded, category="polymer")
    # The key of the factor A became: category, subcategory (the supplier) and geo. The
    # upload offers it for review and never binds it: a footprint prices only what its
    # buyer binds (pact-numbers-02).
    mapping, aid = _upload(env, "2027-03-01,polymer,Acme Chemicals GmbH,new PP purchase,"
                                "100,kg,DE")
    row = _activity_row(env, aid)
    if not superseded:
        assert (mapping["needs_review"], row["factor_id"], row["suggested"], row["basis"]) \
            == (1, None, fp["fid"], "supplier_footprint"), (mapping, row)
        return
    assert row["factor_id"] != fp["fid"] and row["suggested"] != fp["fid"], row
    # Nothing else in this tenant's catalogue is polymer: like a supersedes_id-superseded
    # factor, the withdrawn one is simply not a candidate, and the row waits unmapped.
    assert mapping == {"auto": 0, "needs_review": 0, "unmapped": 1}
    run = _run(env)
    assert "supplier_specific" not in run["method_split"]["co2e_by_method"], run["method_split"]


def test_upload_offers_the_correction_once_it_is_materialised(env):
    """The resolver falls through to the chain's current footprint, not to nothing: it is
    offered for review, as A was, and bound by no upload."""
    fp = _footprint(env, True, category="polymer")
    b_row = fp["second"]["id"]
    b_fid = env["client"].post(f"/pact/footprints/{b_row}/materialise", headers=env["hdr"],
                               params={"category": "polymer"}).json()["factor_id"]
    mapping, aid = _upload(env, "2027-03-01,polymer,Acme Chemicals GmbH,new PP purchase,"
                                "100,kg,DE")
    row = _activity_row(env, aid)
    assert mapping == {"auto": 0, "needs_review": 1, "unmapped": 0}, mapping
    assert (row["factor_id"], row["suggested"], row["status"]) == (None, b_fid, "needs_review")


# --- a line bound while the footprint was Active ----------------------------------------

@CASES
def test_the_correction_releases_a_binding_made_while_the_footprint_was_active(
        env, superseded):
    c, hdr = env["client"], env["hdr"]
    a = _import(env, _doc())
    fid = c.post(f"/pact/footprints/{a['id']}/materialise", headers=hdr).json()["factor_id"]
    bound = _purchase(env)
    _purchase(env)                                  # another 100 kg, left on 1.5 kg/kg
    assert c.post(f"/pact/factors/{fid}/bind", headers=hdr,
                  params={"activity_ids": str(bound)}).status_code == 200
    b = _import(env, _doc(precedingPfIds=[a["pf_id"] if superseded else UNHELD],
                          pcf={"pcfExcludingBiogenicUptake": "38.0"}))
    # An upload in between: its mapping pass re-proposes every row awaiting review, and
    # `bound` is an exact match for the 1.5 kg/kg industry factor it started on.
    mapping, new = _upload(env, "2027-04-01,steel,,unrelated purchase,5,kg,GB")
    run = _run(env)
    if not superseded:
        assert _activity_row(env, bound)["factor_id"] == fid
        assert run["total_co2e"] == pytest.approx(420.0 + 150.0)
        assert run["method_split"]["co2e_by_method"]["supplier_specific"] == \
            pytest.approx(420.0)
        assert b.get("bindings_released") == 0      # and the import says it released none
        return
    assert b.get("bindings_released") == 1, b
    row = _activity_row(env, bound)
    assert row == {"factor_id": None, "status": "needs_review",
                   "basis": "pact_footprint_withdrawn", "suggested": None}, row
    (released,) = [e for e in _journal(env, bound) if e[0] == "unmapped"]
    assert released[1:5] == (fid, None, "needs_review", "engine"), released
    assert a["pf_id"] in released[5] and b["pf_id"] in released[5], released[5]
    # It waits for a person — the upload did not swap the supplier's figure for an average.
    assert mapping == {"auto": 0, "needs_review": 0, "unmapped": 1}
    assert [e[0] for e in _journal(env, bound)] == ["pact_bound", "unmapped"]
    queue = c.get("/mappings/review", headers=hdr).json()["activities"]
    assert [q["activity_id"] for q in queue] == [bound]
    # The run: the withdrawn figure is not in it. The released line is an exclusion the run
    # says it made, so it is not complete; nothing in it is supplier-specific.
    assert run["total_co2e"] == pytest.approx(150.0)
    assert run["method_split"]["co2e_by_method"] == {"average_data": pytest.approx(150.0)}
    assert run["partial"] is True and run["partial_reasons"] == {"unmapped": 2}
    assert _activity_row(env, new)["status"] == "unmapped"


def test_a_run_releases_a_binding_still_left_on_a_withdrawn_footprint(env):
    """State no import released: a binding made before this guard existed, or one that
    committed after the correction's own release had looked. The run looks again."""
    fp = _footprint(env, True)
    aid = _purchase(env)
    _purchase(env)                                  # another 100 kg, left on 1.5 kg/kg
    with env["Session"]() as db:                 # the legacy state, written as it was left
        a = db.get(ActivityRecord, aid)
        a.factor_id, a.mapping_status = fp["fid"], "overridden"
        db.commit()
    run = _run(env)
    assert run["total_co2e"] == pytest.approx(150.0), run["method_split"]
    assert "supplier_specific" not in run["method_split"]["co2e_by_method"]
    assert _activity_row(env, aid)["factor_id"] is None
    (released,) = [e for e in _journal(env, aid) if e[0] == "unmapped"]
    assert released[1] == fp["fid"] and released[4] == "engine"


def test_the_demo_seed_never_computes_over_a_supplier_figure(env):
    """POST /demo/seed computes runs too, the other caller of compute_co2e, and it used
    to compute over whatever the workspace held: a line left on a withdrawn footprint
    included. The sample now loads only into a workspace that holds nothing of its own
    (services/demo_sample.py), and a supplier's figure is the organisation's own: the
    workspace is refused before anything is computed, released or written. Its next run
    releases the line (above)."""
    fp = _footprint(env, True)
    aid = _purchase(env)
    with env["Session"]() as db:
        a = db.get(ActivityRecord, aid)
        a.factor_id, a.mapping_status = fp["fid"], "overridden"
        db.commit()
    r = env["client"].post("/demo/seed", headers=env["hdr"])
    assert r.status_code == 409, r.text
    held = r.json()["error"]["context"]["own_data"]
    assert held["activities"] >= 1 and held.get("emission_factors (its own)", 0) >= 1, held
    assert _activity_row(env, aid)["factor_id"] == fp["fid"]
    assert env["client"].get("/runs", headers=env["hdr"]).json()["runs"] == []


def test_a_refused_run_releases_nothing(env):
    """The release commits with the run or not at all: a run refused (a frozen period)
    leaves the bindings and the journal exactly as they were."""
    fp = _footprint(env, True)
    aid = _purchase(env)
    with env["Session"]() as db:
        a = db.get(ActivityRecord, aid)
        a.factor_id, a.mapping_status = fp["fid"], "overridden"
        db.commit()
    c, hdr = env["client"], env["hdr"]
    assert c.post(f"/reporting_periods/{env['d1']}/freeze", headers=hdr).status_code == 200
    r = c.post("/calculate/run", headers=hdr, params={"reporting_period_id": env["d1"]})
    assert r.status_code == 400, r.text
    assert _activity_row(env, aid)["factor_id"] == fp["fid"]
    assert _journal(env, aid) == []


# --- the same figure in a product LCA ------------------------------------------------------

def _lca(env):
    r = env["client"].post("/lca/assessments", headers=env["hdr"], params={
        "name": "PP part", "standard": "iso_14067", "functional_unit": "1 part"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _lca_item(env, assessment, fid):
    return env["client"].post(f"/lca/assessments/{assessment}/items", headers=env["hdr"],
                              params={"stage": "materials", "quantity": 100, "unit": "kg",
                                      "factor_id": fid})


@CASES
def test_an_lca_item_refuses_a_superseded_footprint(env, superseded):
    fp = _footprint(env, superseded)
    r = _lca_item(env, _lca(env), fp["fid"])
    if not superseded:
        assert r.status_code == 200, r.text
        return
    _assert_names_the_correction(r, fp)


def test_an_lca_report_excludes_an_item_whose_footprint_was_withdrawn_since(env):
    c, hdr = env["client"], env["hdr"]
    a = _import(env, _doc())
    fid = c.post(f"/pact/footprints/{a['id']}/materialise", headers=hdr).json()["factor_id"]
    assessment = _lca(env)
    assert _lca_item(env, assessment, fid).status_code == 200
    before = c.get(f"/reports/lca/{assessment}", headers=hdr).json()
    assert before["total_co2e_kg"] == pytest.approx(420.0) and before["complete"] is True
    b = _import(env, _doc(precedingPfIds=[a["pf_id"]]))
    after = c.get(f"/reports/lca/{assessment}", headers=hdr).json()
    assert after["total_co2e_kg"] == pytest.approx(0.0), after
    assert after["complete"] is False
    (ex,) = after["excluded"]
    assert a["pf_id"] in ex["error"] and b["pf_id"] in ex["error"], ex


# --- every caller that computes a run looks first --------------------------------------

def _callers(name):
    """Every function in the application and its scripts that calls `name`, with the
    names of everything it calls, each at its first line."""
    import ast
    out = {}
    for path in sorted([*(ROOT / "app").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]):
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = {}
            for n in sorted((n for n in ast.walk(fn) if isinstance(n, ast.Call)),
                            key=lambda n: n.lineno):
                calls.setdefault(getattr(n.func, "id", getattr(n.func, "attr", None)),
                                 n.lineno)
            if name in calls:
                out[f"{path.relative_to(ROOT)}::{fn.name}"] = calls
    return out


def test_every_caller_that_computes_a_run_releases_withdrawn_bindings_first():
    """compute_co2e itself must stay free of PACT (test_pact_factor pins that), so the
    release, and the run's last look as it commits, live around it, in ONE wrapper:
    pact_withdrawal.compute_current. A caller added later that computed a run without it
    would put the withdrawn figure straight back into the inventory: this pins that
    nothing in the application or its scripts calls compute_co2e but the wrapper, that
    the wrapper releases before it computes, and that both run routes use it."""
    engine = _callers("compute_co2e")
    assert set(engine) == {"app/services/pact_withdrawal.py::compute_current"}, set(engine)
    calls = engine["app/services/pact_withdrawal.py::compute_current"]
    assert calls["release_withdrawn_bindings"] < calls["compute_co2e"], calls
    assert "_last_look" in calls, calls
    assert set(_callers("compute_current")) >= {
        "app/main.py::run_calculation", "app/services/demo_seed.py::_load"}
    # POST /demo/seed computes through that loader (services/demo_seed.load_sample_data).
    assert "load_sample_data" in _callers("load_sample_data").get(
        "app/main.py::seed_demo_data", {})


# --- one rule, in Python and in SQL ---------------------------------------------------------

def test_the_resolvers_sql_and_the_helper_agree_on_every_kind_of_factor(db):
    """`usable_factor_clause` (the resolver) and `withdrawn_footprint` (every explicit
    path) are the same rule twice. Pinned against each other, as gas breakdowns are."""
    from app.models import EmissionFactor
    from app.services.pact_factor import usable_factor_clause, withdrawn_footprint
    mine, theirs = Organisation(name="Mine"), Organisation(name="Theirs")
    db.add_all([mine, theirs]); db.commit()

    def footprint(org, pf_id, status="Active", direction="received"):
        db.add(ProductFootprint(organisation_id=org.id, direction=direction, pf_id=pf_id,
                                spec_version="3.0.3", status=status, document="{}",
                                declared_unit_amount=1.0))

    def factor(version, source="PACT", org=mine):
        f = EmissionFactor(organisation_id=org.id if org else None, source=source,
                           version=version, geography="DE", year=2027, category="polymer",
                           subcategory="", unit="kg", gwp_set="AR6", value=4.2,
                           method_type="supplier_specific")
        db.add(f); db.flush()
        return f.id

    footprint(mine, "aaaaaaaa-0000-4000-8000-000000000001")
    footprint(mine, "aaaaaaaa-0000-4000-8000-000000000002", status="Deprecated")
    footprint(mine, "aaaaaaaa-0000-4000-8000-000000000003", direction="published")
    footprint(theirs, "aaaaaaaa-0000-4000-8000-000000000004")
    footprint(mine, "aaaaaaaa-0000-4000-8000-00000000000a")
    usable = {
        factor("aaaaaaaa-0000-4000-8000-000000000001"): True,      # held, received, Active
        factor("AAAAAAAA-0000-4000-8000-00000000000A"): True,      # ids compare caselessly
        factor("aaaaaaaa-0000-4000-8000-000000000001", source="T"): True,   # not PACT
        factor(None, source=None): True,
        factor("aaaaaaaa-0000-4000-8000-000000000002"): False,     # Deprecated
        factor("aaaaaaaa-0000-4000-8000-000000000003"): False,     # our own, published
        factor("aaaaaaaa-0000-4000-8000-000000000004"): False,     # another tenant holds it
        factor("aaaaaaaa-0000-4000-8000-000000000009"): False,     # held by nobody
        factor("aaaaaaaa-0000-4000-8000-000000000001", org=None): False,    # no tenant
        factor(None): False,
    }
    db.commit()
    sql = {i for (i,) in db.query(EmissionFactor.id).filter(usable_factor_clause())}
    helper = {i for i in usable if withdrawn_footprint(db, db.get(EmissionFactor, i)) is None}
    assert sql == helper == {i for i, ok in usable.items() if ok}


def test_a_released_line_is_not_priced_by_a_factor_already_loaded_in_the_session(db):
    """The release clears the foreign key; a relationship loaded earlier in the same
    session would still hand the engine the withdrawn factor object."""
    from app.models import EmissionFactor
    from app.services.calc import compute_co2e
    from app.services.pact_factor import materialise
    from app.services.pact_withdrawal import release_withdrawn_bindings
    from app.services.pact_store import import_footprint
    org = Organisation(name="Session"); db.add(org); db.commit()
    a_doc = _doc()
    a_row = db.get(ProductFootprint, import_footprint(db, org.id, a_doc)["id"])
    fid = materialise(db, a_row)["factor_id"]
    import_footprint(db, org.id, _doc(precedingPfIds=[a_doc["id"]]))
    act = _activity(db, org)
    act.factor_id, act.mapping_status = fid, "overridden"     # left there before the guard
    db.commit()
    assert db.get(ActivityRecord, act.id).factor.value == pytest.approx(4.2)   # now loaded
    assert [r["activity_id"] for r in release_withdrawn_bindings(db, org.id)] == [act.id]
    run = compute_co2e(db, org.id)
    assert (run.total_co2e, run.mapped, run.unmapped) == (0.0, 0, 1)
    assert db.get(EmissionFactor, fid) is not None      # the factor itself is kept, for filed runs


# --- the same, on the schema the migrations build ------------------------------------------

@pytest.fixture(scope="module")
def migrated_db(tmp_path_factory):
    import os
    import subprocess
    import sys
    path = tmp_path_factory.mktemp("pact_withdrawn") / "head.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env,
                          cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


def test_the_whole_story_on_the_migrated_schema(migrated_db):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import main as main_mod
    engine = create_engine(f"sqlite:///{migrated_db}",
                           connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app)
        made = c.post("/organisations", params={"name": "Migrated"}).json()
        env = {"client": c, "hdr": {"X-API-Key": made["api_key"]}, "Session": Session,
               "org_id": made["id"]}
        a = _import(env, _doc())
        fid = c.post(f"/pact/footprints/{a['id']}/materialise", headers=env["hdr"],
                     params={"category": "polymer"}).json()["factor_id"]
        bound = _purchase(env)
        assert c.post(f"/pact/factors/{fid}/bind", headers=env["hdr"],
                      params={"activity_ids": str(bound)}).status_code == 200
        b = _import(env, _doc(precedingPfIds=[a["pf_id"]]))
        assert b.get("bindings_released") == 1, b
        assert _activity_row(env, bound)["status"] == "needs_review"
        assert c.post(f"/mappings/{bound}/override", headers=env["hdr"],
                      params={"factor_id": fid}).status_code == 409
        mapping, new = _upload(env, "2027-03-01,polymer,Acme Chemicals GmbH,new PP purchase,"
                                    "100,kg,DE")
        # The new line is offered the industry average, coarsely, for review; the withdrawn
        # figure, though the line names its supplier, is not offered at all. `bound` is left
        # waiting for a person.
        assert mapping == {"auto": 0, "needs_review": 1, "unmapped": 0}
        assert fid not in (_activity_row(env, new)["factor_id"],
                           _activity_row(env, new)["suggested"])
        assert _activity_row(env, bound) == {"factor_id": None, "status": "needs_review",
                                             "basis": "pact_footprint_withdrawn",
                                             "suggested": None}
        run = _run(env)
        assert "supplier_specific" not in run["method_split"]["co2e_by_method"]
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()

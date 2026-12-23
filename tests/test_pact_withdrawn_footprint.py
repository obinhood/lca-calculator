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

import pytest

from app.models import ActivityRecord, MappingAuditEvent, Organisation, ProductFootprint
from tests.meter_register_util import api
from tests.test_pact_factor import _activity, _doc

UNHELD = "ffffffff-0000-4000-8000-000000000000"     # a footprint this tenant never held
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
    """Suggested while Active (category_only: the only polymer factor), approved after."""
    c, hdr = env["client"], env["hdr"]
    a = _import(env, _doc())
    fid = c.post(f"/pact/footprints/{a['id']}/materialise", headers=hdr,
                 params={"category": "polymer"}).json()["factor_id"]
    mapping, aid = _upload(env, "2027-03-01,polymer,,coarse PP purchase,100,kg,GB")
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
    # An EXACT match for the factor A became: category, subcategory (the supplier) and geo.
    mapping, aid = _upload(env, "2027-03-01,polymer,Acme Chemicals GmbH,new PP purchase,"
                                "100,kg,DE")
    row = _activity_row(env, aid)
    if not superseded:
        assert (mapping["auto"], row["factor_id"], row["basis"]) == (1, fp["fid"], "exact")
        return
    assert row["factor_id"] != fp["fid"] and row["suggested"] != fp["fid"], row
    # Nothing else in this tenant's catalogue is polymer: like a supersedes_id-superseded
    # factor, the withdrawn one is simply not a candidate, and the row waits unmapped.
    assert mapping == {"auto": 0, "needs_review": 0, "unmapped": 1}
    run = _run(env)
    assert "supplier_specific" not in run["method_split"]["co2e_by_method"], run["method_split"]


def test_upload_binds_the_correction_once_it_is_materialised(env):
    """The resolver falls through to the chain's current footprint, not to nothing."""
    fp = _footprint(env, True, category="polymer")
    b_row = fp["second"]["id"]
    b_fid = env["client"].post(f"/pact/footprints/{b_row}/materialise", headers=env["hdr"],
                               params={"category": "polymer"}).json()["factor_id"]
    mapping, aid = _upload(env, "2027-03-01,polymer,Acme Chemicals GmbH,new PP purchase,"
                                "100,kg,DE")
    assert mapping["auto"] == 1 and _activity_row(env, aid)["factor_id"] == b_fid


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

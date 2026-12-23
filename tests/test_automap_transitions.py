"""Each mapping transition happens, and is journalled, once, however many passes run.

An upload's mapping pass is org-wide: it proposes a factor for every unmapped and
needs_review activity of the organisation, earlier uploads' as well as its own. Two
uploads in flight at once (two workers, or one now that handlers run in the threadpool)
each read those rows, and each then wrote what it had decided over whatever had been
written since: one row journalled `auto_mapped` twice, from `unmapped` both times, and
counted by both uploads. A person's decision landing mid-pass was overwritten the same
way, and so was a supplier's withdrawal of the factor the pass was about to bind.

These run the real app on a FILE database the migrations built, behind the engine the app
builds, each session its own connection. One pass is parked inside its proposal for a named
activity while the other writer runs to the end, and each case is paired with its control,
which differs in the cause alone: the same calls, one after the other.
"""
import io
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import SessionLocal, _make_engine
from app.models import ActivityRecord, EmissionFactor, MappingAuditEvent
from tests.test_pact_factor import _doc

ROOT = Path(__file__).resolve().parents[1]

UNHELD = "ffffffff-0000-4000-8000-000000000000"     # a footprint this tenant never held
HEADER = "date,category,subcategory,description,quantity,unit,geo\n"
X = ("2025-01-15,electricity,,X one,1000,kWh,GB", "2025-02-15,electricity,,X two,900,kWh,GB")
Y = ("2025-03-15,electricity,,Y one,800,kWh,GB", "2025-04-15,electricity,,Y two,700,kWh,GB")


@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    """The schema `alembic upgrade head` builds, once; each test runs on a copy."""
    path = tmp_path_factory.mktemp("automap") / "head.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{path}", "PYTHONPATH": str(ROOT)}
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env,
                          cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return path


@pytest.fixture
def live(tmp_path, migrated):
    path = tmp_path / "automap.db"
    shutil.copyfile(migrated, path)
    engine = _make_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})
    with Session() as db:                       # an exact match for GB electricity
        db.add(_factor("electricity", "GB", "kWh", 0.2))
        db.commit()

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app)
        made = c.post("/organisations", params={"name": "Automap"}).json()
        yield {"client": c, "hdr": {"X-API-Key": made["api_key"]}, "Session": Session,
               "path": path}
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


def _factor(category, geography, unit, value, subcategory=""):
    return EmissionFactor(source="TEST", version="1", geography=geography, year=2024,
                          category=category, subcategory=subcategory, unit=unit,
                          gwp_set="AR6", value=value, method_type="average_data")


def _add_factor(live, *args):
    with live["Session"]() as db:
        f = _factor(*args)
        db.add(f)
        db.commit()
        return f.id


def _upload_response(live, name, *lines):
    body = (HEADER + "".join(f"{line}\n" for line in lines)).encode()
    return live["client"].post("/activities/upload_csv", headers=live["hdr"],
                               files={"file": (f"{name}.csv", io.BytesIO(body), "text/csv")})


def _upload(live, name, *lines):
    r = _upload_response(live, name, *lines)
    assert r.status_code == 200, r.text
    return r.json()


def _post(live, path, **params):
    return live["client"].post(path, headers=live["hdr"], params=params or None)


def _import(live, doc):
    r = live["client"].post("/pact/footprints/import", headers=live["hdr"], json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _materialised(live, **params):
    """Footprint A (4.2 kg/kg from Acme Chemicals GmbH, DE), held and materialised."""
    a = _import(live, _doc())
    m = _post(live, f"/pact/footprints/{a['id']}/materialise", **params)
    assert m.status_code == 200, m.text
    return a, m.json()["factor_id"]


# A purchase naming A's supplier, the only kind of row an upload offers a footprint to
# (resolver_rules.supplier_footprints): for review, never bound.
NAMED = "2027-03-01,polymer,Acme Chemicals GmbH,named PP purchase,100,kg,GB"


@contextmanager
def _as_uploads_once_bound_footprints():
    """The pass as it was before uploads stopped binding footprints (pact-numbers-02): a
    row naming the supplier was bound to its footprint's factor at basis exact. Such
    bindings are still in inventories, and a withdrawal releases them as the engine's."""
    from app.services import resolver
    real = resolver.propose_mapping

    def propose(*args, **kw):
        hit = real(*args, **kw)
        if hit and hit[1] == "supplier_footprint":
            return hit[0], "exact", resolver.CONFIDENCE["exact"]
        return hit
    resolver.propose_mapping = propose
    try:
        yield
    finally:
        resolver.propose_mapping = real


def _correction(a, superseded=True):
    """A's correction (3.8 kg/kg), or, for a control, a correction of an unheld footprint."""
    return _doc(precedingPfIds=[a["pf_id"] if superseded else UNHELD],
                pcf={"pcfExcludingBiogenicUptake": "38.0", "fossilGhgEmissions": "37.2"})


def _id(live, description):
    with live["Session"]() as db:
        return db.query(ActivityRecord.id).filter(
            ActivityRecord.description == description).one()[0]


def _row(live, description):
    with live["Session"]() as db:
        a = db.get(ActivityRecord, _id(live, description))
        return {"factor_id": a.factor_id, "status": a.mapping_status,
                "basis": a.mapping_basis, "confidence": a.mapping_confidence,
                "suggested": a.suggested_factor_id}


def _journal(live):
    """{description: [(action, from_status, to_factor_id), ...]}, oldest first."""
    out = {}
    with live["Session"]() as db:
        for d, action, frm, to in db.query(
                ActivityRecord.description, MappingAuditEvent.action,
                MappingAuditEvent.from_status, MappingAuditEvent.to_factor_id).join(
                ActivityRecord, ActivityRecord.id == MappingAuditEvent.activity_id).order_by(
                MappingAuditEvent.id):
            out.setdefault(d, []).append((action, frm, to))
    return out


def _queue(live):
    return [q["activity_id"] for q in live["client"].get(
        "/mappings/review", headers=live["hdr"]).json()["activities"]]


@contextmanager
def parked(monkeypatch, description, action, *, after=False):
    """Run `action` once, inside a mapping pass, at its proposal for the activity whose
    description is `description`: just before the proposal is made, or just `after`. By
    then the pass has read every row it will write. Yields a list holding what `action`
    returned."""
    from app.services import resolver
    real, fired = resolver.propose_mapping, []

    def propose(db, category, subcategory, desc, geo, *args, **kw):
        here = not fired and desc == description
        if here and not after:
            fired.append(None)              # before acting: the action's own pass proposes
            fired[0] = action()             # too, and must not fire this again
        out = real(db, category, subcategory, desc, geo, *args, **kw)
        if here and after:
            fired.append(None)
            fired[0] = action()
        return out

    monkeypatch.setattr(resolver, "propose_mapping", propose)
    try:
        yield fired
    finally:
        monkeypatch.setattr(resolver, "propose_mapping", real)


def _skip_notes(body):
    return [i for i in body["issues"] if "mapping pass" in i]


def _write_lock_free(live):
    """Whether another connection could begin writing now. SQLite's write lock is
    database-wide, so a pass holding it while it proposes stops every other writer."""
    raw = sqlite3.connect(live["path"], timeout=0)
    try:
        raw.execute("BEGIN IMMEDIATE")
        raw.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        raw.close()


# --- two passes over the same rows ---------------------------------------------------------

@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_two_uploads_journal_and_count_each_transition_once(live, monkeypatch, racing):
    """X's pass has read its rows, and proposed for the first, when Y is uploaded and mapped
    to the end; Y's pass, being org-wide, maps X's rows too. Then X writes what it decided.
    X holds no lock while it proposes, so Y is not kept waiting. Control: X, then Y."""
    if racing:
        free = []

        def y_meanwhile():
            free.append(_write_lock_free(live))
            return _upload(live, "Y", *Y) if free[0] else None

        with parked(monkeypatch, "X two", y_meanwhile) as fired:
            x = _upload(live, "X", *X)
        assert fired, "Y never ran inside X's pass"
        assert free == [True], "X's pass held the write lock while it was proposing"
        y = fired[0]
    else:
        x, y = _upload(live, "X", *X), _upload(live, "Y", *Y)
    with live["Session"]() as db:
        gb = db.query(EmissionFactor.id).filter(EmissionFactor.geography == "GB").one()[0]
    once = [("auto_mapped", "unmapped", gb)]
    assert _journal(live) == {d: once for d in ("X one", "X two", "Y one", "Y two")}
    for d in ("X one", "X two", "Y one", "Y two"):
        assert (_row(live, d)["factor_id"], _row(live, d)["status"]) == (gb, "auto")
    # Every transition is counted once, by the pass that made it: four rows, four.
    assert x["mapping"]["auto"] + y["mapping"]["auto"] == 4
    if not racing:
        assert x["mapping"] == y["mapping"] == {"auto": 2, "needs_review": 0, "unmapped": 0}
        assert _skip_notes(x) == _skip_notes(y) == []
        return
    assert y["mapping"] == {"auto": 4, "needs_review": 0, "unmapped": 0}, y
    assert x["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 0}, x
    notes = _skip_notes(x)                      # and X says why its rows are not counted
    assert len(notes) == 1 and notes[0].startswith("2 rows "), x
    assert _skip_notes(y) == []


# --- a person's decision made while a pass is running -------------------------------------

@pytest.mark.parametrize("refreshed", [True, False],
                         ids=["a_better_suggestion", "the_same_suggestion"])
@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_a_line_approved_mid_pass_keeps_the_basis_it_was_approved_on(live, monkeypatch,
                                                                      racing, refreshed):
    """The pass read the line awaiting review; a person approves it; the pass writes the
    line's suggestion: a better one the catalogue gained meanwhile, or the same one, which
    leaves nothing to write. The approval stands, its basis is not rewritten, and the line
    is not counted as awaiting review. Control: the approval and the factor land first."""
    r = _upload(live, "R", "2025-02-01,electricity,,Berlin office,500,kWh,DE")
    assert r["mapping"]["needs_review"] == 1
    before = _row(live, "Berlin office")
    assert (before["status"], before["basis"]) == ("needs_review", "category_only")
    aid = _id(live, "Berlin office")

    def decided():
        assert _post(live, f"/mappings/{aid}/approve").status_code == 200
        if refreshed:
            _add_factor(live, "electricity", "Global", "kWh", 0.5)

    line = "2025-01-15,electricity,,P one,10,kWh,GB"
    if racing:
        with parked(monkeypatch, "Berlin office", decided) as fired:
            p = _upload(live, "P", line)
        assert fired, "the approval never ran inside the pass"
    else:
        decided()
        p = _upload(live, "P", line)
    assert _row(live, "Berlin office") == {**before, "status": "approved",
                                           "factor_id": before["suggested"]}
    assert [e[0] for e in _journal(live)["Berlin office"]] == ["suggested", "approved"]
    # The line is not counted as awaiting review by a pass that did not leave it so.
    assert p["mapping"] == {"auto": 1, "needs_review": 0, "unmapped": 0}, p


@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_a_persons_binding_released_mid_pass_still_waits_for_a_person(live, monkeypatch,
                                                                      racing):
    """The pass read the line awaiting review with a suggestion. Meanwhile a person approves
    it, its supplier withdraws that footprint (the release puts the line back in the queue,
    status needs_review again), and an industry average exact match appears. Status and
    factor are what the pass read; the suggestion and the basis are not. The pass must not
    swap the person's supplier figure for the average. Control: all of it lands first."""
    a, fa = _materialised(live, category="polymer")
    _upload(live, "R", NAMED)
    assert _row(live, "named PP purchase")["suggested"] == fa
    aid = _id(live, "named PP purchase")

    def decided_then_withdrawn():
        assert _post(live, f"/mappings/{aid}/approve").status_code == 200
        assert _import(live, _correction(a))["bindings_released"] == 1
        return _add_factor(live, "polymer", "GB", "kg", 1.5, "Acme Chemicals GmbH")

    line = "2027-04-01,steel,,P purchase,5,kg,GB"
    if racing:
        with parked(monkeypatch, "named PP purchase", decided_then_withdrawn) as fired:
            p = _upload(live, "P", line)
        assert fired, "the approval never ran inside the pass"
    else:
        decided_then_withdrawn()
        p = _upload(live, "P", line)
    assert _row(live, "named PP purchase") == {
        "factor_id": None, "status": "needs_review", "basis": "pact_footprint_withdrawn",
        "confidence": None, "suggested": None}
    assert [e[0] for e in _journal(live)["named PP purchase"]] == [
        "suggested", "approved", "unmapped"]
    assert aid in _queue(live)
    assert p["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 1}, p


# --- the factor withdrawn between the proposal and the write -------------------------------

@pytest.mark.parametrize("superseded", [True, False], ids=["superseded", "control_still_active"])
def test_no_suggestion_is_written_on_a_footprint_withdrawn_mid_pass(
        live, monkeypatch, superseded):
    """The pass proposes the supplier's factor for review (the row names the supplier)
    while A is Active; A's correction commits before the pass writes, and its release finds
    nothing to release. The write takes effect only while the factor is still usable.
    Control: the second import corrects a footprint this tenant never held, so A stays
    Active and the line waits for review with A's factor suggested. No upload binds it."""
    a, fa = _materialised(live, category="polymer")
    line = "2027-03-01,polymer,Acme Chemicals GmbH,new PP purchase,100,kg,DE"
    with parked(monkeypatch, "new PP purchase",
                lambda: _import(live, _correction(a, superseded)), after=True) as fired:
        body = _upload(live, "N", line)
    assert fired, "the correction never ran inside the pass"
    assert fired[0]["bindings_released"] == 0       # it looked before the binding existed
    row = _row(live, "new PP purchase")
    if not superseded:
        assert (row["factor_id"], row["suggested"], row["status"], row["basis"]) == (
            None, fa, "needs_review", "supplier_footprint"), row
        assert body["mapping"] == {"auto": 0, "needs_review": 1, "unmapped": 0}
        return
    assert row["factor_id"] != fa and row["suggested"] != fa, row
    assert "new PP purchase" not in _journal(live), _journal(live)
    # Not this pass's decision: not counted, and the answer says so.
    assert body["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 0}, body
    notes = _skip_notes(body)
    assert len(notes) == 1 and notes[0].startswith("1 row "), body
    run = _post(live, "/calculate/run")
    assert run.status_code == 200, run.text
    assert "supplier_specific" not in run.json()["method_split"]["co2e_by_method"]


# --- a binding released by a withdrawal: whose it was decides who maps it next -------------

def _bound_by(live, binder, fa):
    """A line bound to A's factor by `binder`: its description."""
    if binder == "auto":                # bound by an upload, as uploads did before
        with _as_uploads_once_bound_footprints():
            _upload(live, "B", "2027-03-01,polymer,Acme Chemicals GmbH,the line,100,kg,DE")
        assert _row(live, "the line")["status"] == "auto"
        return
    _upload(live, "B", "2027-03-01,polymer,Acme Chemicals GmbH,the line,100,kg,GB")
    aid = _id(live, "the line")
    assert _row(live, "the line")["suggested"] == fa
    r = {"approved": lambda: _post(live, f"/mappings/{aid}/approve"),
         "overridden": lambda: _post(live, f"/mappings/{aid}/override", factor_id=fa),
         "pact_bound": lambda: _post(live, f"/pact/factors/{fa}/bind",
                                     activity_ids=str(aid))}[binder]()
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("binder", ["auto", "approved", "overridden", "pact_bound"])
def test_a_released_binding_no_person_made_is_proposed_again_and_a_persons_waits(
        live, binder):
    """A's correction releases the line, whoever bound it. Then the correction's factor is
    materialised and another file is uploaded. A binding the engine made is the engine's to
    make again; one a person approved, overrode or bound waits for a person. The engine
    makes it only on a reference factor: the correction's is a footprint, which prices only
    what its buyer binds (pact-numbers-02), so an upload leaves the line as released, and
    only an exact reference factor, once there, brings the engine's binding back."""
    a, fa = _materialised(live, category="polymer")
    _bound_by(live, binder, fa)
    assert _row(live, "the line")["factor_id"] == fa
    b = _import(live, _correction(a))
    assert b["bindings_released"] == 1, b
    fb = _post(live, f"/pact/footprints/{b['id']}/materialise",
               category="polymer").json()["factor_id"]
    released = _row(live, "the line")
    aid, before = _id(live, "the line"), _journal(live)["the line"]
    assert (released["factor_id"], released["status"]) == (None, "needs_review")
    assert aid in _queue(live)

    nxt = _upload(live, "U", "2027-04-01,steel,,unrelated purchase,5,kg,DE")
    assert (_row(live, "the line"), _journal(live)["the line"]) == (released, before)
    assert aid in _queue(live) and fb not in (released["factor_id"], released["suggested"])
    assert nxt["mapping"] == {"auto": 0, "needs_review": int(binder == "auto"),
                              "unmapped": 1}, nxt

    ref = _add_factor(live, "polymer", "DE", "kg", 1.5, "Acme Chemicals GmbH")   # exact
    again = _upload(live, "V", "2027-04-02,steel,,another purchase,5,kg,DE")
    row, journal = _row(live, "the line"), _journal(live)["the line"]
    if binder != "auto":
        assert row == released == {"factor_id": None, "status": "needs_review",
                                   "basis": "pact_footprint_withdrawn",
                                   "confidence": None, "suggested": None}
        assert journal == before
        assert aid in _queue(live)
        assert again["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 2}, again
        return
    assert released["basis"] == "pact_footprint_withdrawn_auto", released
    assert (row["factor_id"], row["status"]) == (ref, "auto"), row
    assert journal == before + [("auto_mapped", "needs_review", ref)]
    assert aid not in _queue(live)
    assert again["mapping"] == {"auto": 1, "needs_review": 0, "unmapped": 2}, again
    run = _post(live, "/calculate/run").json()          # 100 kg x 1.5, nothing supplier's
    assert run["method_split"]["co2e_by_method"] == {"average_data": pytest.approx(150.0)}


@pytest.mark.parametrize("binder", ["auto", "pact_bound"])
def test_a_person_meets_a_released_automatic_binding_as_a_released_one(live, binder):
    """Before the next pass, a person may act on the line in the queue. Approving says
    there is nothing to approve, and why, and (for the engine's binding only) that the
    next pass proposes again; an override replaces the reason it was queued."""
    a, fa = _materialised(live, category="polymer")
    _bound_by(live, binder, fa)
    _import(live, _correction(a))
    aid = _id(live, "the line")
    r = _post(live, f"/mappings/{aid}/approve")
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "no suggestion to approve" in detail and "withdrawn" in detail, detail
    assert ("next upload's mapping pass" in detail) is (binder == "auto"), detail
    # ...and promises only what the pass does: a reference factor, never a footprint's.
    assert ("bound only by request" in detail) is (binder == "auto"), detail
    industry = _add_factor(live, "polymer", "GB", "kg", 1.5)
    r = _post(live, f"/mappings/{aid}/override", factor_id=industry)
    assert r.status_code == 200, r.text
    assert (_row(live, "the line")["status"], _row(live, "the line")["basis"]) == (
        "overridden", None)


# --- a row gone before the pass writes -----------------------------------------------------

@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_a_row_deleted_mid_pass_leaves_the_rest_of_the_pass_standing(live, monkeypatch,
                                                                     racing):
    """The pass read an older row it can now map; the row is erased before the pass writes.
    The write was unconditional, so it found no row, the whole pass rolled back, and the
    upload answered 207 with its own rows unmapped. Control: the erasure lands first."""
    _upload(live, "S", "2025-01-01,steel,,old steel,5,kg,GB")       # nothing fits yet
    assert _row(live, "old steel")["status"] == "unmapped"
    _add_factor(live, "steel", "GB", "kg", 2.0)                     # now something does
    sid = _id(live, "old steel")

    def erased():
        r = live["client"].delete(f"/activities/{sid}", headers=live["hdr"])
        assert r.status_code == 200 and r.json()["action"] == "deleted", r.text
        return r

    if racing:
        with parked(monkeypatch, "old steel", erased) as fired:
            r = _upload_response(live, "X", X[0])
        assert fired, "the erasure never ran inside the pass"
    else:
        erased()
        r = _upload_response(live, "X", X[0])
    assert r.status_code == 200, r.text
    assert (_row(live, "X one")["status"], r.json()["mapping"]["auto"]) == ("auto", 1), r.json()
    assert list(_journal(live)) == ["X one"]

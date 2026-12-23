"""A withdrawn PACT figure under concurrency: what the sequential tests cannot reach.

tests/test_pact_withdrawn_footprint.py pins every path one request at a time. These run
the real app on a FILE database, where every session is its own connection, and force
the interleavings the review found: a statement hook runs a competing request at the
moment one is about to write, and that request commits as a concurrent client's would.

Each case is paired with its control, which differs in the CAUSE alone.
"""
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base, SessionLocal
from app.models import ActivityRecord, MappingAuditEvent, Organisation
from tests.test_pact_factor import _activity, _doc

UNHELD = "ffffffff-0000-4000-8000-000000000000"     # a footprint this tenant never held
FIRST_WRITE = ("UPDATE ACTIVITIES", "INSERT INTO MAPPING_AUDIT_EVENTS")


@pytest.fixture
def live(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    # Configured as the application's own sessions are (autoflush OFF): a path that must
    # flush before it looks has to do so itself, as it does in production.
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        c = TestClient(main_mod.app)
        made = c.post("/organisations", params={"name": "Race"}).json()
        yield {"client": c, "hdr": {"X-API-Key": made["api_key"]}, "Session": Session,
               "org_id": made["id"], "engine": engine}
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


@contextmanager
def before_first(engine, starts, action, *, has=(), lacks=()):
    """Run `action` once, just before the first statement that starts with `starts` (a
    string, or a tuple of them), contains every string in `has` and none in `lacks`
    (whitespace-folded, upper case). Yields a list holding what `action` returned."""
    fired = []

    def hook(conn, cursor, statement, params, context, executemany):
        s = " ".join(statement.split()).upper()
        if (not fired and s.startswith(starts) and all(h in s for h in has)
                and not any(x in s for x in lacks)):
            fired.append(None)                      # before acting: the action's own SQL
            fired[0] = action()                     # must not fire the hook again

    event.listen(engine, "before_cursor_execute", hook)
    try:
        yield fired
    finally:
        event.remove(engine, "before_cursor_execute", hook)


def _post(live, path, **params):
    return live["client"].post(path, headers=live["hdr"], params=params or None)


def _import(live, doc):
    r = live["client"].post("/pact/footprints/import", headers=live["hdr"], json=doc)
    assert r.status_code == 200, r.text
    return r.json()


def _materialised(live, **params):
    a = _import(live, _doc())
    m = _post(live, f"/pact/footprints/{a['id']}/materialise", **params)
    assert m.status_code == 200, m.text
    return a, m.json()["factor_id"]


def _correction(a, superseded=True):
    return _doc(precedingPfIds=[a["pf_id"] if superseded else UNHELD],
                pcf={"pcfExcludingBiogenicUptake": "38.0"})


def _purchase(live):
    """100 kg on an industry-average factor (1.5 kg/kg): (activity id, that factor's id)."""
    with live["Session"]() as db:
        a = _activity(db, db.get(Organisation, live["org_id"]))
        return a.id, a.factor_id


def _left_bound(live, aid, fid):
    """The state no import released: a line bound to `fid` and left there."""
    with live["Session"]() as db:
        a = db.get(ActivityRecord, aid)
        a.factor_id, a.mapping_status = fid, "overridden"
        db.commit()


def _row(live, aid):
    with live["Session"]() as db:
        a = db.get(ActivityRecord, aid)
        return (a.factor_id, a.mapping_status, a.mapping_basis)


def _journal(live, aid):
    with live["Session"]() as db:
        return [(e.action, e.from_factor_id, e.to_factor_id, e.from_status, e.actor)
                for e in db.query(MappingAuditEvent).filter(
                    MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id)]


def _priced_by_supplier(run_json):
    return run_json["method_split"]["co2e_by_method"].get("supplier_specific")


# --- the release writes a line only while it still rests on the withdrawn figure ----------

@pytest.mark.parametrize("trigger", ["run", "reimport"])
def test_a_release_leaves_a_decision_committed_after_it_looked(live, trigger):
    """The release reads the bound lines, then writes them. A person's override that
    commits in between is a decision the release knew nothing of: it stands, and the
    journal does not invent a transition from a factor the line had already left."""
    a, fa = _materialised(live)
    b_doc = _correction(a)
    _import(live, b_doc)
    aid, industry = _purchase(live)
    _left_bound(live, aid, fa)
    with before_first(live["engine"], "UPDATE ACTIVITIES",
                      lambda: _post(live, f"/mappings/{aid}/override", factor_id=industry)
                      ) as fired:
        if trigger == "run":
            done = _post(live, "/calculate/run")
        else:                               # an identical re-import runs the release again
            done = live["client"].post("/pact/footprints/import", headers=live["hdr"],
                                       json=b_doc)
    assert fired and fired[0].status_code == 200, "the override never ran"
    assert done.status_code == 200, done.text
    assert _row(live, aid) == (industry, "overridden", "category_only")
    assert [e[0] for e in _journal(live, aid)] == ["overridden"], _journal(live, aid)
    if trigger == "run":
        assert done.json()["total_co2e"] == pytest.approx(150.0)
        assert _priced_by_supplier(done.json()) is None
    else:
        assert done.json()["bindings_released"] == 0


def test_two_releases_racing_journal_the_release_once(live):
    """A second run releases the line while the first is about to: one release, one event."""
    a, fa = _materialised(live)
    _import(live, _correction(a))
    aid, _ = _purchase(live)
    _left_bound(live, aid, fa)
    with before_first(live["engine"], "UPDATE ACTIVITIES",
                      lambda: _post(live, "/calculate/run")) as fired:
        first = _post(live, "/calculate/run")
    assert fired and fired[0].status_code == 200 and first.status_code == 200, first.text
    released = [e for e in _journal(live, aid) if e[0] == "unmapped"]
    assert released == [("unmapped", fa, None, "overridden", "engine")], _journal(live, aid)
    assert _row(live, aid) == (None, "needs_review", "pact_footprint_withdrawn")
    for run in (fired[0].json(), first.json()):
        assert _priced_by_supplier(run) is None and run["total_co2e"] == pytest.approx(0.0)


def test_the_control_with_nothing_racing_releases_once(live):
    """The same two runs one after the other: the first releases, the second finds nothing."""
    a, fa = _materialised(live)
    _import(live, _correction(a))
    aid, _ = _purchase(live)
    _left_bound(live, aid, fa)
    assert _post(live, "/calculate/run").status_code == 200
    assert _post(live, "/calculate/run").status_code == 200
    assert [e[0] for e in _journal(live, aid)] == ["unmapped"]


# --- a person's binding that loses the race to the correction ------------------------------

def _upload(live, line):
    import io
    csv = f"date,category,subcategory,description,quantity,unit,geo\n{line}\n".encode()
    r = live["client"].post("/activities/upload_csv", headers=live["hdr"],
                            files={"file": ("a.csv", io.BytesIO(csv), "text/csv")})
    assert r.status_code == 200, r.text
    with live["Session"]() as db:
        return db.query(ActivityRecord.id).filter(
            ActivityRecord.description == line.split(",")[3]).one()[0]


def _a_person_binds(live, path):
    """Footprint A materialised, a line, and the call by which a person binds the line to
    A's factor: (A, A's factor, the line, the call, the journal action it writes)."""
    if path == "approve":           # suggested while A is Active: the only polymer factor
        a, fa = _materialised(live, category="polymer")
        aid = _upload(live, "2027-03-01,polymer,,coarse PP purchase,100,kg,GB")
        with live["Session"]() as db:
            assert db.get(ActivityRecord, aid).suggested_factor_id == fa
        return a, fa, aid, (lambda: _post(live, f"/mappings/{aid}/approve")), "approved"
    a, fa = _materialised(live)
    aid, _ = _purchase(live)
    if path == "bind":
        return a, fa, aid, (lambda: _post(live, f"/pact/factors/{fa}/bind",
                                          activity_ids=str(aid))), "pact_bound"
    return a, fa, aid, (lambda: _post(live, f"/mappings/{aid}/override",
                                      factor_id=fa)), "overridden"


@pytest.mark.parametrize("superseded", [True, False], ids=["superseded", "control"])
@pytest.mark.parametrize("path", ["bind", "override", "approve"])
def test_a_binding_written_after_the_correction_committed_is_refused(live, path, superseded):
    """The path looked while A was Active; the correction commits before the path writes.
    Its own release looked before the binding existed and found nothing, so a binding
    committed now would rest on the withdrawn figure with nothing left to release it.
    The path looks again under its own write, and refuses. Control: the second import
    corrects a footprint this tenant never held, so A stays Active and the binding holds."""
    a, fa, aid, call, action = _a_person_binds(live, path)
    before = _row(live, aid)
    # Before the path's FIRST write, whichever the flush emits first.
    with before_first(live["engine"], FIRST_WRITE,
                      lambda: _import(live, _correction(a, superseded))) as fired:
        r = call()
    assert fired, "the correction never ran"
    assert fired[0]["bindings_released"] == 0       # it looked before the binding existed
    if not superseded:
        assert r.status_code == 200, r.text
        assert _row(live, aid)[0] == fa
        return
    assert r.status_code == 409, (r.status_code, r.text)
    ctx = r.json()["error"]["context"]
    assert (ctx["pf_id"], ctx["superseded_by"]) == (a["pf_id"], [fired[0]["pf_id"]]), ctx
    assert _row(live, aid) == before
    assert [e for e in _journal(live, aid) if e[0] == action] == []
    run = _post(live, "/calculate/run")
    assert run.status_code == 200 and _priced_by_supplier(run.json()) is None, run.text


def test_the_look_under_a_write_share_locks_the_footprint_on_postgresql(live):
    """SQLite admits one writer, so there the flush alone makes the second look atomic.
    PostgreSQL locks rows: without FOR SHARE a correction's UPDATE of the footprint would
    not wait for the binding's commit. Control: the look before a write takes no lock."""
    from sqlalchemy.dialects import postgresql

    from app.models import EmissionFactor
    from app.services.pact_factor import withdrawn_footprint
    _, fa = _materialised(live)
    with live["Session"]() as db:
        factor = db.get(EmissionFactor, fa)
        seen = []
        event.listen(db, "do_orm_execute", lambda state: seen.append(
            str(state.statement.compile(dialect=postgresql.dialect()))))
        looks = {}
        for lock in (True, False):
            seen.clear()
            assert withdrawn_footprint(db, factor, lock=lock) is None
            looks[lock] = [s for s in seen if "product_footprints" in s]
    assert looks[True] and all(s.rstrip().endswith("FOR SHARE") for s in looks[True]), looks
    assert looks[False] and not any("FOR SHARE" in s for s in looks[False]), looks

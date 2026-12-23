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
from app.database import Base
from app.models import ActivityRecord, MappingAuditEvent, Organisation
from tests.test_pact_factor import _activity, _doc

UNHELD = "ffffffff-0000-4000-8000-000000000000"     # a footprint this tenant never held


@pytest.fixture
def live(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}",
                           connect_args={"check_same_thread": False})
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
        c = TestClient(main_mod.app)
        made = c.post("/organisations", params={"name": "Race"}).json()
        yield {"client": c, "hdr": {"X-API-Key": made["api_key"]}, "Session": Session,
               "org_id": made["id"], "engine": engine}
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


@contextmanager
def before_first(engine, starts, action, *, has=(), lacks=()):
    """Run `action` once, just before the first statement that starts with `starts`,
    contains every string in `has` and none in `lacks` (whitespace-folded, upper case).
    Yields a list that holds what `action` returned once it has fired."""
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

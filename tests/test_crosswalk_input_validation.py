"""An organisation's own crosswalk tables: every input checked at the boundary.

A review found, and a second reviewer reproduced by execution:
  * A declared chain with a hop the resolver could not read (a GL code sent as the JSON
    number 6100, a table_version sent as an array) was STORED behind a 500, and then
    failed every calculation run of the organisation with a 500.

Each test drives the real app over HTTP and FAILS on a tree without its fix by assertion:
new keys are read with `.get()`, and nothing new is imported at the top. A table that is
only setup is registered with the suite's `_register`, which sends the narrative where
that tree's endpoint reads it.
"""
import json
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base, _make_engine
from app.models import (ActivityRecord, Crosswalk, CrosswalkMapping, EmissionFactor,
                        EmissionLineItem, Organisation)
from app.services import crosswalk_tenant
from tests.test_crosswalk_propagation import _activity
from tests.test_tenant_crosswalks import (  # noqa: F401  (env is a fixture)
    COA, UNSPSC, _add, _platform, _register, _resolve, env)

GOOD = {"from_scheme": COA, "from_code": "6100", "to_scheme": UNSPSC}


def _ctx(r) -> dict:
    return (r.json().get("error") or {}).get("context") or {}


def _table(e, version="fy27", rows=(("6100", "U1"),)):
    xw = _register(e, e.preparer, version=version)["id"]
    _add(e, e.preparer, xw, [{"from_code": f, "to_code": t} for f, t in rows])
    return xw


def _new_activity(e, chain=None):
    f = e.db.query(EmissionFactor).filter(EmissionFactor.subcategory == "base").first()
    return _activity(e.db, e.a, f, chain=chain).id


def _declared(e):
    """(id, stored chain, who declared it) for every activity of organisation A."""
    s = e.Session()
    try:
        return sorted((a.id, a.crosswalk_chain, a.crosswalk_chain_actor) for a in s.query(
            ActivityRecord).filter(ActivityRecord.organisation_id == e.a.id))
    finally:
        s.close()


def _frozen(e, run_id, aid):
    s = e.Session()
    try:
        return json.loads(s.query(EmissionLineItem).filter(
            EmissionLineItem.run_id == run_id,
            EmissionLineItem.activity_id == aid).one().details)["crosswalk"]
    finally:
        s.close()


# --- a declared chain: every hop checked before anything is read or written ---------------

# A hop the resolver cannot read, and the key its refusal names (None: the hop itself).
MALFORMED = {
    "a GL code sent as a number": ({**GOOD, "from_code": 6100}, "from_code"),
    "a code sent as true": ({**GOOD, "from_code": True}, "from_code"),
    "a code sent as an array": ({**GOOD, "from_code": ["6100"]}, "from_code"),
    "a blank code": ({**GOOD, "from_code": "   "}, "from_code"),
    "a scheme sent as a number": ({**GOOD, "from_scheme": 7}, "from_scheme"),
    "no to_scheme": ({k: v for k, v in GOOD.items() if k != "to_scheme"}, "to_scheme"),
    "a version sent as an array": ({**GOOD, "table_version": ["fy27"]}, "table_version"),
    "a version sent as an object": ({**GOOD, "table_version": {"v": 1}}, "table_version"),
    "a version sent as a number": ({**GOOD, "table_version": 2027}, "table_version"),
    "a factor_source sent as a number": ({**GOOD, "factor_source": 3}, "factor_source"),
    "a hop that is not an object": ("6100", None),
}


@pytest.mark.parametrize("case", list(MALFORMED))
def test_a_malformed_hop_is_refused_naming_it_and_nothing_is_declared(env, case):
    hop, key = MALFORMED[case]
    _table(env)
    aid = _new_activity(env)
    before = _declared(env)
    r = env.c.post("/activities/crosswalk_chain", headers=env.preparer,
                   params={"activity_ids": str(aid)}, json=[GOOD, hop])
    assert r.status_code == 400, (case, r.status_code, r.text[:300])
    assert [(b.get("index"), b.get("key")) for b in _ctx(r).get("bad_hops", [])] == \
        [(1, key)]
    assert "nothing was declared" in r.json()["detail"]
    assert _declared(env) == before                 # no chain stored, no actor stamped
    assert env.c.post("/calculate/run", headers=env.hdr_a).status_code == 200
    # The read-only chain endpoint gives the same refusal, not a 500.
    r = env.c.post("/crosswalks/chain", headers=env.hdr_a, json=[GOOD, hop])
    assert r.status_code == 400, (case, r.status_code, r.text[:300])
    assert [(b.get("index"), b.get("key")) for b in _ctx(r).get("bad_hops", [])] == \
        [(1, key)]


def test_the_control_the_same_request_with_well_formed_hops_is_declared(env):
    """Only the malformed hop differs from the requests above."""
    xw = _table(env)
    aid = _new_activity(env)
    r = env.c.post("/activities/crosswalk_chain", headers=env.preparer,
                   params={"activity_ids": str(aid)}, json=[GOOD, GOOD])
    assert r.status_code == 200, r.text[:300]
    assert dict((i, c) for i, c, _ in _declared(env))[aid] is not None
    run = env.c.post("/calculate/run", headers=env.hdr_a)
    assert run.status_code == 200
    hops = _frozen(env, run.json()["run"]["id"], aid)["hops"]
    assert [h.get("table_id") for h in hops] == [xw, xw]


@pytest.mark.parametrize("hop,key", [
    ({**GOOD, "from_code": 6100}, "from_code"),              # was AttributeError: a 500
    ({**GOOD, "table_version": ["fy27"]}, "table_version"),  # was ProgrammingError: a 500
    ({k: v for k, v in GOOD.items() if k != "to_scheme"}, "to_scheme"),
    ("6100", None),
])
def test_a_malformed_chain_stored_before_the_fix_is_reported_and_the_run_completes(
        env, hop, key):
    """Declaration refuses these now, but chains stored before it did still exist. The
    run completes, the line says which hop and key, and the other lines are untouched."""
    _table(env)
    good = _new_activity(env, chain=[GOOD])
    bad = _new_activity(env, chain=[hop])
    run = env.c.post("/calculate/run", headers=env.hdr_a)
    assert run.status_code == 200, run.text[:300]
    run_id = run.json()["run"]["id"]
    frozen = _frozen(env, run_id, bad)
    assert (frozen.get("declared"), frozen.get("quantifiable")) == (True, False)
    reason = frozen.get("reason") or ""
    assert "index 0" in reason and (key is None or key in reason), reason
    assert _frozen(env, run_id, good).get("quantifiable") is True


def test_a_preview_that_cannot_be_built_leaves_nothing_declared(env, monkeypatch):
    """The preview is resolved before the commit, so a failure there (on PostgreSQL, a
    statement timeout, say) cannot leave a chain declared behind a 500."""
    from app.services import crosswalk

    def broken(*args, **kwargs):
        raise RuntimeError("the preview could not be built")

    _table(env)
    aid = _new_activity(env)
    before = _declared(env)
    monkeypatch.setattr(crosswalk, "chain_uncertainty", broken)
    r = env.c.post("/activities/crosswalk_chain", headers=env.preparer,
                   params={"activity_ids": str(aid)}, json=[GOOD])
    assert r.status_code == 500
    assert _declared(env) == before

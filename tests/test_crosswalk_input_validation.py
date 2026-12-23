"""An organisation's own crosswalk tables: every input checked at the boundary.

A review found, and a second reviewer reproduced by execution:
  * A declared chain with a hop the resolver could not read (a GL code sent as the JSON
    number 6100, a table_version sent as an array) was STORED behind a 500, and then
    failed every calculation run of the organisation with a 500.
  * Rows were added, with a 200, to a table retired while they were being added.
  * POST /crosswalks/own read `source` (who prepared the mapping), `licence` and `url`
    from the URL, which the access log keeps verbatim.
  * A batch giving one pair two different qualifiers kept whichever came first, and the
    response called the repeat "already present".
  * NUL, zero-width and right-to-left characters were stored in versions, sources,
    licences, urls and reasons, and a pinned version was compared without the strip
    registration applies.
  * A whitespace-only note counted as a text qualifier.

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
from tests.postgres_util import BACKENDS
from tests.test_crosswalk_propagation import _activity
from tests.test_tenant_crosswalks import (  # noqa: F401  (env is a fixture)
    COA, UNSPSC, _add, _platform, _register, _resolve, env)

GOOD = {"from_scheme": COA, "from_code": "6100", "to_scheme": UNSPSC}
WHO = "Jane Doe (Finance), FY27 ledger extract she reconciled by hand"
CODES = {"from_scheme": COA, "to_scheme": UNSPSC, "table_version": "fy27"}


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


def test_a_pinned_version_is_read_as_registration_stores_it(env):
    xw = _table(env, version=" fy27 ")             # registration strips: stored 'fy27'
    r = _resolve(env, env.hdr_a, version=" fy27 ")
    assert r["resolved"] is True and r.get("table_id") == xw, r
    assert r.get("requested_table_version") == "fy27"
    pinned = {**GOOD, "table_version": " fy27 "}
    chain = env.c.post("/crosswalks/chain", headers=env.hdr_a, json=[pinned]).json()
    assert chain["hops"][0]["resolved"] is True
    aid = _new_activity(env)
    r = env.c.post("/activities/crosswalk_chain", headers=env.preparer,
                   params={"activity_ids": str(aid)}, json=[pinned])
    assert r.status_code == 200, r.text[:300]
    stored = json.loads(dict((i, c) for i, c, _ in _declared(env))[aid])
    assert stored[0].get("table_version") == "fy27"
    run_id = env.c.post("/calculate/run", headers=env.hdr_a).json()["run"]["id"]
    hop = _frozen(env, run_id, aid)["hops"][0]
    assert (hop.get("table_id"), hop.get("unresolved_reason")) == (xw, None)


def test_a_platform_version_is_stored_as_a_pin_reads_it(env):
    """Pins are stripped, so the platform endpoint strips the version it stores too:
    a platform table stored as ' p9 ' could otherwise be pinned by no hop. A blank
    version is refused, as the tenant endpoint refuses it."""
    pid = _platform(env, version=" p9 ")       # organisation A has no table of its own
    for pin in ("p9", " p9 "):
        r = _resolve(env, env.hdr_a, version=pin)
        assert r["resolved"] is True and r.get("table_id") == pid, (pin, r)
    r = env.c.post("/crosswalks", headers=env.admin, params={
        "from_scheme": COA, "to_scheme": UNSPSC, "source": "operator",
        "table_version": "   "})
    assert r.status_code == 400 and "table_version" in r.json()["detail"], r.text[:300]


# --- rows never land in a table retired while they were being added -----------------------

@pytest.fixture(params=BACKENDS)
def race(request, tmp_path):
    """Real connections, one per session, through the product's engine factory: to one
    SQLite FILE, with the sqlite3 module's legacy transaction control as production SQLite
    runs, and to a PostgreSQL database migrated by alembic (tests/postgres_util.py). The
    two tables are setup, so they are inserted directly."""
    if request.param == "postgresql":
        engine = request.getfixturevalue("postgres_engine")
    else:
        engine = _make_engine(f"sqlite:///{tmp_path / 'race.db'}",
                              connect_args={"check_same_thread": False, "timeout": 60})
        Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    s = Session()
    org = Organisation(name="A", api_key_hash=main_mod._hash_key("key-a"))
    s.add(org)
    s.commit()
    tables = {v: Crosswalk(organisation_id=org.id, from_scheme=COA, to_scheme=UNSPSC,
                           source="our ledger", table_version=v, uncitable=False)
              for v in ("fy26", "fy27")}
    s.add_all(tables.values())
    s.commit()
    ids = {v: t.id for v, t in tables.items()}
    s.close()
    yield Session, ids
    main_mod.app.dependency_overrides.clear()
    engine.dispose()


def _rows(Session, xw):
    s = Session()
    try:
        return [(m.from_code, m.to_code) for m in s.query(CrosswalkMapping).filter(
            CrosswalkMapping.crosswalk_id == xw)]
    finally:
        s.close()


def _add_while(monkeypatch, xw, meanwhile):
    """POST a row to `xw` on another thread, paused after the request's retired check
    (inside validate_rows) until `meanwhile`, sent over HTTP from here, has answered."""
    hdr = {"X-API-Key": "key-a"}
    adder = TestClient(main_mod.app, raise_server_exceptions=False)
    other = TestClient(main_mod.app, raise_server_exceptions=False)
    in_window, go, result = threading.Event(), threading.Event(), {}
    real = crosswalk_tenant.validate_rows

    def paused(rows):
        out = real(rows)
        in_window.set()
        assert go.wait(20)
        return out

    monkeypatch.setattr(crosswalk_tenant, "validate_rows", paused)

    def add():
        result["r"] = adder.post(f"/crosswalks/own/{xw}/mappings", headers=hdr,
                                 json=[{"from_code": "6100", "to_code": "U1"}])

    t = threading.Thread(target=add)
    t.start()
    try:
        assert in_window.wait(20)
        side = meanwhile(other, hdr)
    finally:
        go.set()
        t.join(30)
    assert not t.is_alive()
    return result["r"], side


def _retire(xw):
    return lambda c, hdr: c.post(f"/crosswalks/own/{xw}/retire", headers=hdr,
                                 json={"reason": "loaded from the wrong ledger extract"})


def test_rows_never_land_in_a_table_retired_while_they_were_being_added(race, monkeypatch):
    Session, ids = race
    r, retired = _add_while(monkeypatch, ids["fy27"], _retire(ids["fy27"]))
    assert retired.status_code == 200 and retired.json().get("retired") is True
    assert r.status_code == 409, r.text[:300]
    assert "nothing was added" in r.json()["detail"]
    assert _rows(Session, ids["fy27"]) == []


def test_the_control_retiring_another_version_meanwhile_lets_the_rows_in(race, monkeypatch):
    """The same two requests, interleaved the same way; only the retired table differs."""
    Session, ids = race
    r, retired = _add_while(monkeypatch, ids["fy27"], _retire(ids["fy26"]))
    assert retired.status_code == 200 and retired.json().get("retired") is True
    assert r.status_code == 200 and r.json().get("added") == 1, r.text[:300]
    assert _rows(Session, ids["fy27"]) == [("6100", "U1")]


# --- who prepared a mapping never travels in the URL --------------------------------------

@pytest.mark.parametrize("in_url", [("source",), ("licence",), ("url",),
                                    ("licence", "source", "url")])
def test_source_licence_and_url_are_refused_in_the_url(env, in_url):
    """The access log keeps URLs verbatim. A narrative field in the query string is
    refused, naming it, even when the body carries it too; nothing is registered."""
    values = {"source": WHO, "licence": "internal", "url": "https://share.test/jane/gl"}
    r = env.c.post("/crosswalks/own", headers=env.preparer,
                   params={**CODES, **{k: values[k] for k in in_url}}, json={"source": WHO})
    assert r.status_code == 400, r.text[:300]
    assert _ctx(r).get("moved_parameters") == sorted(in_url)
    assert env.c.get("/crosswalks/own", headers=env.hdr_a).json().get("items") == []


def test_source_licence_and_url_are_read_from_the_json_body(env):
    r = env.c.post("/crosswalks/own", headers=env.preparer, params=CODES,
                   json={"source": WHO, "licence": "internal", "url": "https://x.test/gl"})
    assert r.status_code == 200, r.text[:300]
    b = r.json()
    assert (b.get("source"), b.get("licence"), b.get("url"), b.get("table_version")) == \
        (WHO, "internal", "https://x.test/gl", "fy27")
    assert "Jane" not in str(r.request.url)
    # A misspelt key is refused, not ignored; no body at all is told what to send; a
    # body without a source is refused as a blank one is. Nothing more is registered.
    fy28 = {**CODES, "table_version": "fy28"}
    for kwargs, status, named in (({"json": {"sauce": WHO}}, 422, "sauce"),
                                  ({}, 422, "source"), ({"json": {}}, 400, "source"),
                                  ({"json": {"source": "  "}}, 400, "source")):
        r = env.c.post("/crosswalks/own", headers=env.preparer, params=fy28, **kwargs)
        assert r.status_code == status, (kwargs, r.text[:300])
        assert named in r.json()["detail"], (kwargs, r.text[:300])
    listed = env.c.get("/crosswalks/own", headers=env.hdr_a).json()["items"]
    assert [t["table_version"] for t in listed] == ["fy27"]


# --- rows: one pair is one row, and a blank note is no qualifier --------------------------

@pytest.mark.parametrize("first,second", [
    ({}, {"partial": True, "note": "except kale, mangold wurzel and pepper farming"}),
    ({"partial": True, "note": "except kale"}, {}),
    ({"note": "except kale"}, {"note": "except pepper"}),
    ({"partial": True}, {"partial": False}),
])
def test_a_pair_given_twice_with_different_qualifiers_is_refused_whole(env, first, second):
    """Only one row per pair is kept, so row order decided which qualifier survived."""
    xw = _register(env, env.preparer)["id"]
    pair = {"from_code": "6100", "to_code": "U1"}
    r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.preparer, json=[
        {**pair, **first}, {"from_code": "6200", "to_code": "U2"}, {**pair, **second}])
    assert r.status_code == 400, r.text[:300]
    assert [b["index"] for b in _ctx(r).get("bad_rows", [])] == [0, 2]
    assert env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["total_matched"] == 0
    # The platform's row endpoint shares the rule.
    pid = _platform(env)
    r = env.c.post(f"/crosswalks/{pid}/mappings", headers=env.admin,
                   json=[{**pair, **first}, {**pair, **second}])
    assert r.status_code == 400 and [b["index"] for b in _ctx(r).get("bad_rows", [])] == \
        [0, 1], r.text[:300]


def test_identical_repeats_are_added_once_and_never_called_already_present(env):
    xw = _register(env, env.preparer)["id"]
    out = _add(env, env.preparer, xw, [
        {"from_code": "6100", "to_code": "U1", "note": "except kale"},
        {"from_code": " 6100 ", "to_code": "u1", "note": " except kale "}])  # the same
    assert (out.get("added"), out.get("repeated_in_batch")) == \
        (1, [{"from_code": "6100", "to_code": "U1"}])
    assert out.get("already_present") == [] and out.get("note") is None, out
    # The control: a row that IS already present still gets the note.
    again = _add(env, env.preparer, xw, [{"from_code": "6100", "to_code": "U1"}])
    assert again.get("already_present") == [{"from_code": "6100", "to_code": "U1"}]
    assert "already present" in (again.get("note") or "")


def test_a_blank_note_is_no_qualifier(env):
    xw = _register(env, env.preparer)["id"]
    _add(env, env.preparer, xw, [{"from_code": "6100", "to_code": "U1", "note": "   "},
                                 {"from_code": "6300", "to_code": "U1", "note": "except kale"}])
    rows = env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["mappings"]
    assert [m["note"] for m in rows if m["from_code"] == "6100"] == [None]
    r = _resolve(env, env.hdr_a, code="6100")
    assert (r.get("partial_rows"), r.get("partial_note")) == (0, None)
    # A row stored with a blank note before this (rows are never edited) is no qualifier.
    s = env.Session()
    s.add(CrosswalkMapping(crosswalk_id=xw, from_code="6200", to_code="U1", partial=False,
                           note="  "))
    s.commit()
    s.close()
    assert _resolve(env, env.hdr_a, code="6200").get("partial_rows") == 0
    # The control: a written note is a qualifier.
    assert _resolve(env, env.hdr_a, code="6300").get("partial_rows") == 1


# --- control and format characters --------------------------------------------------------

REFUSED_TEXT = {
    "a version with a zero-width space": {"version": "fy27\u200b"},
    "a version with a right-to-left override": {"version": "fy\u202e72"},
    "a version with a tab": {"version": "fy\t27"},
    "a version with a no-break space": {"version": "fy\u00a027"},
    "a source with a NUL": {"source": "our\x00ledger"},
    "a source over two lines": {"source": "line1\nline2"},
    "a licence with a bell": {"licence": "int\x07ernal"},
    "a url with a zero-width space": {"url": "https://x.test/\u200bgl"},
}


@pytest.mark.parametrize("case", list(REFUSED_TEXT))
def test_a_label_that_does_not_print_as_itself_is_refused(env, case):
    """'fy27' and 'fy27' + U+200B were listed as one version while hops resolved against
    both. The control registers the same value with that character removed."""
    _register(env, env.preparer, expect=400, **REFUSED_TEXT[case])
    assert env.c.get("/crosswalks/own", headers=env.hdr_a).json().get("items") == []
    field, value = next(iter(REFUSED_TEXT[case].items()))
    clean = "".join(ch for ch in value if ch.isprintable())
    assert _register(env, env.preparer, **{field: clean}).get("registered") is True


@pytest.mark.parametrize("reason,status", [
    ("wrong extract\x00", 400),
    ("wrong \u202eextract", 400),
    # Prose is read, never matched: a zero-width space is how Khmer and Thai separate
    # words (tests/test_crosswalk_input_boundaries.py has the other scripts).
    ("wrong \u200bextract", 200),
    ("loaded from the wrong extract.\nSee the FY27 close notes.", 200),   # prose: lines
])
def test_a_retirement_reason_is_prose_without_control_characters(env, reason, status):
    xw = _table(env)
    r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.preparer,
                   json={"reason": reason})
    assert r.status_code == status, r.text[:300]
    table = env.c.get(f"/crosswalks/own/{xw}", headers=env.hdr_a).json()["crosswalk"]
    assert (table.get("retired_at") is not None) is (status == 200)


def test_a_note_may_span_lines_but_takes_no_control_character(env):
    xw = _register(env, env.preparer)["id"]
    r = env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.preparer,
                   json=[{"from_code": "6100", "to_code": "U1", "note": "except\x00kale"}])
    assert r.status_code == 400, r.text[:300]
    assert [b["index"] for b in _ctx(r).get("bad_rows", [])] == [0]
    _add(env, env.preparer, xw,
         [{"from_code": "6100", "to_code": "U1", "note": "except kale,\nmangold wurzel"}])

"""One PACT footprint id is one footprint, whatever its letter case.

A pf_id is a UUID, and RFC 4122 makes a UUID case-insensitive on input. The import looked
for a held footprint so, `lower(pf_id)`, as does every rule tying a factor to its
footprint, but the two unique keys compared bytes:

  * product_footprints. Two imports of one id in two letter cases, in flight at once, each
    looking before the other had stored, were both answered 200 and stored two footprints
    for one, where the same import arriving one request later is refused 409: same id,
    different content. UNIQUE (organisation_id, lower(pf_id)) now refuses the second
    insert, and the import answers it as it answers any footprint already held.
  * emission_factors. One factor per footprint was keyed on `version` byte-wise, so a
    footprint whose factor was held under another spelling was materialised again. The
    look and the key now both compare lower(version).
  * The validator matched an id with `$`, which also matches before a trailing newline.
    Such an id was stored, its identical re-import was a 500 (an IntegrityError nothing
    caught), and the id without the newline was stored beside it. An id is now the whole
    string, or it is refused.

The races run the real app under uvicorn on SQLite files built from the models AND by the
migrations. The migration itself is pinned on databases it upgrades: `alembic check`
cannot reflect an expression index on SQLite, and compares no partial index's WHERE.
"""
import json
import re
import shutil
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateIndex

from app import main as main_mod
from app.database import Base, SessionLocal, _make_engine
from app.models import EmissionFactor, Organisation, ProductFootprint
from app.services import pact as pact_mod
from app.services.pact_host import EVENT_TYPES
from tests.pact_outbound_util import env, _send  # noqa: F401  (env is a fixture)
from tests.test_duplicate_writes_in_flight import (
    _count, _import, _import_while_another_stores,
)
from tests.test_pact_host import _doc
from tests.test_pact_materialise_race import _alembic, _alembic_run, _current, _ddl
from tests.test_pact_published_event import _get, _held, _list, _published, _supersede

MIGRATION, PREVIOUS = "475c1d8c7c00", "c96455801a7e"
PF_INDEX, FACTOR_INDEX = "uq_pf_org_lower_pfid", "uq_factor_pact_footprint"
PF_DDL = (f"CREATE UNIQUE INDEX {PF_INDEX} ON product_footprints "
          f"(organisation_id, lower(pf_id))")
FACTOR_DDL = (f"CREATE UNIQUE INDEX {FACTOR_INDEX} ON emission_factors "
              f"(organisation_id, source, lower(version)) WHERE source = 'PACT'")
BYTEWISE_FACTOR_DDL = (f"CREATE UNIQUE INDEX {FACTOR_INDEX} ON emission_factors "
                       f"(organisation_id, source, version) WHERE source = 'PACT'")


def _two_cases(doc=None):
    lower = doc or _doc()
    return lower, dict(lower, id=lower["id"].upper())


# --- two letter cases in flight, on the real server ------------------------------------------

@pytest.fixture(scope="module")
def migrated(tmp_path_factory):
    """A database the migrations built, copied for each test that serves it."""
    path = tmp_path_factory.mktemp("pfid_case") / "head.db"
    _alembic(path, "upgrade", "head")
    return path


@pytest.fixture(params=["models", "migrations"])
def server(request, tmp_path, migrated):
    """The real app on a real uvicorn, over a SQLite FILE behind the app's own engine
    factory, so each request has its own connection and transaction
    (tests/test_duplicate_writes_in_flight.py says why that matters)."""
    path = tmp_path / "app.db"
    if request.param == "migrations":
        shutil.copy(migrated, path)
    engine = _make_engine(f"sqlite:///{path}",
                          connect_args={"check_same_thread": False, "timeout": 60})
    if request.param == "models":
        Base.metadata.create_all(engine)
    main_mod.app.dependency_overrides[main_mod.get_db] = _sessions(engine)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    srv = uvicorn.Server(uvicorn.Config(main_mod.app, lifespan="off",
                                        log_config=None, log_level="warning"))
    thread = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not srv.started:
            assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        key = httpx.post(base + "/organisations", params={"name": "In flight"},
                         timeout=60).json()["api_key"]
        yield SimpleNamespace(base=base, headers={"X-API-Key": key}, engine=engine)
    finally:
        srv.should_exit = True
        thread.join(30)
        sock.close()
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


def _sessions(engine):
    """get_db over `engine`, its sessions configured as the application's own."""
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    return override


@pytest.mark.parametrize("parked", ["upper", "lower"])
def test_one_id_imported_in_two_letter_cases_at_once_is_one_footprint(server, monkeypatch,
                                                                      parked):
    """One import is parked after its look found nothing held; the same id in the other
    letter case is imported and stored meanwhile. Released, the parked one was stored too:
    200 and 200, two footprints for one id."""
    lower, upper = _two_cases()
    held_doc, late_doc = (lower, upper) if parked == "upper" else (upper, lower)
    late, stored = _import_while_another_stores(server, monkeypatch, late_doc, held_doc)
    assert late.response is not None and late.response.status_code == 409, late
    body, held = late.response.json(), stored.response.json()
    assert (body["stored"], body["id"], body["pf_id"]) == (False, held["id"], held_doc["id"])
    assert body["reason"] == "same id, different content — a protocol violation under v3"
    assert body["held_content_hash"] != body["incoming_content_hash"]
    assert _count(server, "product_footprints") == 1
    # Answered as the same import is answered arriving one request after the other.
    again = _import(server, late_doc)
    assert again.status_code == 409 and again.json() == body


# --- the keys, on the schema the models declare ---------------------------------------------

def _refused(db, row) -> bool:
    db.add(row)
    try:
        db.commit()
        return False
    except IntegrityError:
        db.rollback()
        return True


def test_the_database_keys_a_footprint_and_its_factor_on_the_id_in_any_case(db):
    a, b = Organisation(name="A"), Organisation(name="B")
    db.add_all([a, b])
    db.commit()
    lower, upper = _two_cases()

    def footprint(org, pf_id):
        return ProductFootprint(organisation_id=org, direction="received", pf_id=pf_id,
                                spec_version="3.0.3", status="Active", document="{}")

    def factor(org, version, source="PACT"):
        return EmissionFactor(organisation_id=org, source=source, version=version,
                              category="x", unit="kg", value=1.0)
    assert not _refused(db, footprint(a.id, lower["id"]))
    assert _refused(db, footprint(a.id, upper["id"])), "a second footprint for one id"
    assert not _refused(db, footprint(b.id, upper["id"]))     # another tenant's: fine
    assert not _refused(db, factor(a.id, lower["id"]))
    assert _refused(db, factor(a.id, upper["id"])), "a second factor for one footprint"
    # Another tenant's factor, another source's versions and rows with no organisation.
    for row in (factor(b.id, upper["id"]), factor(a.id, "2024.1", "DEFRA_DEMO"),
                factor(a.id, "2024.1", "DEFRA_DEMO"), factor(None, upper["id"]),
                factor(None, upper["id"])):
        assert not _refused(db, row)


# --- materialise -------------------------------------------------------------------------------

def test_a_footprint_whose_factor_is_held_under_another_case_is_not_materialised_again(env):
    """The state a database is left in when it held one footprint twice, in two cases,
    each materialised, and the twin was removed by hand (the migration names both): the
    kept footprint's factor is the twin's. Looked up byte-wise, it was minted again — two
    factors for one footprint, each of which may be bound."""
    lower, upper = _two_cases()
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "received"}, json=upper)
    assert r.status_code == 200 and r.json()["stored"], r.text
    db = env["db"]
    owner = db.query(Organisation).filter_by(name="Owner").one().id
    twin = EmissionFactor(organisation_id=owner, source="PACT", version=lower["id"],
                          category="acmepp", unit="kg", value=4.2, gwp_set="AR6",
                          method_type="supplier_specific")
    db.add(twin)
    db.commit()
    # As a client sees it: a 500 is an answer here, not an exception raised into the test.
    m = TestClient(main_mod.app, raise_server_exceptions=False).post(
        f"/pact/footprints/{r.json()['id']}/materialise", headers=env["hdr"])
    assert m.status_code == 200, m.text
    assert (m.json()["materialised"], m.json().get("idempotent")) == (False, True), m.json()
    assert m.json()["factor_id"] == twin.id
    db.expire_all()
    assert [f.id for f in db.query(EmissionFactor).filter_by(source="PACT")] == [twin.id]


# --- an id is the whole string -----------------------------------------------------------------

@pytest.mark.parametrize("field", ["id", "precedingPfIds"])
def test_an_id_with_a_newline_after_it_is_refused_and_nothing_is_stored(env, field):
    d, named = _doc(), _doc()["id"]

    def with_ids(own, preceding):
        return dict(d, id=own, **({"precedingPfIds": [preceding]} if preceding else {}))
    bad = (with_ids(d["id"] + "\n", None) if field == "id"
           else with_ids(d["id"], named + "\n"))
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "received"}, json=bad)
    assert r.status_code == 422, r.text
    assert [e["field"] for e in r.json()["errors"]] == [field]
    assert env["client"].get("/pact/footprints", headers=env["hdr"],
                             params={"direction": "received"}).json()["data"] == []
    # Control: the same document, each id the whole string, in any letter case, is stored.
    ok = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                            params={"direction": "received"},
                            json=with_ids(d["id"].upper(),
                                          None if field == "id" else named.upper()))
    assert ok.status_code == 200 and ok.json()["stored"], ok.text


def test_a_published_event_naming_an_id_with_a_newline_after_it_is_refused(env):
    pf_id = env["docs"][0]["id"]
    bad = _send(env, EVENT_TYPES["published"], {"pfIds": [pf_id + "\n"]})
    assert bad.status_code == 400 and "UUID" in bad.json()["message"], bad.text
    assert _send(env, EVENT_TYPES["published"], {"pfIds": [pf_id.upper()]}).status_code == 200


# --- a published id held in upper case, on every path ------------------------------------------

def test_a_published_id_held_in_upper_case_is_one_footprint_on_every_path(env):
    """Served as stored, by every read and in every notice; looked up, held and superseded
    in any case. Holdings and notices key on the stored spelling, the only one there is."""
    _, upper = _two_cases()
    r = env["client"].post("/pact/footprints/import", headers=env["hdr"],
                           params={"direction": "published"}, json=upper)
    assert r.status_code == 200, r.text
    p, stored = env["creds"], upper["id"]
    for asked in (stored.lower(), stored):
        got = _get(env, p, asked)
        assert got.status_code == 200 and got.json()["data"]["id"] == stored, got.text
    assert [d["id"] for d in _list(env, p).json()["data"]].count(stored) == 1
    assert {k: v for k, v in _held(env)[p["client_id"]].items()
            if k.lower() == stored.lower()} == {stored: "get"}
    fix = _supersede(env, stored.lower())                 # named in the other case
    assert _get(env, p, stored.lower()).json()["data"]["status"] == "Deprecated"
    assert [r.published_pf_id for r in _published(env)] == [fix["id"]]
    _get(env, p, stored)
    _get(env, p, stored.lower())
    assert [r.published_pf_id for r in _published(env)] == [fix["id"]]   # told once


# --- the migration -----------------------------------------------------------------------------

def _model_ddl(model, name):
    index = next((i for i in model.__table__.indexes if i.name == name), None)
    return index is not None and " ".join(
        str(CreateIndex(index).compile(create_engine("sqlite://"))).split())


def test_the_upgrade_builds_both_keys_on_the_lower_case_id_as_the_models_declare(tmp_path):
    db = tmp_path / "up.db"
    _alembic(db, "upgrade", MIGRATION)
    assert _current(db) == [MIGRATION]
    assert _ddl(db, PF_INDEX) == PF_DDL == _model_ddl(ProductFootprint, PF_INDEX)
    assert _ddl(db, FACTOR_INDEX) == FACTOR_DDL == _model_ddl(EmissionFactor, FACTOR_INDEX)


def _seed_twins(db, a, b):
    """Organisation 1 holds `a` twice, in two cases, and `b` twice, once with a newline
    after it, and two PACT factors for `a` in two cases, and one for `b` with a newline
    after it: named on its own, not as the twin of the one without, since the index and
    pact_factor compare versions in lower case only. Every other row is one the upgrade
    lets through."""
    doc = "{}"
    with sqlite3.connect(db) as c:
        c.executemany("INSERT INTO organisations (id, name) VALUES (?, ?)",
                      [(1, "A"), (2, "B")])
        c.executemany(
            "INSERT INTO product_footprints (id, organisation_id, direction, pf_id, "
            "spec_version, status, document) VALUES (?, ?, 'received', ?, '3.0.3', "
            "'Active', ?)", [(1, 1, a.upper(), doc), (2, 1, a, doc), (3, 1, b + "\n", doc),
                             (4, 1, b, doc), (5, 2, a, doc), (6, 1, "other", doc)])
        c.executemany("INSERT INTO emission_factors (id, organisation_id, source, version, "
                      "value) VALUES (?, ?, ?, ?, 4.2)", [
                          (1, 1, "PACT", a.upper()), (2, 1, "PACT", a),
                          (3, 2, "PACT", a),                       # another tenant's: fine
                          (4, 1, "DEFRA_DEMO", "2024.1"), (5, 1, "DEFRA_DEMO", "2024.1"),
                          (6, None, "PACT", a), (7, None, "PACT", a.upper()),
                          (8, 1, "PACT", b + "\n"), (9, 1, "PACT", b)])


def test_the_upgrade_stops_over_an_id_held_twice_names_each_and_changes_nothing(tmp_path):
    db = tmp_path / "twins.db"
    _alembic(db, "upgrade", PREVIOUS)
    a, b = _doc()["id"], _doc()["id"]
    _seed_twins(db, a, b)
    run = _alembic_run(db, "upgrade", MIGRATION)
    assert run.returncode != 0, "the upgrade built over two footprints for one id"
    err = run.stderr
    assert (f"organisation 1, pf_id {a!r}: footprint ids 1 ({a.upper()!r}), 2 ({a!r})"
            in err), err[-2000:]
    assert f"organisation 1, pf_id {b!r}: footprint ids 3 ({b + chr(10)!r}), 4 ({b!r})" in err
    assert "2 (organisation, pf_id) id(s)" in err
    assert f"organisation 1, pf_id {a!r}: factor ids 1 ({a.upper()!r}), 2 ({a!r})" in err
    assert "1 (organisation, pf_id) pair(s)" in err
    assert "Nothing was changed" in err
    # Each id with whitespace around it, on its own too (the next test says why).
    assert f"organisation 1, footprint id 3 ({b + chr(10)!r})" in err
    assert f"organisation 1, factor id 8 ({b + chr(10)!r})" in err
    for absent in ("organisation 2", "'other'", "2024.1", "factor ids 6", "factor ids 8"):
        assert absent not in err
    assert _current(db) == [PREVIOUS]
    assert _ddl(db, PF_INDEX) is None and _ddl(db, FACTOR_INDEX) == BYTEWISE_FACTOR_DDL
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM product_footprints").fetchone()[0] == 6
        assert c.execute("SELECT COUNT(*) FROM emission_factors").fetchone()[0] == 9
    with sqlite3.connect(db) as c:                     # resolved by hand, it goes through
        c.execute("DELETE FROM product_footprints WHERE id IN (2, 3)")
        c.execute("DELETE FROM emission_factors WHERE id IN (2, 8)")
    _alembic(db, "upgrade", MIGRATION)
    assert _current(db) == [MIGRATION]
    assert (_ddl(db, PF_INDEX), _ddl(db, FACTOR_INDEX)) == (PF_DDL, FACTOR_DDL)


@contextmanager
def _client_over(db):
    """The real app over the SQLite file `db`, a 500 an answer rather than an exception."""
    engine = _make_engine(f"sqlite:///{db}", connect_args={"check_same_thread": False})
    main_mod.app.dependency_overrides[main_mod.get_db] = _sessions(engine)
    try:
        yield TestClient(main_mod.app, raise_server_exceptions=False)
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


def test_an_id_stored_with_a_newline_after_it_stops_the_upgrade_twin_or_not(tmp_path,
                                                                           monkeypatch):
    """What the validator stored while `$` ended its pattern: a received footprint whose id
    has a newline after it, materialised. No twin of it is held, so both keys would be
    built over it, and then nothing finds it as stored, since the import and a correction's
    precedingPfIds compare an id trimmed: a correction naming the id left it Active, its
    factor still pricing lines, and the id imported again was stored beside it.

    The app's models are head's, so it writes and reads at head: a later revision's column
    (activities.voided_at) made a database left at this revision a 503 for the import."""
    db = tmp_path / "legacy.db"
    _alembic(db, "upgrade", "head")
    doc = _doc()
    pf, legacy = doc["id"], doc["id"] + "\n"
    with _client_over(db) as c, monkeypatch.context() as m:
        m.setattr(pact_mod, "_UUID_RE", re.compile(                 # the validator as it was
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I))
        hdr = {"X-API-Key": c.post("/organisations", params={"name": "A"}).json()["api_key"]}
        r = c.post("/pact/footprints/import", headers=hdr, params={"direction": "received"},
                   json=dict(doc, id=legacy))
        assert r.status_code == 200 and r.json()["pf_id"] == legacy, r.text
        f = c.post(f"/pact/footprints/{r.json()['id']}/materialise", headers=hdr)
        assert f.status_code == 200 and f.json()["materialised"], f.text
    fp, factor = r.json()["id"], f.json()["factor_id"]
    _alembic(db, "downgrade", PREVIOUS)
    run = _alembic_run(db, "upgrade", MIGRATION)
    assert run.returncode != 0, "the upgrade built both keys over an id nothing finds"
    assert f"organisation 1, footprint id {fp} ({legacy!r})" in run.stderr, run.stderr[-2000:]
    assert f"organisation 1, factor id {factor} ({legacy!r})" in run.stderr
    assert "Nothing was changed" in run.stderr
    assert _current(db) == [PREVIOUS]
    assert _ddl(db, PF_INDEX) is None and _ddl(db, FACTOR_INDEX) == BYTEWISE_FACTOR_DDL
    with sqlite3.connect(db) as c:          # resolved by hand, as the refusal says
        stored = json.loads(c.execute("SELECT document FROM product_footprints WHERE id = ?",
                                      (fp,)).fetchone()[0])
        c.execute("UPDATE product_footprints SET pf_id = ?, document = ? WHERE id = ?",
                  (pf, json.dumps(dict(stored, id=pf), sort_keys=True,
                                  separators=(",", ":")), fp))
        c.execute("UPDATE emission_factors SET version = ? WHERE id = ?", (pf, factor))
    _alembic(db, "upgrade", MIGRATION)
    _alembic(db, "upgrade", "head")
    with _client_over(db) as c:             # one footprint, found as any other is
        again = c.post("/pact/footprints/import", headers=hdr,
                       params={"direction": "received"}, json=doc)
        assert (again.status_code, again.json().get("idempotent"), again.json()["id"]) == (
            200, True, fp), again.text
        fix = c.post("/pact/footprints/import", headers=hdr,
                     params={"direction": "received"}, json=_doc(precedingPfIds=[pf]))
        assert fix.status_code == 200 and fix.json()["deprecated_superseded"] == [pf], fix.text
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT id, status FROM product_footprints WHERE pf_id = ?",
                         (pf,)).fetchall() == [(fp, "Deprecated")]


def test_the_downgrade_restores_the_byte_wise_keys_and_upgrades_again(tmp_path):
    db = tmp_path / "round.db"
    _alembic(db, "upgrade", MIGRATION)
    a = _doc()["id"]
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO organisations (id, name) VALUES (1, 'A')")
        c.execute("INSERT INTO emission_factors (organisation_id, source, version, value) "
                  "VALUES (1, 'PACT', ?, 4.2)", (a,))
    _alembic(db, "downgrade", PREVIOUS)               # named, not -1: see the hourly test
    assert _current(db) == [PREVIOUS]
    assert _ddl(db, PF_INDEX) is None and _ddl(db, FACTOR_INDEX) == BYTEWISE_FACTOR_DDL
    _alembic(db, "upgrade", MIGRATION)
    assert _current(db) == [MIGRATION]
    assert (_ddl(db, PF_INDEX), _ddl(db, FACTOR_INDEX)) == (PF_DDL, FACTOR_DDL)
    with sqlite3.connect(db) as c:                     # and the key refuses a twin
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO emission_factors (organisation_id, source, version, "
                      "value) VALUES (1, 'PACT', ?, 4.2)", (a.upper(),))

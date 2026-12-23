"""One factor per received PACT footprint, however many callers materialise it at once.

`materialise` promises to be idempotent by (source, version), so that a portfolio is never
split across two identical factors. But it LOOKED for the footprint's factor and then
inserted one, and nothing in the database refused a second: two calls that both looked
before either inserted — a double-click, a client retrying after a timeout — minted two
factors for one footprint (pact-8).

Now a partial unique index, `uq_factor_pact_footprint`, refuses a second PACT factor for
one (organisation, pf_id), and `materialise` answers the call that loses the race the way
it answers any second call: `idempotent: true`, with the winner's factor_id. The race is
forced deterministically through the API, on the engine the app builds. The migration
that builds the index refuses to run over duplicates already stored rather than merge
them: either may be bound, audited and named by a run's frozen lines. Its tests run the
real chain with `alembic` in a subprocess, since `alembic check` does not compare a
partial index's WHERE clause.
"""
import os
import pathlib
import sqlite3
import subprocess
import sys

from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import Base, _make_engine
from app.models import EmissionFactor, Organisation
from tests.test_pact_factor import _doc

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = "uq_factor_pact_footprint"
# Upgraded TO, never to head: a later revision is head in its turn, and these tests read
# this one's.
MIGRATION, PREVIOUS = "c96455801a7e", "a3e1c07f5b92"
WANT_DDL = (f"CREATE UNIQUE INDEX {INDEX} ON emission_factors "
            f"(organisation_id, source, version) WHERE source = 'PACT'")


# --- the race, through the API ------------------------------------------------------------------

def _app_on_a_file(tmp_path):
    """The API on a SQLite FILE behind the engine the app builds (database._make_engine,
    the sqlite branch's arguments) and SessionLocal's settings, with one received
    footprint held. Returns (client, headers, engine, footprint id)."""
    engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    # A refused INSERT that escapes is the 500 a caller would see, asserted as such.
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    hdr = {"X-API-Key": client.post("/organisations",
                                    params={"name": "Buyer"}).json()["api_key"]}
    r = client.post("/pact/footprints/import", headers=hdr,
                    params={"direction": "received"}, json=_doc())
    assert r.status_code == 200 and r.json()["stored"], r.text
    return client, hdr, engine, r.json()["id"]


def _pact_factor_ids(engine):
    with engine.connect() as c:
        return [r[0] for r in c.execute(text(
            "SELECT id FROM emission_factors WHERE source = 'PACT' ORDER BY id"))]


def test_two_concurrent_materialise_calls_make_one_factor(tmp_path):
    """Call B runs whole between call A's look and its INSERT. A is then refused by the
    database and answers as any second call does."""
    try:
        client, hdr, engine, fp = _app_on_a_file(tmp_path)
        url = f"/pact/footprints/{fp}/materialise"
        fired, inner = [], []

        def b_runs_first(conn, cursor, statement, params, context, many):
            if statement.lstrip().upper().startswith("INSERT INTO EMISSION_FACTORS") \
                    and not fired:
                fired.append(1)                     # A has looked and is about to insert
                inner.append(client.post(url, headers=hdr))
        event.listen(engine, "before_cursor_execute", b_runs_first)
        try:
            outer = client.post(url, headers=hdr)
        finally:
            event.remove(engine, "before_cursor_execute", b_runs_first)
        (inner_resp,) = inner
        assert (outer.status_code, inner_resp.status_code) == (200, 200), (
            outer.text, inner_resp.text)
        a, b = outer.json(), inner_resp.json()
        assert (b["materialised"], b.get("idempotent")) == (True, None)    # B won
        assert (a["materialised"], a.get("idempotent")) == (False, True)   # A is told
        assert a["factor_id"] == b["factor_id"]
        assert a["reason"] == "a factor already exists for this footprint id"
        assert _pact_factor_ids(engine) == [b["factor_id"]]
        # And a third call, after both, is the ordinary second call.
        again = client.post(url, headers=hdr).json()
        assert (again["idempotent"], again["factor_id"]) == (True, b["factor_id"])
    finally:
        main_mod.app.dependency_overrides.clear()


def test_a_constraint_other_than_the_index_is_not_read_as_a_lost_race(tmp_path, monkeypatch):
    """Only a factor that now exists makes a refused INSERT `idempotent`. Any other
    refusal is raised (a 500), not dressed up as success with no factor_id."""
    from app.services import pact_factor
    try:
        client, hdr, engine, fp = _app_on_a_file(tmp_path)
        real = pact_factor.materialisation_verdict

        def negative(db, row):
            v = real(db, row)
            v["factor_preview"]["value"] = -1.0     # past the verdict: the CHECK refuses it
            return v
        monkeypatch.setattr(pact_factor, "materialisation_verdict", negative)
        r = client.post(f"/pact/footprints/{fp}/materialise", headers=hdr)
        assert r.status_code == 500, r.text
        assert _pact_factor_ids(engine) == []
    finally:
        main_mod.app.dependency_overrides.clear()


def test_the_database_refuses_a_second_pact_factor_for_one_footprint_and_nothing_else(db):
    a, b = Organisation(name="A"), Organisation(name="B")
    db.add_all([a, b])
    db.commit()

    def factor(org, source="PACT", version="pf-1"):
        return EmissionFactor(organisation_id=org, source=source, version=version,
                              category="x", unit="kg", value=1.0)
    db.add(factor(a.id))
    db.commit()
    db.add(factor(a.id))
    try:
        db.commit()
        refused = None
    except IntegrityError as exc:
        refused = str(exc.orig)
        db.rollback()
    assert refused and "unique" in refused.lower(), "a second factor for one footprint"
    # Another tenant's factor for the same footprint, another footprint, any other
    # source's versions, and rows with no organisation all stand beside it.
    db.add_all([factor(b.id), factor(a.id, version="pf-2"),
                factor(a.id, source="DEFRA_DEMO"), factor(a.id, source="DEFRA_DEMO"),
                factor(None), factor(None)])
    db.commit()
    assert db.query(EmissionFactor).count() == 7


# --- the migration -----------------------------------------------------------------------------

def _alembic_run(db, *args):
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                          env={**os.environ, "DATABASE_URL": f"sqlite:///{db}"},
                          capture_output=True, text=True, timeout=300)


def _alembic(db, *args):
    run = _alembic_run(db, *args)
    assert run.returncode == 0, run.stderr[-3000:]
    return run.stderr


def _ddl(db, name):
    with sqlite3.connect(db) as c:
        row = c.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    return " ".join(row[0].split()) if row else None


def _columns(db, table):
    with sqlite3.connect(db) as c:
        return {r[1]: (r[2], r[3], r[4]) for r in c.execute(f"PRAGMA table_info({table})")}


def _current(db):
    with sqlite3.connect(db) as c:
        return [r[0] for r in c.execute("SELECT version_num FROM alembic_version")]


def test_the_upgrade_builds_the_index_with_its_where_clause_and_both_columns(tmp_path):
    """`alembic check` does not compare a partial index's WHERE clause, so read it. This
    revision's index, byte-wise on version; 475c1d8c7c00 rebuilds it on lower(version), as
    the model now declares it (tests/test_pact_pfid_case.py)."""
    db = tmp_path / "head.db"
    _alembic(db, "upgrade", MIGRATION)
    assert _ddl(db, INDEX) == WANT_DDL
    # (type, notnull, default)
    assert _columns(db, "pact_recipient_endpoints")["config_version"] == ("INTEGER", 1, "1")
    assert _columns(db, "pact_outbound_events")["endpoint_version"] == ("INTEGER", 0, None)


def test_the_upgrade_stops_over_stored_duplicates_names_them_and_changes_nothing(tmp_path):
    db = tmp_path / "dups.db"
    _alembic(db, "upgrade", PREVIOUS)
    with sqlite3.connect(db) as c:
        c.executemany("INSERT INTO organisations (id, name) VALUES (?, ?)",
                      [(1, "A"), (2, "B")])
        c.executemany("INSERT INTO emission_factors (id, organisation_id, source, version, "
                      "value) VALUES (?, ?, ?, ?, ?)", [
                          (1, 1, "PACT", "pf-x", 4.2), (2, 1, "PACT", "pf-x", 4.2),
                          (3, 2, "PACT", "pf-x", 4.2),          # another tenant's: fine
                          (4, 1, "PACT", "pf-y", 1.0),
                          (5, 1, "DEFRA_DEMO", "2024.1", 1.0),  # not PACT: fine
                          (6, 1, "DEFRA_DEMO", "2024.1", 2.0),
                          (7, 1, "PACT", "pf-x", 4.2),
                          (8, None, "PACT", "pf-z", 1.0), (9, None, "PACT", "pf-z", 1.0)])
    run = _alembic_run(db, "upgrade", MIGRATION)
    assert run.returncode != 0, "the upgrade built over two factors for one footprint"
    assert "organisation 1, pf_id 'pf-x': factor ids 1, 2, 7" in run.stderr
    assert "1 (organisation, pf_id) pair" in run.stderr
    assert "Nothing was changed" in run.stderr
    for absent in ("pf-y", "pf-z", "organisation 2", "2024.1"):
        assert absent not in run.stderr
    # Nothing was changed: the revision, every row, no column and no index added.
    assert _current(db) == [PREVIOUS]
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM emission_factors").fetchone()[0] == 9
    assert "config_version" not in _columns(db, "pact_recipient_endpoints")
    assert "endpoint_version" not in _columns(db, "pact_outbound_events")
    assert _ddl(db, INDEX) is None
    # Resolved by hand, it goes through.
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM emission_factors WHERE id IN (2, 7)")
    # To this revision, not "head": a later revision is the head now, and this test is
    # about this one.
    _alembic(db, "upgrade", MIGRATION)
    assert _current(db) == [MIGRATION] and _ddl(db, INDEX) == WANT_DDL


def test_the_migration_downgrades_and_upgrades_again(tmp_path):
    db = tmp_path / "round.db"
    _alembic(db, "upgrade", MIGRATION)
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO organisations (id, name) VALUES (1, 'A')")
        c.execute("INSERT INTO pact_clients (id, organisation_id, client_id, "
                  "client_secret_hash, partner_name, revoked) "
                  "VALUES (1, 1, 'pact_x', 'h', 'P', 0)")
        c.execute("INSERT INTO pact_recipient_endpoints (organisation_id, pact_client_id, "
                  "events_url, token_url, recipient_client_id, client_secret_ciphertext) "
                  "VALUES (1, 1, 'https://p.example/3/events', 'https://p.example/t', "
                  "'us', 'c')")
    _alembic(db, "downgrade", PREVIOUS)
    assert _current(db) == [PREVIOUS] and _ddl(db, INDEX) is None
    assert "config_version" not in _columns(db, "pact_recipient_endpoints")
    assert "endpoint_version" not in _columns(db, "pact_outbound_events")
    _alembic(db, "upgrade", MIGRATION)
    assert _current(db) == [MIGRATION] and _ddl(db, INDEX) == WANT_DDL
    with sqlite3.connect(db) as c:                 # the endpoint kept is version 1 again
        assert c.execute("SELECT config_version FROM pact_recipient_endpoints").fetchall() \
            == [(1,)]

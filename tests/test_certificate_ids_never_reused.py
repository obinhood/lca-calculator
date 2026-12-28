"""A certificate's id is never given to another, so a withdrawal record names one
certificate for good (migration e2b7c4a19f58).

SQLite numbers a new row one above the highest id the table holds. Reproduced on main
(4588278c) through the API: register a certificate (id 1), withdraw it, register an
unrelated one: id 1 again, the id GET /hourly/certificate_withdrawals gives for the first.
PostgreSQL's sequence does not go back; it runs here as the control.
"""
import re

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import main as main_mod
from app.database import Base, _make_engine
from tests.postgres_util import BACKENDS
from tests.test_hourly_certificate_void_retirement import withdraw
from tests.test_hourly_certificates_counted_once import H, cert, make_env
from tests.test_hourly_load_uniqueness import _alembic

MIGRATION, PREVIOUS = "e2b7c4a19f58", "6a0c3e1d9b42"
COLUMNS = ("id, organisation_id, issuer, certificate_ref, production_start, production_end, "
           "kwh, technology, grid_region, production_device_id, kg_co2e_per_kwh, retired_at, "
           "retired_for_period_id, created_at")


@pytest.fixture(params=["models", "alembic", "postgresql"])
def env(request, tmp_path, monkeypatch):
    """SQLite as the models build it and as the migrations do, and PostgreSQL."""
    if request.param == "postgresql":
        engine = request.getfixturevalue("postgres_engine")
    else:
        url = f"sqlite:///{tmp_path / 'app.db'}"
        if request.param == "alembic":
            _alembic(url, "upgrade", "head")
        engine = _make_engine(url, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
    yield make_env(engine, monkeypatch)
    main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
    engine.dispose()


def test_a_withdrawn_certificates_id_is_not_given_to_the_next(env):
    """Withdrawn while it is the highest id, the only one, and again after."""
    given = []
    for n in range(3):
        cid = cert(env, env.a, ref=f"W-{n}").json()["id"]
        given.append(cid)
        assert withdraw(env, cid, "Entered twice.").status_code == 200
    last = cert(env, env.a, ref="KEPT").json()["id"]
    assert len({*given, last}) == 4, (given, last)
    r = env.client.get("/hourly/certificate_withdrawals", headers=env.a)
    named = [w["certificate_id"] for w in r.json()["items"]]
    assert sorted(named) == sorted(given) and last not in named


# id, organisation, issuer, reference, kWh, technology, retired at, retired for period.
_HELD = [(2, 1, "Reg", "R-2", 100.0, "wind", None, None),
         (5, 1, "Électricité", "R-5", 0.1, None, "2027-02-01T00:00:00", 1),
         (7, 2, "Reg", "r-2", 1e9, "solar", None, None)]


def _run(url, *statements):
    engine = _make_engine(url)
    try:
        with engine.begin() as c:
            for sql, params in statements:
                c.execute(text(sql), params)
    finally:
        engine.dispose()


def _read(url, sql):
    engine = _make_engine(url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text(sql))]
    finally:
        engine.dispose()


def _plant(url, held=(), withdrawn=()):
    """At the revision before: certificates, and records of withdrawn ones."""
    _alembic(url, "upgrade", PREVIOUS)
    _run(url, ("INSERT INTO organisations (id, name) VALUES (1, 'A'), (2, 'B')", {}),
         ("INSERT INTO reporting_periods (id, organisation_id, label, start_date, end_date) "
          "VALUES (1, 1, 'D1', '2027-01-01', '2027-01-01')", {}),
         *((f"INSERT INTO granular_certificates ({COLUMNS}) VALUES (:id, :org, :issuer, "
            ":ref, :s, :e, :kwh, :tech, 'GB', NULL, 0.0, :at, :period, '2026-06-01')",
            dict(zip(("id", "org", "issuer", "ref", "kwh", "tech", "at", "period"), r),
                 s=H[0], e=H[1])) for r in held),
         *(("INSERT INTO granular_certificate_withdrawals (organisation_id, certificate_id, "
            "issuer, certificate_ref, production_start, production_end, kwh, grid_region, "
            "kg_co2e_per_kwh, reason, actor, withdrawn_at) VALUES (1, :i, 'Reg', :ref, :s, :e, "
            "1.0, 'GB', 0.0, 'Entered twice.', 'test', '2026-06-02')",
            {"i": i, "ref": f"GONE-{i}", "s": H[0], "e": H[1]}) for i in withdrawn))


def _register(url, ref, **over):
    """The id the database gives a certificate inserted without one, as the app does."""
    values = {"org": 1, "issuer": "Reg", "ref": ref, "s": H[0], "e": H[1], "kwh": 1.0,
              "kg": 0.0, "period": None, **over}
    _run(url, ("INSERT INTO granular_certificates (organisation_id, issuer, certificate_ref, "
               "production_start, production_end, kwh, grid_region, kg_co2e_per_kwh, "
               "retired_for_period_id) VALUES (:org, :issuer, :ref, :s, :e, :kwh, 'GB', :kg, "
               ":period)", values))
    return _read(url, f"SELECT id FROM granular_certificates WHERE certificate_ref = '{ref}'"
                 )[0][0]


def _schema(url):
    """{object: its SQL} for the whole database, whitespace and the quotes a rename adds
    left out."""
    return {(t, n): sql and " ".join(sql.replace('"', "").split()) for t, n, sql in _read(
        url, "SELECT type, name, sql FROM sqlite_master WHERE name != 'sqlite_sequence'")}


def test_the_upgrade_keeps_every_row_index_and_constraint(tmp_path):
    """The whole of sqlite_master is compared, not only this table: AUTOINCREMENT, which
    SQLite allows only beside the column, is the one difference."""
    url = f"sqlite:///{tmp_path / 'held.db'}"
    _plant(url, _HELD, withdrawn=[3])
    # An index an operator added is kept too.
    _run(url, ("CREATE INDEX ix_operators_own ON granular_certificates (technology) "
               "WHERE technology IS NOT NULL", {}))
    before, rows = _schema(url), _read(url, f"SELECT {COLUMNS} FROM granular_certificates")
    _alembic(url, "upgrade", MIGRATION)
    after = _schema(url)
    table = ("table", "granular_certificates")
    was, now = before.pop(table), after.pop(table)
    assert after == before
    assert ("index", "uq_gc_issuer_lower_ref") in after and ("index",
                                                            "ix_operators_own") in after
    assert "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT," in now
    assert now.replace("PRIMARY KEY AUTOINCREMENT", "").replace(" ,", ",") == (
        was.replace(" PRIMARY KEY (id),", ""))
    assert _read(url, f"SELECT {COLUMNS} FROM granular_certificates") == rows
    assert len(rows) == 3 and _read(url, "PRAGMA foreign_key_check") == []
    assert _read(url, "PRAGMA integrity_check") == [("ok",)]

    # And each constraint still refuses. (Whatever uq_gc_issuer_ref refuses, the index on
    # the issuer in lower case refuses too, and first.)
    for why, over in (("ck_gc_kwh_pos", {"kwh": 0.0}), ("ck_gc_intensity_nonneg", {"kg": -1}),
                      ("ck_gc_window", {"e": H[0]}), ("FOREIGN KEY", {"org": 99}),
                      ("FOREIGN KEY", {"period": 99}),
                      ("uq_gc_issuer_lower_ref", {"issuer": "REG", "ref": "R-2"})):
        with pytest.raises(IntegrityError, match=re.escape(why)):
            _register(url, **{"ref": "X", **over})

    # Down again: the table as it was, and the old numbering with it.
    _alembic(url, "downgrade", PREVIOUS)
    assert _schema(url) == {table: was, **before}
    assert _read(url, f"SELECT {COLUMNS} FROM granular_certificates") == rows
    # And up once more.
    _alembic(url, "upgrade", MIGRATION)
    assert _schema(url) == {table: now, **after}
    assert _read(url, f"SELECT {COLUMNS} FROM granular_certificates") == rows


@pytest.mark.parametrize("held, withdrawn, first", [
    (_HELD, [], 8), (_HELD, [3], 8), (_HELD, [3, 11], 12), ([], [4], 5), ([], [], 1)])
def test_an_id_a_record_names_already_is_not_given_out(tmp_path, held, withdrawn, first):
    """One above the highest of the table's ids (7) and those the records name. With the
    table's own highest alone, a record of id 11 or 4 would name a later certificate."""
    url = f"sqlite:///{tmp_path / 'ids.db'}"
    _plant(url, held, withdrawn)
    said = _alembic(url, "upgrade", MIGRATION)
    assert "a withdrawal record names" not in said, said
    assert _register(url, "NEW-1") == first
    _run(url, ("DELETE FROM granular_certificates WHERE id = :i", {"i": first}))
    assert _register(url, "NEW-2") == first + 1


def test_an_id_given_twice_already_is_reported_and_left(tmp_path):
    url = f"sqlite:///{tmp_path / 'twice.db'}"
    _plant(url, _HELD, withdrawn=[5, 3])
    said = " ".join(_alembic(url, "upgrade", MIGRATION).split())
    assert "1 id(s) a withdrawal record names were given to a certificate registered " \
           "later" in said and said.count("ids 5") == 1, said
    assert [r[0] for r in _read(url, "SELECT id FROM granular_certificates ORDER BY id"
                                )] == [2, 5, 7]
    assert [r[0] for r in _read(url, "SELECT certificate_id FROM "
                                     "granular_certificate_withdrawals ORDER BY id")] == [5, 3]


def test_a_row_naming_a_period_that_is_not_there_does_not_stop_the_upgrade(tmp_path):
    """Stored while foreign keys were off."""
    url = f"sqlite:///{tmp_path / 'dangling.db'}"
    _plant(url, _HELD)
    import sqlite3
    with sqlite3.connect(tmp_path / "dangling.db") as c:        # foreign keys off
        c.execute("UPDATE granular_certificates SET retired_for_period_id = 99 WHERE id = 7")
    c.close()
    _alembic(url, "upgrade", MIGRATION)
    assert _read(url, "SELECT retired_for_period_id FROM granular_certificates WHERE id = 7"
                 ) == [(99,)]
    _alembic(url, "downgrade", PREVIOUS)


def test_an_upgrade_that_fails_part_way_leaves_the_table_as_it_was(tmp_path):
    """The table has a column, and an index on it, that no migration made: the rebuild has
    copied the rows and dropped the old table by the time the index cannot be made again."""
    url = f"sqlite:///{tmp_path / 'fails.db'}"
    _plant(url, _HELD, withdrawn=[11])
    _run(url, ("ALTER TABLE granular_certificates ADD COLUMN note VARCHAR", {}),
         ("CREATE INDEX ix_note ON granular_certificates (note)", {}))
    before, rows = _schema(url), _read(url, "SELECT * FROM granular_certificates")
    assert "no such column: note" in _alembic(url, "upgrade", MIGRATION, ok=False)
    assert _schema(url) == before
    assert _read(url, "SELECT * FROM granular_certificates") == rows
    assert _read(url, "SELECT version_num FROM alembic_version") == [(PREVIOUS,)]


def test_postgresql_is_left_as_it_was(empty_postgres_url):
    url = empty_postgres_url
    _plant(url, _HELD, withdrawn=[3])
    questions = [
        "SELECT table_name, column_name, data_type, column_default, is_nullable FROM "
        "information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2",
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1",
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM "
        "pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "SELECT oid::int, relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "ORDER BY 1",                                   # not even rebuilt alike
        "SELECT last_value, is_called FROM granular_certificates_id_seq",
        f"SELECT {COLUMNS} FROM granular_certificates ORDER BY id"]
    before = [_read(url, q) for q in questions]
    assert all(before)
    _alembic(url, "upgrade", MIGRATION)
    assert [_read(url, q) for q in questions] == before
    _alembic(url, "downgrade", PREVIOUS)
    assert [_read(url, q) for q in questions] == before


def test_the_model_and_the_migration_build_one_table(tmp_path):
    """`alembic check` does not compare AUTOINCREMENT. The one difference allowed is the
    server default the migration that made the table gave kg_co2e_per_kwh."""
    from sqlalchemy import create_engine
    from sqlalchemy.schema import CreateTable
    from app.models import GranularCertificate
    url = f"sqlite:///{tmp_path / 'head.db'}"
    _alembic(url, "upgrade", "head")

    def parts(sql):
        return sorted(p.strip() for p in " ".join(sql.replace('"', "").split()).replace(
            "DEFAULT '0' ", "").split(", "))
    built = _schema(url)[("table", "granular_certificates")]
    model = str(CreateTable(GranularCertificate.__table__).compile(create_engine("sqlite://")))
    assert "AUTOINCREMENT" in model and parts(built) == parts(model)

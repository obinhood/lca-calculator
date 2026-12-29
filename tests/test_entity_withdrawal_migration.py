"""Migration d8f3a1b6c927 lets an entity be withdrawn, up and down, with rows in place.

Run through the real chain with `alembic`, on SQLite and on PostgreSQL. SQLite cannot drop a
UNIQUE constraint, so there the table is rebuilt while corrections and hourly meters name its
rows, with foreign keys on as the app sets them: every row, CHECK, index and foreign key of
the whole database is compared before and after. No existing entity has been withdrawn.
"""
import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from app.database import _make_engine
from tests.test_activity_void_migration import _alembic, _sql, url  # noqa: F401  (fixture)
from tests.test_certificate_ids_never_reused import _read, _run, _schema
from tests.test_hourly_load_uniqueness import _alembic as _alembic_said

PREVIOUS, MIGRATION = "c4d91e7a3b52", "d8f3a1b6c927"
COLUMNS = ["withdrawn_at", "withdrawn_actor", "withdrawn_actor_user_id", "withdrawn_reason"]
INDEX = "uq_entity_live_org_name"
INSERT = ("INSERT INTO reporting_entities (id, organisation_id, name, accounting_category, "
          "equity_share_pct) VALUES ({}, {}, '{}', 'associate', {})")


def _planted(url):  # noqa: F811
    """At the revision before: three entities, and rows of other tables that name them."""
    _alembic(url, "upgrade", PREVIOUS)
    for statement in (
            "INSERT INTO organisations (id, name) VALUES (1, 'A'), (2, 'B')",
            INSERT.format(1, 1, "JV", 40), INSERT.format(4, 1, "jv", 0),
            INSERT.format(9, 2, "JV", "NULL"),
            "INSERT INTO reporting_entity_corrections (id, organisation_id, entity_id, "
            "changes, reason, actor, at) VALUES (1, 1, 1, '{}', 'typo', 'org_key', 'x')",
            "INSERT INTO hourly_meters (id, organisation_id, entity_id, metering_point) "
            "VALUES (1, 1, 4, 'P-1')"):
        _sql(url, statement)


def _rows(url):  # noqa: F811
    return [_sql(url, f"SELECT {what} ORDER BY id") for what in (
        "id, organisation_id, name, accounting_category, equity_share_pct, created_at, "
        "declared_at FROM reporting_entities",
        "id, entity_id FROM reporting_entity_corrections", "id, entity_id FROM hourly_meters")]


def _constraints(url):  # noqa: F811
    engine = create_engine(url)
    try:
        i, t = inspect(engine), "reporting_entities"
        return ({c["name"] for c in i.get_columns(t)},
                {c["name"] for c in i.get_check_constraints(t)},
                {(f["referred_table"], *f["constrained_columns"]) for f in i.get_foreign_keys(t)},
                {u["name"] for u in i.get_unique_constraints(t)}, i.get_pk_constraint(t))
    finally:
        engine.dispose()


def test_every_row_and_constraint_is_kept_both_ways_and_none_is_withdrawn(url):  # noqa: F811
    _planted(url)
    was, rows = _constraints(url), _rows(url)
    assert was[3] == {"uq_entity_org_name"} and len(was[1]) == 3 and all(rows)
    _alembic(url, "upgrade", MIGRATION)
    now = _constraints(url)
    assert now == (was[0] | set(COLUMNS), was[1], was[2], set(), was[4])
    assert _rows(url) == rows
    assert _sql(url, f"SELECT DISTINCT {', '.join(COLUMNS)} FROM reporting_entities") == [
        (None,) * 4]

    # One live entity of a name in an organisation, letter for letter; any number withdrawn.
    # `alembic check` does not compare an index's WHERE, so it is asked of the database.
    with pytest.raises(IntegrityError):
        _sql(url, INSERT.format(10, 1, "JV", 5))
    _sql(url, "UPDATE reporting_entities SET withdrawn_at = 'x' WHERE id = 1")
    _sql(url, INSERT.format(10, 1, "JV", 5))
    _sql(url, "UPDATE reporting_entities SET withdrawn_at = 'y' WHERE id = 10")
    _sql(url, INSERT.format(11, 1, "JV", 5))
    with pytest.raises(IntegrityError):
        _sql(url, "UPDATE reporting_entities SET withdrawn_at = NULL WHERE id = 1")
    for bad in (INSERT.format(12, 1, "K", 140), INSERT.format(12, 99, "K", 5)):
        with pytest.raises(IntegrityError):                         # a CHECK, a foreign key
            _sql(url, bad)
    _sql(url, "DELETE FROM reporting_entities WHERE id IN (10, 11)")

    said = " ".join(_alembic(url, "downgrade", PREVIOUS).split())
    assert "1 withdrawn entit(ies) are in the boundary of every new run again" in said
    assert _constraints(url) == was and _rows(url) == rows
    with pytest.raises(IntegrityError):
        _sql(url, INSERT.format(10, 1, "JV", 5))
    _alembic(url, "upgrade", MIGRATION)                      # up again, over the same rows
    assert _constraints(url) == now and _rows(url) == rows
    assert "withdrawn entit" not in _alembic(url, "downgrade", PREVIOUS)


def test_the_index_is_the_one_the_model_declares(url):  # noqa: F811
    from app.models import ReportingEntity
    [model] = [i for i in ReportingEntity.__table__.indexes if i.name == INDEX]
    _alembic(url, "upgrade", MIGRATION)
    dialect = create_engine(url).dialect.name
    [(built,)] = _sql(url, "SELECT sql FROM sqlite_master WHERE name = :n" if dialect == "sqlite"
                      else "SELECT indexdef FROM pg_indexes WHERE indexname = :n", n=INDEX)
    where = str(model.dialect_options[dialect]["where"])
    assert model.unique and [c.name for c in model.columns] == ["organisation_id", "name"]
    assert "UNIQUE" in built and "(organisation_id, name) WHERE" in built, built
    assert built.split("WHERE")[1].strip(" ()") == where == "withdrawn_at IS NULL"


def test_the_downgrade_refuses_while_two_share_a_name(url):  # noqa: F811
    """The older constraint could not hold them. What it says to do lets it through."""
    _planted(url)
    _alembic(url, "upgrade", MIGRATION)
    _sql(url, "UPDATE reporting_entities SET withdrawn_at = 'x' WHERE id = 1")
    _sql(url, INSERT.format(10, 1, "JV", 5))
    was, rows = _constraints(url), _rows(url)
    said = " ".join(_alembic_said(url, "downgrade", PREVIOUS, ok=False).split())
    assert "ids 1 and 10 ('JV')" in said and "Nothing was changed" in said
    assert _constraints(url) == was and _rows(url) == rows
    assert _sql(url, "SELECT version_num FROM alembic_version") == [(MIGRATION,)]
    _sql(url, "UPDATE reporting_entities SET name = 'JV (new)' WHERE id = 10")
    _alembic(url, "downgrade", PREVIOUS)


def test_on_sqlite_nothing_else_in_the_database_changes(tmp_path):
    """The whole of sqlite_master, an operator's own index included."""
    url = f"sqlite:///{tmp_path / 'held.db'}"
    _planted(url)
    _run(url, ("CREATE INDEX ix_operators_own ON reporting_entities (entity_ref) "
               "WHERE entity_ref IS NOT NULL", {}))
    before, table = _schema(url), ("table", "reporting_entities")
    _alembic(url, "upgrade", MIGRATION)
    after = _schema(url)
    was, now = before.pop(table), after.pop(table)
    index = after.pop(("index", INDEX))
    del before[("index", "sqlite_autoindex_reporting_entities_1")]
    assert after == before and ("index", "ix_operators_own") in after
    added = "".join(f" {c} {t}," for c, t in zip(COLUMNS, (
        "VARCHAR", "VARCHAR", "INTEGER", "TEXT")))
    assert now == was.replace(", CONSTRAINT uq_entity_org_name UNIQUE (organisation_id, name)",
                              "").replace("declared_at VARCHAR,", "declared_at VARCHAR," + added)
    assert "WHERE withdrawn_at IS NULL" in index
    assert _read(url, "PRAGMA foreign_key_check") == []
    assert _read(url, "PRAGMA integrity_check") == [("ok",)]
    _alembic(url, "downgrade", PREVIOUS)
    assert _schema(url)[table] == was


def test_foreign_keys_are_off_for_the_rebuild_alone(tmp_path):
    """On again for the next migration on the same connection. Inside an open transaction
    SQLite ignores the setting, and the rebuild would delete every parent row under its
    children: it is refused there, and nothing is changed."""
    from migrations.sqlite_rebuild import rebuild
    engine = _make_engine(f"sqlite:///{tmp_path / 'fk.db'}")
    try:
        with engine.connect() as c:
            with c.begin():
                c.exec_driver_sql("CREATE TABLE p (id INTEGER NOT NULL, note TEXT, "
                                  "PRIMARY KEY (id))")
                c.exec_driver_sql("CREATE TABLE k (id INTEGER PRIMARY KEY, "
                                  "p_id INTEGER REFERENCES p (id))")
                c.exec_driver_sql("INSERT INTO p VALUES (1, 'x')")
                c.exec_driver_sql("INSERT INTO k VALUES (1, 1)")

            def on():
                return c.exec_driver_sql("PRAGMA foreign_keys").scalar()
            with pytest.raises(RuntimeError, match="open transaction"), c.begin():
                c.exec_driver_sql("INSERT INTO k VALUES (2, 1)")
                rebuild(c, "p", ("note TEXT", "note VARCHAR"))
            with c.begin():
                assert on() == 1
            with pytest.raises(RuntimeError, match="found it 0 time"), c.begin():
                rebuild(c, "p", ("nota TEXT", "note VARCHAR"))
            with c.begin():
                assert on() == 1
            with c.begin():
                rebuild(c, "p", ("note TEXT", "note VARCHAR"))
                assert on() == 0
            with c.begin():
                assert on() == 1
                assert "note VARCHAR" in c.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE name = 'p'").scalar()
                assert c.exec_driver_sql("SELECT count(*) FROM p, k").scalar() == 1
    finally:
        engine.dispose()


def test_an_upgrade_that_fails_part_way_leaves_the_table_as_it_was(tmp_path):
    """The columns are already there, so adding them fails after the rebuild has dropped the
    old table and renamed the new one."""
    url = f"sqlite:///{tmp_path / 'fails.db'}"
    _planted(url)
    _run(url, ("ALTER TABLE reporting_entities ADD COLUMN withdrawn_reason TEXT", {}))
    before, rows = _schema(url), _rows(url)
    assert "duplicate column name: withdrawn_reason" in _alembic_said(
        url, "upgrade", MIGRATION, ok=False)
    assert _schema(url) == before and _rows(url) == rows
    assert _read(url, "SELECT version_num FROM alembic_version") == [(PREVIOUS,)]

"""Migration c4d91e7a3b52 lets an entity be corrected, up and down, with rows in place.

Run through the real chain with `alembic`, on SQLite and on PostgreSQL. No existing entity
has been corrected, and no existing run froze when its facts were stated: both columns are
null, which reads the entity's created_at as before. On the way down the entities keep what
they state now, and the log says how many corrections were dropped.
"""
import pytest
from sqlalchemy import create_engine, inspect

from tests.test_activity_void_migration import _alembic, _sql, url  # noqa: F401  (fixture)

PREVIOUS, MIGRATION = "b7e2d94c1f60", "c4d91e7a3b52"
TABLE = "reporting_entity_corrections"


def _schema(url):  # noqa: F811
    engine = create_engine(url)
    try:
        i = inspect(engine)
        return {t: {c["name"] for c in i.get_columns(t)} for t in i.get_table_names()
                if t in (TABLE, "reporting_entities", "run_entity_boundary")}
    finally:
        engine.dispose()


def test_no_entity_reads_as_corrected_and_the_downgrade_says_what_it_drops(url):  # noqa: F811
    _alembic(url, "upgrade", PREVIOUS)
    _sql(url, "INSERT INTO organisations (id, name) VALUES (1, 'A')")
    _sql(url, "INSERT INTO reporting_entities (id, organisation_id, name, accounting_category, "
              "equity_share_pct, created_at) VALUES (1, 1, 'JV', 'associate', 40, "
              "'2026-01-01T00:00:00+00:00')")
    was = _schema(url)
    assert TABLE not in was
    _alembic(url, "upgrade", MIGRATION)
    now = _schema(url)
    assert {t: now[t] - was[t] for t in was} == {
        "reporting_entities": {"declared_at"}, "run_entity_boundary": {"declared_at"}}
    row = "SELECT name, equity_share_pct, created_at{} FROM reporting_entities"
    assert _sql(url, row.format(", declared_at")) == [
        ("JV", 40.0, "2026-01-01T00:00:00+00:00", None)]
    assert _sql(url, f"SELECT count(*) FROM {TABLE}") == [(0,)]

    _sql(url, "UPDATE reporting_entities SET equity_share_pct = 30, declared_at = 'x'")
    _sql(url, f"INSERT INTO {TABLE} (id, organisation_id, entity_id, changes, reason, actor, at) "
              "VALUES (1, 1, 1, '{}', 'typo', 'org_key', 'x')")
    with pytest.raises(Exception, match="(?i)not.null"):
        _sql(url, f"INSERT INTO {TABLE} (id, organisation_id, entity_id, changes, reason, "
                  "actor, at) VALUES (2, 1, 1, '{}', NULL, 'org_key', 'x')")     # no reason
    assert "1 correction(s) are dropped" in _alembic(url, "downgrade", PREVIOUS)
    assert _schema(url) == was
    assert _sql(url, row.format("")) == [("JV", 30.0, "2026-01-01T00:00:00+00:00")]

    _alembic(url, "upgrade", MIGRATION)                      # up again, over the same row
    assert _schema(url) == now
    assert "dropped" not in _alembic(url, "downgrade", PREVIOUS)

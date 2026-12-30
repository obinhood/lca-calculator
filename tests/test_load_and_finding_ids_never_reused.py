"""An hourly load row's id, and a finding's, is never given to another (migration b6e9d4c1f728).

Reproduced on 59c95f48 through the API, on SQLite: the hourly report named load row 2 as one
to delete; it was deleted, the next hour uploaded was stored as 2, and the same DELETE sent
again deleted that hour. A finding on an erased invoice had id 1; the next screen gave 1 to a
finding on two other rows, and accepting finding 1 accepted that one. PostgreSQL's sequence
does not go back; it runs here as the control.
"""
import re

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from app.models import ActivityFinding, HourlyLoad
from tests.report_gates_util import seeded  # noqa: F401  (fixture)
from tests.test_activity_ids_never_reused import NOTE, ROW, _everything
from tests.test_activity_void_races import live  # noqa: F401  (fixture)
from tests.test_certificate_ids_never_reused import _read, _run, _schema
from tests.test_hourly_load_uniqueness import _alembic

MIGRATION, PREVIOUS = "b6e9d4c1f728", "a4c7e92d5b18"
TABLES = ("hourly_loads", "activity_findings")
OTHER = ("2025-03-15", "gas", "", "Works", 900, "kWh", "GB")


# --- through the API ---------------------------------------------------------------------------

def _load(o, point, hour, kwh):
    body = f"metering_point,hour_start,kwh,grid_region\n{point},{hour},{kwh},GB\n"
    assert o.ok(o.c.post("/hourly/loads", headers=o.h,
                         files={"file": ("load.csv", body)}))["accepted"] == 1


def _held(o):
    return {r["id"]: r["metering_point"] for r in o.ok(o.get("/hourly/loads"))["items"]}


def test_a_delete_sent_again_does_not_reach_the_hour_stored_after_the_one_it_named(
        live):  # noqa: F811
    o = live.org("Loads")
    day = o.period("Day", "2025-01-01", "2025-01-01")
    for point in ("7", "007"):                       # one meter, as a spreadsheet re-saves it
        _load(o, point, "2025-01-01T00:00:00Z", 5)
    said = o.ok(o.get("/reports/hourly_scope2", reporting_period_id=day))["ambiguous_load"]
    [wrong] = next(e["ids"] for e in said if e["metering_point"] == "007")

    def delete():
        return o.c.delete(f"/hourly/loads/{wrong}", headers=o.h)
    assert o.ok(delete())["metering_point"] == "007"
    _load(o, "main", "2025-01-01T01:00:00Z", 9)
    assert delete().status_code == 404
    assert sorted(_held(o).values()) == ["7", "main"] and max(_held(o)) > wrong


def test_a_decision_on_an_erased_rows_finding_does_not_reach_the_next_finding(
        live):  # noqa: F811
    o = live.org("Findings")

    def screened():
        o.ok(o.post("/activities/screen"))
        [f] = o.ok(o.get("/activities/findings"))["findings"]
        return f
    o.upload([ROW, ROW], "a.csv")
    first = screened()
    for activity in first["related_activity_ids"]:
        o.ok(o.c.delete(f"/activities/{activity}", headers=o.h))
    o.upload([OTHER, OTHER], "b.csv")
    second = screened()
    assert second["id"] > first["id"]
    r = o.post(f"/activities/findings/{first['id']}/dispose", {"note": NOTE}, status="accepted",
               reason_code="genuine_operational_change")
    assert r.status_code != 200 and "not found" in r.text, r.text
    assert screened()["status"] == "open"


# --- the migration ------------------------------------------------------------------------------

LOAD = ("INSERT INTO hourly_loads (organisation_id, metering_point, hour_start, kwh, "
        "grid_region{more}) VALUES (1, :point, :hour, :kwh, 'GB'{values})")
FINDING = ("INSERT INTO activity_findings (organisation_id, activity_id, finding_key, "
           "check_code, severity, status, expectation, threshold, observed, "
           "screening_version{more}) VALUES (1, :a, :key, 'duplicate_row', :severity, 'open', "
           "'e', 't', 'o', 'scr-v2'{values})")


def _store(url, table, n, id_=None, **over):
    """A row of `table`, numbered by the database unless `id_` is given; its id."""
    sql = LOAD if table == "hourly_loads" else FINDING
    values = ({"point": f"m{n}", "hour": "2025-01-01T00:00:00", "kwh": 0.1 * n}
              if table == "hourly_loads" else {"a": 1, "key": f"k{n}", "severity": "high"})
    _run(url, (sql.format(more="" if id_ is None else ", id",
                          values="" if id_ is None else ", :id"),
               {**values, **over, **({} if id_ is None else {"id": id_})}))
    where = f"metering_point = 'm{n}'" if table == "hourly_loads" else f"finding_key = 'k{n}'"
    return _read(url, f"SELECT id FROM {table} WHERE {where}")[0][0]


def _plant(url):
    """At the revision before: rows 2, 5 and 7 of each table. Foreign keys are on."""
    _alembic(url, "upgrade", PREVIOUS)
    _run(url, ("INSERT INTO organisations (id, name) VALUES (1, 'A')", {}),
         ("INSERT INTO activities (id, organisation_id) VALUES (1, 1)", {}))
    for table in TABLES:
        for i in (2, 5, 7):
            _store(url, table, i, id_=i)


def test_the_rebuild_keeps_every_row_index_and_constraint_both_ways(tmp_path):
    """All of sqlite_master and every row of the database: AUTOINCREMENT, which SQLite allows
    only beside the column, is the one difference."""
    url = f"sqlite:///{tmp_path / 'held.db'}"
    _plant(url)
    _run(url, ("CREATE INDEX ix_operators_own ON activity_findings (severity) "
               "WHERE severity = 'high'", {}),
         ("CREATE TRIGGER tr_operators_own AFTER UPDATE OF kwh ON hourly_loads BEGIN "
          "SELECT 1; END", {}))
    before, rows = _schema(url), _everything(url)
    assert [len(rows[t]) for t in TABLES] == [3, 3]
    _alembic(url, "upgrade", MIGRATION)
    after = _schema(url)
    assert _everything(url) == rows
    assert {("index", "ix_operators_own"), ("trigger", "tr_operators_own"),
            ("index", "uq_hourly_load_point_hour_no_entity")} <= set(after)
    for t in TABLES:
        was = before[("table", t)]
        assert after[("table", t)] == was.replace(
            "( id INTEGER NOT NULL,", "( id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,",
            1).replace(" PRIMARY KEY (id),", "") != was
    assert ({k: v for k, v in after.items() if k[1] not in TABLES}
            == {k: v for k, v in before.items() if k[1] not in TABLES})
    assert _read(url, "PRAGMA foreign_key_check") == []
    assert _read(url, "PRAGMA integrity_check") == [("ok",)]

    # Each kind of constraint still refuses, the partial index and the foreign keys included.
    for table, over, refusal in (
            ("hourly_loads", {"point": "m5"}, "UNIQUE"), ("hourly_loads", {"kwh": -1}, "CHECK"),
            ("activity_findings", {"key": "k5"}, "UNIQUE"),
            ("activity_findings", {"severity": "none"}, "CHECK"),
            ("activity_findings", {"a": 99}, "FOREIGN KEY")):
        with pytest.raises(IntegrityError, match=refusal):
            _store(url, table, 9, **over)

    # Numbered on from the highest, the highest deleted or not.
    for table in TABLES:
        assert _store(url, table, 8) == 8
        _run(url, (f"DELETE FROM {table} WHERE id IN (7, 8)", {}))
        assert _store(url, table, 10) == 9
        _run(url, (f"DELETE FROM {table} WHERE id = 9", {}))

    # Down again: the tables as they were, and the old numbering with them. And up once more.
    _alembic(url, "downgrade", PREVIOUS)
    assert _schema(url) == before
    for table in TABLES:
        assert _store(url, table, 11) == 6
        _run(url, (f"DELETE FROM {table} WHERE id = 6", {}))
    _alembic(url, "upgrade", MIGRATION)
    assert _schema(url) == after


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_a_failure_on_the_second_table_leaves_the_first_as_it_was(tmp_path, direction):
    """An operator's view names the second table, so SQLite refuses its rename after the first
    table was rebuilt."""
    url = f"sqlite:///{tmp_path / 'fails.db'}"
    _plant(url)
    at, to = (PREVIOUS, MIGRATION) if direction == "upgrade" else (MIGRATION, PREVIOUS)
    _alembic(url, "upgrade", at)
    _run(url, ("CREATE VIEW operators_own AS SELECT id FROM activity_findings", {}))
    before, rows = _schema(url), _everything(url)
    assert "error in view operators_own" in _alembic(url, direction, to, ok=False)
    assert _schema(url) == before and _everything(url) == rows
    assert _read(url, "SELECT version_num FROM alembic_version") == [(at,)]


def test_postgresql_is_left_as_it_was(empty_postgres_url):
    url = empty_postgres_url
    _plant(url)
    questions = [
        "SELECT oid::int, relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "ORDER BY 1",                                   # not even rebuilt alike
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM "
        "pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        *(q for t in TABLES for q in (f"SELECT last_value, is_called FROM {t}_id_seq",
                                      f"SELECT * FROM {t} ORDER BY id"))]
    before = [_read(url, q) for q in questions]
    assert all(before)
    _alembic(url, "upgrade", MIGRATION)
    assert [_read(url, q) for q in questions] == before
    _alembic(url, "downgrade", PREVIOUS)
    assert [_read(url, q) for q in questions] == before


def test_the_models_and_the_migration_number_alike(tmp_path):
    """`alembic check` does not compare AUTOINCREMENT, which a later batch migration of either
    table would drop without a word."""
    url = f"sqlite:///{tmp_path / 'head.db'}"
    _alembic(url, "upgrade", "head")
    built = _schema(url)
    for model in (HourlyLoad, ActivityFinding):
        said = " ".join(str(CreateTable(model.__table__).compile(
            create_engine("sqlite://"))).split())
        for sql in (said, built[("table", model.__tablename__)]):
            assert re.search(r"\( id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,", sql), sql

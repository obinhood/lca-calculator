"""An activity's id is never given to another, so what is recorded about a row is about that
row for good (migration f5c2e8a70b14).

Reproduced on 5033bb75 through the API: one invoice row uploaded twice (ids 1 and 2) is a
duplicate, investigated and accepted; row 2 is erased (DELETE /activities/2, no run froze
it); a third row, from another file, was stored as id 2. The finding's key hashes the check
and the ids, so the pair (1, the new row) read as accepted and no finding was open.
PostgreSQL's sequence does not go back; it runs here as the control.
"""
import json
import re
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from app.models import ActivityRecord, ScreeningPass
from tests.report_gates_util import seeded  # noqa: F401  (fixture)
from tests.test_activity_void_races import live  # noqa: F401  (fixture)
from tests.test_certificate_ids_never_reused import _read, _run, _schema
from tests.test_hourly_load_uniqueness import _alembic

MIGRATION, PREVIOUS = "f5c2e8a70b14", "d8f3a1b6c927"
ROW = ("2025-02-15", "electricity", "", "Depot", 500, "kWh", "GB")
NOTE = "Two meters on one supply, confirmed against the site drawings."
TABLE = ("table", "activities")


# --- through the API ---------------------------------------------------------------------------

def _ids(o):
    return sorted(a["id"] for a in o.ok(o.get("/activities"))["items"])


def _findings(o):
    o.ok(o.post("/activities/screen"))
    return {tuple(f["related_activity_ids"]): f
            for f in o.ok(o.get("/activities/findings"))["findings"]}


def test_an_acceptance_does_not_pass_to_the_row_stored_after_the_one_it_was_about(live):  # noqa: F811
    o = live.org("Reuse")
    o.upload([ROW, ROW], "a.csv")
    kept, erased = _ids(o)
    f = _findings(o)[(kept, erased)]
    assert (f["check_code"], f["status"]) == ("duplicate_row", "open")
    o.ok(o.post(f"/activities/findings/{f['id']}/dispose", {"note": NOTE}, status="accepted",
                reason_code="genuine_operational_change"))
    assert o.ok(o.c.delete(f"/activities/{erased}", headers=o.h))["action"] == "deleted"
    with live.Session() as db:
        [highest] = [p.max_activity_id for p in db.query(ScreeningPass).filter_by(
            organisation_id=o.id)]
    assert highest == erased

    o.upload([ROW], "second-invoice.csv")
    _, new = _ids(o)
    assert new > erased                 # and above the highest id that pass says it screened
    now = _findings(o)
    assert now[(kept, new)]["status"] == "open"
    assert now[(kept, erased)]["status"] == "superseded"


def test_the_only_rows_id_is_not_given_again_either(live):  # noqa: F811
    o = live.org("Emptied")
    given = []
    for n in range(3):
        o.upload([ROW], f"{n}.csv")
        [aid] = _ids(o)
        given.append(aid)
        o.ok(o.c.delete(f"/activities/{aid}", headers=o.h))
    assert len(set(given)) == 3 and given == sorted(given), given


# --- the migration ------------------------------------------------------------------------------

def _plant(url):
    """At the revision before: activities 2, 5 and 7, a row of each table that names one, and
    one of every table those need. Foreign keys are on, as the app sets them."""
    _alembic(url, "upgrade", PREVIOUS)
    _run(url, *((sql, {}) for sql in (
        "INSERT INTO organisations (id, name) VALUES (1, 'A'), (2, 'B')",
        "INSERT INTO emission_factors (id, category) VALUES (3, 'electricity')",
        "INSERT INTO calculation_runs (id, organisation_id, notes) VALUES (1, 1, NULL)")),
        *(("INSERT INTO activities (id, organisation_id, date, category, description, quantity, "
           "unit, geo, factor_id, suggested_factor_id, upload_hash, series_key) VALUES (:i, :o, "
           "'2025-02-15', 'electricity', :d, :q, 'kWh', 'GB', :f, :f, 'h', 's')",
           {"i": i, "o": org, "d": said, "q": q, "f": f}) for i, org, said, q, f in (
            (2, 1, "Dépôt: 50% 'peak'", 0.1, 3), (5, 1, None, 1e9, None), (7, 2, "", -0.0, 3))),
        *((sql, {}) for sql in (
            "INSERT INTO emission_line_items (id, run_id, activity_id, scope, method, co2e) "
            "VALUES (1, 1, 2, '2', 'location', 0.02), (2, 1, 5, '2', 'location', 2e8)",
            "INSERT INTO mapping_audit_events (id, organisation_id, activity_id, action, actor, "
            "at) VALUES (1, 1, 5, 'approved', 'org_key', 'x')",
            _finding(1, 5, [2, 5]), _pass(5))))


def _finding(id_, activity, related):
    return ("INSERT INTO activity_findings (id, organisation_id, activity_id, "
            "related_activity_ids, finding_key, check_code, severity, status, expectation, "
            "threshold, observed, effect_quantifiable, screening_version) "
            f"VALUES ({id_}, 1, {activity}, '{json.dumps(related)}', 'k{id_}', 'duplicate_row', "
            "'high', 'open', 'e', 't', 'o', true, 'scr-v2')")


def _pass(highest):
    return ("INSERT INTO screening_passes (organisation_id, screened_at, screening_version, "
            "materiality_pct, trivial_floor_pct, activities_screened, max_activity_id, "
            f"activities_fingerprint) VALUES (1, 'x', 'scr-v2', 5, 0.25, 1, {highest}, 'f')")


def _store(url, **over):
    """The id the database gives an activity inserted without one, as the app does."""
    values = {"org": 1, "factor": None, **over}
    _run(url, ("INSERT INTO activities (organisation_id, factor_id, description) "
               "VALUES (:org, :factor, 'new')", values))
    return _read(url, "SELECT max(id) FROM activities WHERE description = 'new'")[0][0]


def _everything(url):
    """Every row of every table but the version stamp."""
    return {t: _read(url, f'SELECT * FROM "{t}" ORDER BY 1') for (kind, t) in _schema(url)
            if kind == "table" and t != "alembic_version"}


def test_the_rebuild_keeps_every_row_child_index_and_constraint_both_ways(tmp_path):
    """The whole of sqlite_master and every row of the database is compared, not only this
    table: AUTOINCREMENT, which SQLite allows only beside the column, is the one difference."""
    url = f"sqlite:///{tmp_path / 'held.db'}"
    _plant(url)
    # What an operator added is kept too.
    _run(url, ("CREATE INDEX ix_operators_own ON activities (geo) WHERE geo IS NOT NULL", {}),
         ("CREATE TRIGGER tr_operators_own AFTER UPDATE OF geo ON activities BEGIN "
          "SELECT 1; END", {}))
    before, rows = _schema(url), _everything(url)
    assert [len(rows[t]) for t in ("activities", "emission_line_items", "activity_findings",
                                   "mapping_audit_events")] == [3, 2, 1, 1]
    _alembic(url, "upgrade", MIGRATION)
    after = _schema(url)
    was, now = before.pop(TABLE), after.pop(TABLE)
    assert after == before and _everything(url) == rows
    assert {("index", "ix_operators_own"), ("trigger", "tr_operators_own"),
            ("index", "ix_activities_upload_hash")} <= set(after)
    assert now == was.replace("id INTEGER NOT NULL,",
                              "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,", 1).replace(
        " PRIMARY KEY (id),", "") != was
    assert _read(url, "PRAGMA foreign_key_check") == []
    assert _read(url, "PRAGMA integrity_check") == [("ok",)]

    # Each foreign key still refuses, of the table and to it: a child's names the new table.
    for over in ({"org": 99}, {"factor": 99}):
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            _store(url, **over)
    for sql in ("DELETE FROM activities WHERE id = 5",
                "UPDATE emission_line_items SET activity_id = 99 WHERE id = 1",
                "UPDATE mapping_audit_events SET activity_id = 99", _finding(9, 99, [99])):
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            _run(url, (sql, {}))

    # Down again: the table as it was, and the old numbering with it. And up once more.
    _alembic(url, "downgrade", PREVIOUS)
    assert _schema(url) == {TABLE: was, **before} and _everything(url) == rows
    assert _read(url, "PRAGMA foreign_key_check") == []
    _run(url, ("DELETE FROM activities WHERE id = 7", {}))
    assert _store(url) == 6
    _run(url, ("DELETE FROM activities WHERE id = 6", {}))
    _alembic(url, "upgrade", MIGRATION)
    assert _schema(url) == {TABLE: now, **after}


NOTES = "UPDATE calculation_runs SET notes = '{}'"
COVERAGE = "UPDATE calculation_runs SET scope2_coverage_statement = '{}'"
_NAMING_11 = {
    "a line": "INSERT INTO emission_line_items (run_id, activity_id, method) "
              "VALUES (1, 11, 'location')",
    "a finding": _finding(2, 11, []),
    "the second of a finding's rows": _finding(2, 2, [2, 11]),
    "the mapping journal": "INSERT INTO mapping_audit_events (organisation_id, activity_id, "
                           "action, actor, at) VALUES (1, 11, 'approved', 'org_key', 'x')",
    "a screening pass": _pass(11),
    "a run's exclusions": NOTES.format('[{"activity_id": 11, "error": "negative quantity"}]'),
    "a run's unidentified lines": COVERAGE.format(
        '{"unidentified_carrier": {"activity_ids": [2, 11]}}'),
    "a run's lines with no residual mix": COVERAGE.format(
        '{"unidentified_carrier": {"activity_ids": [2], "residual_mix_not_applied": [11]}}'),
}
_NAMING_NONE = {
    "not JSON": NOTES.format("[11"), "not a list": NOTES.format("11"),
    "not entries": NOTES.format('[11, null, {"activity_id": "11"}, {"activity_id": true}]'),
    "no carrier": COVERAGE.format('{"unidentified_carrier": null, "load_kwh": 11}'),
    "not an object": COVERAGE.format("[11]"),
    "ids that are not a list": COVERAGE.format('{"unidentified_carrier": {"activity_ids": 11}}'),
}


@pytest.mark.parametrize("named, first", [(n, 12) for n in _NAMING_11]
                         + [(n, 8) for n in _NAMING_NONE])
def test_numbering_starts_above_every_id_a_record_names(tmp_path, named, first):
    """The table's own highest is 7. Activity 11 was erased, and one record still names it:
    with the table's highest alone the fourth upload from now would be 11 again. The record
    names no row, which is no reason to refuse the upgrade."""
    url = f"sqlite:///{tmp_path / 'ids.db'}"
    _plant(url)
    with closing(sqlite3.connect(tmp_path / "ids.db")) as c:              # foreign keys off
        c.execute({**_NAMING_11, **_NAMING_NONE}[named])
        c.commit()
    dangling = _read(url, "PRAGMA foreign_key_check")
    _alembic(url, "upgrade", MIGRATION)
    assert _read(url, "PRAGMA foreign_key_check") == dangling
    assert _store(url) == first
    _run(url, ("DELETE FROM activities WHERE id = :i", {"i": first}))
    assert _store(url) == first + 1


def test_an_empty_table_starts_at_one_or_above_what_is_named(tmp_path):
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    _alembic(url, "upgrade", MIGRATION)
    _run(url, ("INSERT INTO organisations (id, name) VALUES (1, 'A')", {}))
    assert _store(url) == 1
    url = f"sqlite:///{tmp_path / 'emptied.db'}"
    _alembic(url, "upgrade", PREVIOUS)
    _run(url, ("INSERT INTO organisations (id, name) VALUES (1, 'A')", {}), (_pass(4), {}))
    _alembic(url, "upgrade", MIGRATION)
    assert _store(url) == 5


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_a_rebuild_that_fails_part_way_leaves_the_table_as_it_was(tmp_path, direction):
    """An operator's view names the table, so SQLite refuses the rename: by then the rows are
    copied and the old table is dropped."""
    url = f"sqlite:///{tmp_path / 'fails.db'}"
    _plant(url)
    at, to = (PREVIOUS, MIGRATION) if direction == "upgrade" else (MIGRATION, PREVIOUS)
    _alembic(url, "upgrade", at)
    _run(url, ("CREATE VIEW operators_own AS SELECT id FROM activities", {}))
    before, rows = _schema(url), _everything(url)
    sequence = _read(url, "SELECT * FROM sqlite_sequence ORDER BY name")
    assert "error in view operators_own" in _alembic(url, direction, to, ok=False)
    assert _schema(url) == before and _everything(url) == rows
    assert _read(url, "SELECT * FROM sqlite_sequence ORDER BY name") == sequence
    assert _read(url, "SELECT version_num FROM alembic_version") == [(at,)]
    assert _read(url, "PRAGMA foreign_key_check") == []
    _run(url, ("DROP VIEW operators_own", {}))
    _alembic(url, direction, to)
    assert _everything(url) == rows


def test_a_rebuild_that_would_leave_a_child_without_its_parent_is_refused(tmp_path):
    """Foreign keys are off while it runs, so the rebuild asks what they would have said. The
    edit here makes SQLite drop the second of two alike rows without an error."""
    from app.database import _make_engine
    from migrations.sqlite_rebuild import rebuild
    url = f"sqlite:///{tmp_path / 'child.db'}"
    _run(url, *((sql, {}) for sql in (
        "CREATE TABLE p (id INTEGER NOT NULL, note TEXT, PRIMARY KEY (id))",
        "CREATE TABLE k (id INTEGER PRIMARY KEY, p_id INTEGER REFERENCES p (id))",
        "INSERT INTO p VALUES (1, 'x'), (2, 'x')", "INSERT INTO k VALUES (1, 1), (2, 2)")))
    before, engine = _schema(url), _make_engine(url)
    try:
        with engine.connect() as c:
            with pytest.raises(RuntimeError, match=r"1 row\(s\) that name one of its rows"):
                with c.begin():
                    rebuild(c, "p", ("note TEXT", "note TEXT UNIQUE ON CONFLICT IGNORE"))
    finally:
        engine.dispose()
    assert _schema(url) == before and _read(url, "SELECT id FROM p") == [(1,), (2,)]


def test_postgresql_is_left_as_it_was(empty_postgres_url):
    url = empty_postgres_url
    _plant(url)
    questions = [
        "SELECT oid::int, relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "ORDER BY 1",                                   # not even rebuilt alike
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM "
        "pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "SELECT last_value, is_called FROM activities_id_seq",
        "SELECT * FROM activities ORDER BY id"]
    before = [_read(url, q) for q in questions]
    assert all(before)
    _alembic(url, "upgrade", MIGRATION)
    assert [_read(url, q) for q in questions] == before
    _alembic(url, "downgrade", PREVIOUS)
    assert [_read(url, q) for q in questions] == before


def test_the_model_and_the_migration_build_one_table(tmp_path):
    """`alembic check` does not compare AUTOINCREMENT, which a later batch migration of this
    table would drop without a word."""
    url = f"sqlite:///{tmp_path / 'head.db'}"
    _alembic(url, "upgrade", "head")

    def parts(sql):
        # The foreign key alembic named has no name in the model.
        return sorted(re.sub(r"^CONSTRAINT \w+ FOREIGN", "FOREIGN", p.strip()) for p in
                      " ".join(sql.replace('"', "").split())[:-1].split(", "))
    model = str(CreateTable(ActivityRecord.__table__).compile(create_engine("sqlite://")))
    built = _schema(url)[TABLE]
    assert "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT" in built
    assert parts(built) == parts(model)

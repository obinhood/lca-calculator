"""The migration that records when a period was filed and which filed removal a record stands
for (c3f8a1d5e902), both ways, on both databases.

Nothing held before says either, so every existing row reads NULL: a time or a link made up
for one would settle which filed year restates which, or which removal counts.
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex

from app.models import RemovalRecord
from tests.postgres_util import BACKENDS
from tests.test_activity_ids_never_reused import _everything
from tests.test_certificate_ids_never_reused import _read, _run, _schema
from tests.test_hourly_load_uniqueness import _alembic

MIGRATION, PREVIOUS = "c3f8a1d5e902", "b6e9d4c1f728"
REMOVAL = ("INSERT INTO removal_records (id, organisation_id, reporting_period_id, record_kind, "
           "reverses_record_id, removal_category, method, scope, quantity_tco2e, "
           "quantification_method, attribute_retained, submission_hash, voided_at{more}) VALUES "
           "(:id, 1, :period, :kind, :reverses, 'land_based', 'afforestation', '1', :tonnes, "
           "'metered', {true}, :hash, :voided{values})")
TABLES = ("reporting_periods", "removal_records", "run_removal_lines")


def _store(url, id_, *, period=1, tonnes=5, voided=None, reverses=None, stands_for=None):
    linked = stands_for is not None
    _run(url, (REMOVAL.format(
        more=", stands_for_record_id" * linked, values=", :stands_for" * linked,
        true="true" if url.startswith("postgresql") else "1"),
        dict(id=id_, period=period, tonnes=tonnes, voided=voided, reverses=reverses,
             kind="reversal" if reverses else "removal", hash=f"h{id_}",
             **({"stands_for": stands_for} if linked else {}))))


def _plant(url):
    """At the revision before: a frozen period and an open one, a removal, a reversal of it, a
    voided one, and a run that froze the first."""
    _alembic(url, "upgrade", PREVIOUS)
    _run(url, ("INSERT INTO organisations (id, name) VALUES (1, 'A')", {}),
         ("INSERT INTO reporting_periods (id, organisation_id, label, start_date, end_date, "
          "frozen) VALUES (1, 1, 'FY25', '2025-01-01', '2025-12-31', :yes), "
          "(2, 1, 'FY25 again', '2025-01-01', '2025-12-31', :no)", {"yes": True, "no": False}),
         ("INSERT INTO calculation_runs (id, organisation_id, reporting_period_id) "
          "VALUES (1, 1, 1)", {}))
    _store(url, 2)
    _store(url, 5, tonnes=1, reverses=2)
    _store(url, 7, voided="2026-01-01T00:00:00")
    _run(url, ("INSERT INTO run_removal_lines (id, run_id, removal_record_id, removal_category, "
               "scope, record_kind, co2e, details) VALUES (3, 1, 2, 'land_based', '1', "
               "'removal', 5000, '{}')", {}))


def _held(url):
    return {t: _read(url, f"SELECT * FROM {t} ORDER BY id") for t in TABLES}


@pytest.fixture(params=BACKENDS)
def url(request, tmp_path):
    if request.param == "postgresql":
        return request.getfixturevalue("empty_postgres_url")
    return f"sqlite:///{tmp_path / 'held.db'}"


def test_every_row_is_kept_and_says_neither(url):
    _plant(url)
    before = _held(url)
    assert [len(before[t]) for t in TABLES] == [2, 3, 1]
    _alembic(url, "upgrade", MIGRATION)
    new = {"reporting_periods": 1, "removal_records": 2, "run_removal_lines": 0}
    assert _held(url) == {t: [(*r, *[None] * new[t]) for r in rows] for t, rows in before.items()}

    # One live record of a period stands for a filed one; a voided one, or another period's,
    # is in nobody's way. What it stands for is a record.
    _store(url, 8, period=2, stands_for=2)
    for over in ({"stands_for": 2}, {"stands_for": 99}):
        with pytest.raises(IntegrityError):
            _store(url, 9, period=2, **over)
    _store(url, 9, period=2, stands_for=2, voided="2026-01-01T00:00:00")
    _store(url, 10, period=1, stands_for=2)
    _run(url, ("UPDATE reporting_periods SET frozen_at = '2026-12-29T10:00:00' WHERE id = 1",
               {}))

    said = _alembic(url, "downgrade", PREVIOUS)
    assert "reporting_periods: 1 period(s) lose when they were filed" in said
    assert "removal_records: 3 removal record(s) lose which filed record" in said
    _run(url, ("DELETE FROM removal_records WHERE id > 7", {}))
    assert _held(url) == before
    _alembic(url, "upgrade", MIGRATION)


def test_sqlite_keeps_every_index_trigger_and_constraint_both_ways(tmp_path):
    """The rebuild that takes the column out again keeps all else, a child's rows and what an
    operator added included; so does the column put in."""
    url = f"sqlite:///{tmp_path / 'held.db'}"
    _plant(url)
    _run(url, ("CREATE INDEX ix_operators_own ON removal_records (method) WHERE voided_at IS "
               "NULL", {}),
         ("CREATE TRIGGER tr_operators_own AFTER UPDATE OF method ON removal_records BEGIN "
          "SELECT 1; END", {}))
    before, rows = _schema(url), _everything(url)
    _alembic(url, "upgrade", MIGRATION)
    after = _schema(url)
    column = "stands_for_record_id INTEGER REFERENCES removal_records (id), carried BOOLEAN, "
    assert {k: v for k, v in after.items() if before.get(k) != v} == {
        ("table", "removal_records"): after[("table", "removal_records")],
        ("table", "reporting_periods"): before[("table", "reporting_periods")].replace(
            "frozen BOOLEAN,", "frozen BOOLEAN, frozen_at VARCHAR,"),
        ("index", "uq_removal_live_stands_for"): (
            "CREATE UNIQUE INDEX uq_removal_live_stands_for ON removal_records "
            "(reporting_period_id, stands_for_record_id) "
            "WHERE voided_at IS NULL AND stands_for_record_id <> id")}
    assert after[("table", "removal_records")].replace(column, "") == before[
        ("table", "removal_records")]
    assert _read(url, "PRAGMA foreign_key_check") == []

    _alembic(url, "downgrade", PREVIOUS)
    assert _schema(url) == before and _everything(url) == rows
    assert _read(url, "PRAGMA foreign_key_check") == []
    assert _read(url, "PRAGMA integrity_check") == [("ok",)]
    for kw in ({"reverses": 99}, {"tonnes": 0}):
        with pytest.raises(IntegrityError):
            _store(url, 9, **kw)


def test_postgresql_keeps_every_index_and_constraint_both_ways(empty_postgres_url):
    url = empty_postgres_url
    _plant(url)
    questions = [
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM "
        "pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1"]
    before = [_read(url, q) for q in questions]
    assert all(before)
    _alembic(url, "upgrade", MIGRATION)
    assert [sorted(set(_read(url, q)) ^ set(was)) for q, was in zip(questions, before)] == [
        [("removal_records", "fk_removal_stands_for_record",
          "FOREIGN KEY (stands_for_record_id) REFERENCES removal_records(id)")],
        [("CREATE UNIQUE INDEX uq_removal_live_stands_for ON public.removal_records USING btree "
          "(reporting_period_id, stands_for_record_id) "
          "WHERE ((voided_at IS NULL) AND (stands_for_record_id <> id))",)]]
    _alembic(url, "downgrade", PREVIOUS)
    assert [_read(url, q) for q in questions] == before


def test_the_models_and_the_migration_index_alike(tmp_path):
    """`alembic check` does not compare a partial index's WHERE clause, so read it."""
    url = f"sqlite:///{tmp_path / 'head.db'}"
    _alembic(url, "upgrade", "head")
    index = next(i for i in RemovalRecord.__table__.indexes
                 if i.name == "uq_removal_live_stands_for")
    said = str(CreateIndex(index).compile(create_engine("sqlite://")))
    assert _schema(url)[("index", index.name)] == " ".join(said.split())

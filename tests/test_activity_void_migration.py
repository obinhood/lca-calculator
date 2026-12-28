"""Migration b7e2d94c1f60 adds a void to activities, up and down, with rows in place.

Run through the real chain with `alembic` in a subprocess, on SQLite and on PostgreSQL. A
run computed before the upgrade must read as it did: its activities are not voided, its
fingerprint is of the same set, so it is not stale. The older schema has no void, so on the
way down a voided row counts again, and the log says which.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from tests.postgres_util import BACKENDS

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS, MIGRATION = "6a0c3e1d9b42", "b7e2d94c1f60"
COLUMNS = {"voided_at", "void_reason", "voided_actor", "voided_actor_user_id"}


@pytest.fixture(params=BACKENDS)
def url(request, tmp_path):
    if request.param == "postgresql":
        return request.getfixturevalue("empty_postgres_url")
    return f"sqlite:///{tmp_path / 'void.db'}"


def _alembic(url, *args):
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                          env={**os.environ, "DATABASE_URL": str(url)},
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stderr


def _sql(url, statement, **params):
    engine = create_engine(url)
    try:
        with engine.begin() as c:
            r = c.execute(text(statement), params)
            return [tuple(row) for row in r] if r.returns_rows else None
    finally:
        engine.dispose()


def _columns(url):
    engine = create_engine(url)
    try:
        return {c["name"]: c for c in inspect(engine).get_columns("activities")}
    finally:
        engine.dispose()


def _seeded(url):
    """Two activities, and a run with a line on the first, at the previous revision."""
    _alembic(url, "upgrade", PREVIOUS)
    _sql(url, "INSERT INTO organisations (id, name) VALUES (1, 'A')")
    for i, kwh in ((1, 100000.0), (2, 2000.0)):
        _sql(url, "INSERT INTO activities (id, organisation_id, date, category, description, "
                  "quantity, unit, geo) VALUES (:i, 1, '2025-02-15', 'electricity', 'row', "
                  ":q, 'kWh', 'GB')", i=i, q=kwh)
    _sql(url, "INSERT INTO calculation_runs (id, organisation_id, created_at, total_co2e) "
              "VALUES (1, 1, '2026-01-01T00:00:00+00:00', 17337.144)")
    _sql(url, "INSERT INTO emission_line_items (id, run_id, activity_id, co2e, method) "
              "VALUES (1, 1, 1, 16997.2, 'location')")


def test_the_upgrade_voids_nothing_and_the_downgrade_says_what_counts_again(url):
    _seeded(url)
    was = _columns(url)
    assert COLUMNS.isdisjoint(was)
    _alembic(url, "upgrade", MIGRATION)
    now = _columns(url)
    assert set(now) - set(was) == COLUMNS and all(now[c]["nullable"] for c in COLUMNS)
    assert _sql(url, "SELECT id, quantity, voided_at, void_reason, voided_actor, "
                     "voided_actor_user_id FROM activities ORDER BY id") == [
        (1, 100000.0, None, None, None, None), (2, 2000.0, None, None, None, None)]
    assert _sql(url, "SELECT activity_id, co2e FROM emission_line_items") == [(1, 16997.2)]

    _sql(url, "UPDATE activities SET voided_at = '2026-02-01T00:00:00+00:00', "
              "void_reason = 'typo', voided_actor = 'org_key' WHERE id = 1")
    said = _alembic(url, "downgrade", PREVIOUS)
    assert "1 voided row(s) count again" in said and "(ids 1)" in said, said[-2000:]
    assert set(_columns(url)) == set(was)
    assert _sql(url, "SELECT id, quantity FROM activities ORDER BY id") == [
        (1, 100000.0), (2, 2000.0)]
    assert _sql(url, "SELECT count(*) FROM emission_line_items") == [(1,)]

    # And up again, over the same rows. With nothing voided, the way down says nothing.
    _alembic(url, "upgrade", MIGRATION)
    assert COLUMNS <= set(_columns(url))
    assert "count again" not in _alembic(url, "downgrade", PREVIOUS)

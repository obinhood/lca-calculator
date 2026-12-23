"""Migration 6a0c3e1d9b42 keys every stored credit and removal, voids a second entry of one
registry serial with the reason, and deletes nothing.

Run through the real chain with `alembic` in a subprocess against a SQLite file, seeded at
the previous revision with the rows the defect let in. `alembic check` does not compare a
partial index's WHERE clause, so the DDL is read back from the migrated database.
"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.schema import CreateIndex

from app.models import CarbonCredit, RemovalRecord
from app.services import credit_identity as ident

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS, MIGRATION = "d41c7a9e2b10", "6a0c3e1d9b42"
INDEXES = {"uq_credit_live_serial_key": (CarbonCredit, "carbon_credits (registry_key, serial_key)"),
           "uq_credit_live_submission": (CarbonCredit,
                                         "carbon_credits (organisation_id, submission_hash)"),
           "uq_removal_live_submission": (RemovalRecord,
                                          "removal_records (organisation_id, submission_hash)")}
CREDIT_COLUMNS = ("id, organisation_id, registry, project_id, serial_number, vintage_year, "
                  "quantity_tco2e, credit_type, ccp_approved, vcmi_claim, retired, "
                  "retirement_date, applied_to_run_id")
CREDITS = [  # id, org, registry, project, serial, vintage, qty, type, ccp, vcmi, retired, date, run
    (1, 1, "puro", None, "PURO-1", 2025, 1.0, "removal", 1, None, 1, "2026-01-02", 1),
    (2, 1, "Puro", None, "PURO-1", 2025, 1.0, "removal", 1, None, 1, "2026-01-03", 1),
    (3, 1, "puro", None, "puro-1 ", 2025, 1.0, "removal", 1, None, 0, None, None),
    (4, 2, "PURO", None, "PURO-1", 2025, 1.0, "removal", 1, None, 0, None, None),
    (5, 1, "verra", None, "VCS-9", 2020, 2.0, "avoidance", 0, None, 0, None, None),
    (6, 1, "verra", "VCS-1", None, 2020, 2.0, "avoidance", 0, None, 0, None, None),
    (7, 1, " Verra", "vcs-1", None, 2020, 2.0, "avoidance", 0, None, 0, None, None),
    (8, 2, "verra", "VCS-1", None, 2020, 2.0, "avoidance", 0, None, 0, None, None),
    (9, 1, "verra", "VCS-1", None, 2020, 2.5, "avoidance", 0, None, 0, None, None),
]
REMOVAL_COLUMNS = ("id, organisation_id, record_kind, removal_category, method, scope, "
                   "quantity_tco2e, quantification_method, attribute_retained, as_of_date, "
                   "monitoring_method")
REMOVALS = [  # id, org, kind, category, method, scope, qty, quantification, retained, as_of, prose
    (1, 1, "removal", "technological", "dac", "1", 5.0, "metered", 1, "2025-06-15", "a"),
    (2, 1, "removal", "technological", "DAC", "1", 5.0, "metered", 1, "20250615", "b"),
    (3, 1, "removal", "technological", "dac", "1", 3.0, "metered", 1, "2025-06-15", "a"),
    (4, 2, "removal", "technological", "dac", "1", 5.0, "metered", 1, "2025-06-15", "a"),
]


def _alembic(db, *args):
    run = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": f"sqlite:///{db}"},
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return run.stderr


def _rows(db, sql):
    with closing(sqlite3.connect(db)) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(sql)]


def _ddl(db, name):
    row = _rows(db, f"SELECT sql FROM sqlite_master WHERE name = '{name}'")
    return " ".join(row[0]["sql"].split()) if row else None


def _seeded(tmp_path):
    db = tmp_path / "register.db"
    _alembic(db, "upgrade", PREVIOUS)
    with closing(sqlite3.connect(db)) as c:
        c.execute("PRAGMA foreign_keys=ON")
        c.executemany("INSERT INTO organisations (id, name) VALUES (?, ?)", [(1, "A"), (2, "B")])
        c.execute("INSERT INTO calculation_runs (id, organisation_id) VALUES (1, 1)")
        c.executemany(f"INSERT INTO carbon_credits ({CREDIT_COLUMNS}) VALUES "
                      f"({', '.join('?' * 13)})", CREDITS)
        c.executemany(f"INSERT INTO removal_records ({REMOVAL_COLUMNS}) VALUES "
                      f"({', '.join('?' * 11)})", REMOVALS)
        c.commit()
    return db


def test_the_upgrade_keys_every_credit_and_voids_a_second_entry_of_one_serial(tmp_path):
    db = _seeded(tmp_path)
    log = _alembic(db, "upgrade", "head")
    credits = {r["id"]: r for r in _rows(db, "SELECT * FROM carbon_credits ORDER BY id")}
    assert {"registry_key", "serial_key", "submission_hash", "voided_at",
            "voided_applied_to_run_id"} <= set(credits[1]), sorted(credits[1])
    assert sorted(credits) == [r[0] for r in CREDITS]                     # nothing deleted
    assert {i: (r["registry_key"], r["serial_key"]) for i, r in credits.items()} == {
        1: ("puro", "puro-1"), 2: ("puro", "puro-1"), 3: ("puro", "puro-1"),
        4: ("puro", "puro-1"), 5: ("verra", "vcs-9"), 6: ("verra", None),
        7: ("verra", None), 8: ("verra", None), 9: ("verra", None)}
    # One serial, one live entry: the oldest. The rest are voided, saying why, by the engine.
    assert [i for i, r in credits.items() if r["voided_at"]] == [2, 3, 4]
    for i in (2, 3, 4):
        r = credits[i]
        assert (r["voided_actor"], r["voided_actor_user_id"]) == ("engine", None)
        assert r["void_reason"].startswith(f"voided by database migration {MIGRATION}, "
                                           f"not by a person")
        own = "credit id 1, registered first" in r["void_reason"]
        assert own is (r["organisation_id"] == 1), r["void_reason"]
    # A retirement is kept; the run it was applied to stops counting it.
    assert (credits[2]["retired"], credits[2]["retirement_date"]) == (1, "2026-01-03")
    assert (credits[2]["applied_to_run_id"], credits[2]["voided_applied_to_run_id"]) == (None, 1)
    assert (credits[1]["applied_to_run_id"], credits[1]["voided_at"]) == (1, None)
    # A credit with no serial is identified by its fields: the oldest keeps the hash, a
    # later copy is left counted with none, and another organisation's is its own.
    assert credits[6]["submission_hash"] == ident.credit_submission_hash(
        1, registry="verra", project_id="VCS-1", vintage_year=2020, quantity_tco2e=2.0,
        credit_type="avoidance", ccp_approved=False, vcmi_claim=None)
    assert credits[7]["submission_hash"] is None and credits[7]["voided_at"] is None
    assert credits[8]["submission_hash"] and credits[9]["submission_hash"]
    assert len({credits[i]["submission_hash"] for i in (6, 8, 9)}) == 3
    assert all(credits[i]["submission_hash"] is None for i in (1, 2, 3, 4, 5))

    removals = {r["id"]: r for r in _rows(db, "SELECT * FROM removal_records ORDER BY id")}
    assert sorted(removals) == [1, 2, 3, 4] and not any(r["voided_at"] for r in removals.values())
    # Record 2 is record 1 with its method in capitals, its day spelt 20250615 and its prose
    # reworded: the same submission, left counted with no hash.
    assert removals[2]["submission_hash"] is None
    assert len({removals[i]["submission_hash"] for i in (1, 3, 4)}) == 3

    assert "carbon_credits: voided 3 entr(ies)" in log
    assert "2 repeats 1, 3 repeats 1, 4 repeats 1" in log
    assert "carbon_credits: 1 credit(s) with no serial" in log and "7 repeats 6" in log
    assert "removal_records: 1 record(s)" in log and "2 repeats 1" in log


def test_the_upgrade_builds_each_live_index_with_its_where_clause(tmp_path):
    db = tmp_path / "head.db"
    _alembic(db, "upgrade", "head")
    sqlite = create_engine("sqlite://")
    for name, (model, on) in INDEXES.items():
        assert _ddl(db, name) == f"CREATE UNIQUE INDEX {name} ON {on} WHERE voided_at IS NULL"
        index = next(i for i in model.__table__.indexes if i.name == name)
        assert _ddl(db, name) == " ".join(str(CreateIndex(index).compile(sqlite)).split())
    table = _ddl(db, "carbon_credits")
    assert "uq_credit_registry_serial" not in table                     # the raw key is gone
    assert "CONSTRAINT ck_credit_qty_pos CHECK (quantity_tco2e > 0)" in table   # kept


def test_the_downgrade_restores_the_raw_key_and_refuses_while_two_rows_share_one(tmp_path):
    db = _seeded(tmp_path)
    _alembic(db, "upgrade", "head")
    log = _alembic(db, "downgrade", PREVIOUS)
    # The older schema has no void: what was voided is live again, and the log says so.
    assert "carbon_credits: 3 voided entr(ies) are live again, applied to no run," in log
    assert "(ids 2, 3, 4)" in log
    assert "uq_credit_registry_serial" in _ddl(db, "carbon_credits")
    assert "registry_key" not in _ddl(db, "carbon_credits")
    assert "voided_at" not in _ddl(db, "removal_records")
    assert len(_rows(db, "SELECT id FROM carbon_credits")) == len(CREDITS)
    _alembic(db, "upgrade", "head")
    # Voided, then registered again with the same spelling: the raw key cannot hold both.
    with closing(sqlite3.connect(db)) as c:
        c.execute("UPDATE carbon_credits SET voided_at = '2026-12-23' WHERE id = 1")
        c.execute("INSERT INTO carbon_credits (id, organisation_id, registry, serial_number, "
                  "quantity_tco2e, credit_type, registry_key, serial_key) VALUES "
                  "(10, 2, 'puro', 'PURO-1', 1.0, 'removal', 'puro', 'puro-1')")
        c.commit()
    refused = subprocess.run([sys.executable, "-m", "alembic", "downgrade", PREVIOUS],
                             cwd=ROOT, env={**os.environ, "DATABASE_URL": f"sqlite:///{db}"},
                             capture_output=True, text=True, timeout=300)
    assert refused.returncode != 0
    assert "'puro' 'PURO-1' (2 rows, ids 1..10)" in refused.stderr, refused.stderr[-2000:]
    assert "registry_key" in _ddl(db, "carbon_credits")                 # nothing changed


def _migration():
    path = next((ROOT / "migrations" / "versions").glob(f"{MIGRATION}_*.py"))
    spec = importlib.util.spec_from_file_location("credit_register_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migrations_copy_of_the_identity_agrees_with_the_app_at_this_version():
    """The migration replicates the identity rather than importing it, PINNED: while the
    app is at cc-v1 and rr-v1, the two must agree on every field."""
    m = _migration()
    assert (ident.CREDIT_IDENTITY_VERSION, ident.REMOVAL_IDENTITY_VERSION) == ("cc-v1", "rr-v1")
    assert m.REMOVAL_FIELDS == ident.REMOVAL_IDENTITY_FIELDS
    for value in (None, "", "  ", "Puro", " PURO ", "ﬁ-1", "Straße", "\tVCS-77 ",
                  "S1\u200b", "pu\u00adro", "\ufeffpuro", "\u200b", "VCS  77", "VCS\t77"):
        assert m._key(value) == ident.identity_key(value), value
    # Both drop what draws nothing and read a run of whitespace as one space.
    assert [m._key(v) for v in ("S1\u200b", "pu\u00adro", "\u200b", "VCS \t 77")] == [
        "s1", "puro", None, "vcs 77"]
    credit = SimpleNamespace(organisation_id=3, registry=" Gold_Standard", project_id="GS-9",
                             serial_number=None, vintage_year=2021, quantity_tco2e=5,
                             credit_type="removal", ccp_approved=True, vcmi_claim="Gold ")
    assert m.credit_hash(vars(credit)) == ident.credit_hash_of(credit)
    record = {n: None for n in ident.REMOVAL_IDENTITY_FIELDS}
    record.update(organisation_id=3, record_kind="removal", removal_category="land_based",
                  method="Biochar ", scope="3", quantity_tco2e=2, attribute_retained=1,
                  quantification_method="gain_loss", uncertainty_pct=12, as_of_date="20251231",
                  credit_serial_if_sold=" X-1")
    assert m.removal_hash(record) == ident.removal_hash_of(SimpleNamespace(**record))
    assert json.dumps(m.removal_hash(record))                 # a plain string, stored as is

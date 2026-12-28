"""granular_certificates: on SQLite, an id is never handed out twice

Revision ID: e2b7c4a19f58
Revises: 6a0c3e1d9b42
Create Date: 2026-12-28 10:00:00

Withdrawing a certificate (POST /hourly/certificates/{id}/withdraw) deletes its row and
keeps a record of it in granular_certificate_withdrawals, whose certificate_id is the
deleted row's id. SQLite gives a new row one more than the highest id in the table, so
when the highest was the one withdrawn, the next certificate registered took its id:
register (id 1), withdraw it, register another (id 1). The record then named a later,
unrelated certificate.

On SQLite the table is rebuilt with AUTOINCREMENT, which never hands an id out again, and
its sequence is started at the highest id the table holds or a withdrawal record names.
PostgreSQL's sequence never goes back, so nothing is done there.

The rebuild copies every row as it is, declares the table as c5d6e7f8a9b0 did, and runs
every index's own stored statement again: alembic's batch mode reads neither a CHECK
constraint nor an index on an expression (uq_gc_issuer_lower_ref) back from SQLite, and
would drop them. No table references this one, so dropping the old copy is safe with
foreign keys on. It is one transaction: a failure leaves the table as it was.

A record whose id a later certificate already holds is logged, not changed: the record is
of what was withdrawn, and names it by issuer and reference too.

DOWNGRADE rebuilds the table without AUTOINCREMENT, keeping every row.
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e2b7c4a19f58'
down_revision: Union[str, None] = '6a0c3e1d9b42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

TABLE, REBUILT = 'granular_certificates', 'granular_certificates_rebuilt'
_LISTED = 50


def _rebuild(bind, autoincrement: bool) -> None:
    # pysqlite opens a transaction before a write to a row, not before a CREATE or DROP.
    if not bind.connection.dbapi_connection.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")
    # A row stored while foreign keys were off may name a period that is not there. It is
    # copied as it is, which is no reason to refuse the upgrade.
    bind.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
    indexes = [r[0] for r in bind.execute(sa.text(
        "SELECT sql FROM sqlite_master WHERE tbl_name = :t AND type IN ('index', 'trigger') "
        "AND sql IS NOT NULL ORDER BY rowid"), {"t": TABLE})]
    rebuilt = op.create_table(
        REBUILT,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organisation_id", sa.Integer(),
                  sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("issuer", sa.String(), nullable=False),
        sa.Column("certificate_ref", sa.String(), nullable=False),
        sa.Column("production_start", sa.String(), nullable=False),
        sa.Column("production_end", sa.String(), nullable=False),
        sa.Column("kwh", sa.Float(), nullable=False),
        sa.Column("technology", sa.String(), nullable=True),
        sa.Column("grid_region", sa.String(), nullable=False),
        sa.Column("production_device_id", sa.String(), nullable=True),
        sa.Column("kg_co2e_per_kwh", sa.Float(), nullable=False, server_default="0"),
        sa.Column("retired_at", sa.String(), nullable=True),
        sa.Column("retired_for_period_id", sa.Integer(),
                  sa.ForeignKey("reporting_periods.id"), nullable=True),
        sa.Column("created_at", sa.String(), nullable=True),
        sa.UniqueConstraint("issuer", "certificate_ref", name="uq_gc_issuer_ref"),
        sa.CheckConstraint("kwh > 0", name="ck_gc_kwh_pos"),
        sa.CheckConstraint("kg_co2e_per_kwh >= 0", name="ck_gc_intensity_nonneg"),
        sa.CheckConstraint("production_end > production_start", name="ck_gc_window"),
        sqlite_autoincrement=autoincrement,
    )
    columns = ", ".join(c.name for c in rebuilt.columns)
    bind.exec_driver_sql(f"INSERT INTO {REBUILT} ({columns}) SELECT {columns} FROM {TABLE}")
    op.drop_table(TABLE)
    op.rename_table(REBUILT, TABLE)
    for statement in indexes:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    _rebuild(bind, autoincrement=True)
    last = bind.execute(sa.text(
        f"SELECT max(coalesce((SELECT max(id) FROM {TABLE}), 0), coalesce((SELECT "
        "max(certificate_id) FROM granular_certificate_withdrawals), 0))")).scalar()
    # The copy left the table's own highest id there, or no row when it is empty.
    bind.execute(sa.text("DELETE FROM sqlite_sequence WHERE name = :t"), {"t": TABLE})
    bind.execute(sa.text("INSERT INTO sqlite_sequence (name, seq) VALUES (:t, :seq)"),
                 {"t": TABLE, "seq": last})
    reused = [r[0] for r in bind.execute(sa.text(
        "SELECT DISTINCT certificate_id FROM granular_certificate_withdrawals WHERE "
        f"certificate_id IN (SELECT id FROM {TABLE}) ORDER BY certificate_id"))]
    if reused:
        log.warning(
            "granular_certificates: %d id(s) a withdrawal record names were given to a "
            "certificate registered later; both are left as they are, and the record names "
            "the one withdrawn by issuer and reference: ids %s%s", len(reused),
            ", ".join(str(i) for i in reused[:_LISTED]),
            "" if len(reused) <= _LISTED else f" and {len(reused) - _LISTED} more")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _rebuild(bind, autoincrement=False)

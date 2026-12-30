"""when a period was filed, and which filed removal a record stands for

Revision ID: c3f8a1d5e902
Revises: b6e9d4c1f728
Create Date: 2026-12-29 19:00:00

Facts about a restated year that nothing stored, so each was guessed.

reporting_periods.frozen_at
    When the period was first frozen. Of two frozen periods over the same dates, the one with
    the later run was taken to restate the other, whichever was filed first: filing a draft
    computed before a filed year took that year from 9 t of credits to 19 t, and from not
    neutral to neutral. NULL on every existing row, frozen or not: when is not known, and the
    order of the runs goes on deciding between two such.
removal_records.stands_for_record_id
    The record of a filed year this one is in the year that restates it. A removal of 5 t put
    right as 4 t equals it in no comparison of fields, and both were counted. A record that
    names itself stands for none, whatever states the same. NULL on every existing row: none
    has said so.
removal_records.carried
    Whether the record is the copy the carry made of that one. One typed in with the same
    figures may be another removal, and says so by no field. NULL on every existing row: none
    was carried.
uq_removal_live_stands_for (reporting_period_id, stands_for_record_id), over the records not
    voided and do not name themselves: one record of a period stands for a filed one.

SQLite takes the foreign key with the column, in place, and Alembic writes it apart, so the
column is added by hand there.

DOWNGRADE drops all three. The older code reads none: how many periods lose their time and how
many records what they stand for is logged. SQLite drops no column a foreign key is on, so
removal_records is rebuilt (migrations/sqlite_rebuild.py); every other row, column, constraint
and index is kept.
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from migrations.sqlite_rebuild import rebuild

# revision identifiers, used by Alembic.
revision: str = 'c3f8a1d5e902'
down_revision: Union[str, None] = 'b6e9d4c1f728'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

PERIODS, REMOVALS = "reporting_periods", "removal_records"
WHEN, WHICH = "frozen_at", "stands_for_record_id"
INDEX, KEY = "uq_removal_live_stands_for", "fk_removal_stands_for_record"
WHICH_SQL = f"{WHICH} INTEGER REFERENCES {REMOVALS} (id)"
COPY = "carried"
LIVE = f"voided_at IS NULL AND {WHICH} <> id"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # All of it or none: SQLite commits each statement on its own otherwise.
        if not bind.connection.dbapi_connection.in_transaction:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
        op.execute(f"ALTER TABLE {REMOVALS} ADD COLUMN {WHICH_SQL}")
    else:
        op.add_column(REMOVALS, sa.Column(WHICH, sa.Integer(), nullable=True))
        op.create_foreign_key(KEY, REMOVALS, REMOVALS, [WHICH], ["id"])
    op.add_column(REMOVALS, sa.Column(COPY, sa.Boolean(), nullable=True))
    op.add_column(PERIODS, sa.Column(WHEN, sa.String(), nullable=True))
    op.create_index(INDEX, REMOVALS, ["reporting_period_id", WHICH], unique=True,
                    sqlite_where=sa.text(LIVE), postgresql_where=sa.text(LIVE))


def downgrade() -> None:
    bind = op.get_bind()
    for table, column, lost in (
            (PERIODS, WHEN, "period(s) lose when they were filed, and of two over the same "
                            "dates the one computed last restates the other again"),
            (REMOVALS, WHICH, "removal record(s) lose which filed record they stand for")):
        n = bind.execute(sa.text(f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL")
                         ).scalar()
        if n:
            log.warning("%s: %d %s", table, n, lost)
    if bind.dialect.name == "sqlite":
        rebuild(bind, REMOVALS, (f", {WHICH_SQL}, {COPY} BOOLEAN", ""), without=(INDEX,))
    else:
        op.drop_index(INDEX, table_name=REMOVALS)
        op.drop_constraint(KEY, REMOVALS, type_="foreignkey")
        op.drop_column(REMOVALS, WHICH)
        op.drop_column(REMOVALS, COPY)
    op.drop_column(PERIODS, WHEN)

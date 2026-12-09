"""hourly loads: record whether a metering point is stored as its source gave it

Revision ID: 905ab3d65268
Revises: 431092e0db2e
Create Date: 2026-12-09 17:00:00.000000

The CSV upload let pandas infer a type for the metering_point column, so the id stored
was not always the id in the file: "007" became "7", "1001" became "1001.0" when the
column held a blank cell, and a meter named "NA" became the default meter. The upload
now reads that column as text, and every writer marks the row `metering_point_verbatim`.

NOTHING IS BACK-FILLED, AND NO ID IS REWRITTEN
A row written before cannot be re-read — the file is gone — so whether its id was
rewritten is unknown, and it stays NULL. Rewriting "1001.0" to "1001" would be a guess:
"007" and "7" may be two real meters. Instead the matcher withholds an hour two meters
hold when a NULL row's id may be a misreading of the other's
(hourly_inputs._one_meter_two_names), and lists both by id for correction.

Additive, nullable, no server default; the downgrade drops the column.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '905ab3d65268'
down_revision: str = '431092e0db2e'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('hourly_loads',
                  sa.Column('metering_point_verbatim', sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column('hourly_loads', 'metering_point_verbatim')

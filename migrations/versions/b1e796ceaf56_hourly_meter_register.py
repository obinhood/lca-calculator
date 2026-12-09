"""hourly Scope 2: a register of the metering points an organisation has

Revision ID: b1e796ceaf56
Revises: 834f66d3b500
Create Date: 2026-12-09 23:00:00.000000

Hourly coverage learned of a meter only from its load rows (`hourly_loads`), so a meter
with NO row in a period was invisible: the report counted the meters it saw, read the
period complete, and published a total that left that site's consumption out.

hourly_meters
-------------
One row per (organisation, entity, metering point) the organisation declares it has, with
a label and INCLUSIVE active days (YYYY-MM-DD). With any row, every registered meter
active during part of a period is expected in every hour of it
(services/hourly_meter_register.py). Retiring sets `active_to`; nothing deletes a row.
TENANT_DIRECT and exported.

Purely additive and back-fills NOTHING: no organisation had a register, and inventing one
from the load rows would register exactly the meters that reported, the blind spot this
closes. An organisation with no row is reported as before, with its completeness labelled
`not_verified`.

The downgrade drops the table. The report then reverts to counting only the meters that
reported, as before this revision.
"""
from alembic import op
import sqlalchemy as sa


revision: str = 'b1e796ceaf56'
down_revision: str = '834f66d3b500'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'hourly_meters',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('entity_id', sa.Integer(), nullable=True),
        sa.Column('metering_point', sa.String(), nullable=False),
        sa.Column('label', sa.String(), nullable=True),
        sa.Column('active_from', sa.String(), nullable=True),
        sa.Column('active_to', sa.String(), nullable=True),
        sa.Column('created_at', sa.String(), nullable=True),
        sa.Column('retired_at', sa.String(), nullable=True),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id'], ),
        sa.ForeignKeyConstraint(['entity_id'], ['reporting_entities.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('organisation_id', 'entity_id', 'metering_point',
                            name='uq_hourly_meter_point'),
        sa.CheckConstraint("active_from IS NULL OR active_to IS NULL "
                           "OR active_to >= active_from", name='ck_hourly_meter_window'),
    )


def downgrade() -> None:
    op.drop_table('hourly_meters')

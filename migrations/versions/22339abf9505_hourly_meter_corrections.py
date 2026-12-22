"""hourly Scope 2 meter register: corrections, withdrawals and their history

Revision ID: 22339abf9505
Revises: b1e796ceaf56
Create Date: 2026-12-22 12:00:00.000000

The meter register (b1e796ceaf56) decides whether an hourly total is published, but a
registration could not be corrected (a mistyped point withheld every total, and the only
way out was a false retirement date), a retirement could not be undone, a meter
registered in error could not be removed, and only a registration's current state was
kept: who registered a meter, and every earlier value of a field, was lost.

hourly_meters
-------------
  withdrawn_at, withdrawal_reason   when and why a registration was withdrawn (a meter
                                    that was never the organisation's). NULL = in the
                                    register. Withdrawn meters are in no period's
                                    register; the row stays.

  uq_hourly_meter_point -> uq_hourly_meter_live_point
      The unique constraint on (organisation, entity, point) becomes a unique index on
      the rows NOT withdrawn, so a point withdrawn in error can be registered again
      while two live registrations of one key are still refused by the database. With
      no entity the index cannot see two NULLs as equal, as the constraint could not:
      the service checks that case, as it already did. SQLite needs a table recreate
      to drop the constraint (batch). hourly_meters is not an FK target when it runs:
      the revisions table that references it is created after, and dropped before.

hourly_meter_revisions
----------------------
Append-only: one row per register, retire, correct or withdraw, with who
(`attribution.actor_fields`), when, why and every changed field before and after.
TENANT_DIRECT and exported. No ForeignKey on actor_user_id, by the same doctrine as every
other `*_actor_user_id`: the actor string is the evidence.

Back-fills NOTHING. A meter registered before this revision has no `registered`
revision, and its history says it is incomplete: who registered it was never recorded,
and any value written now would be a false record.

The downgrade drops the history, deletes withdrawn meters (the earlier schema cannot mark
one, and a withdrawn meter kept would return to the register and withhold totals it no
longer withheld; it could also break the restored unique constraint), restores the
constraint and drops the two columns.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '22339abf9505'
down_revision: str = 'b1e796ceaf56'
branch_labels = None
depends_on = None

_LIVE = "withdrawn_at IS NULL"


def upgrade() -> None:
    with op.batch_alter_table('hourly_meters') as batch:
        batch.add_column(sa.Column('withdrawn_at', sa.String(), nullable=True))
        batch.add_column(sa.Column('withdrawal_reason', sa.Text(), nullable=True))
        batch.drop_constraint('uq_hourly_meter_point', type_='unique')
    op.create_index('uq_hourly_meter_live_point', 'hourly_meters',
                    ['organisation_id', 'entity_id', 'metering_point'], unique=True,
                    sqlite_where=sa.text(_LIVE), postgresql_where=sa.text(_LIVE))
    op.create_table(
        'hourly_meter_revisions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('hourly_meter_id', sa.Integer(), nullable=False),
        sa.Column('action', sa.String(), nullable=False),
        sa.Column('changes', sa.Text(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('actor', sa.String(), nullable=False),
        sa.Column('actor_user_id', sa.Integer(), nullable=True),
        sa.Column('at', sa.String(), nullable=False),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id'], ),
        sa.ForeignKeyConstraint(['hourly_meter_id'], ['hourly_meters.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("action IN ('registered','retired','corrected','withdrawn')",
                           name='ck_hourly_meter_revision_action'),
    )
    op.create_index('ix_hourly_meter_revisions_organisation_id', 'hourly_meter_revisions',
                    ['organisation_id'])
    op.create_index('ix_hourly_meter_revisions_hourly_meter_id', 'hourly_meter_revisions',
                    ['hourly_meter_id'])


def downgrade() -> None:
    op.drop_index('ix_hourly_meter_revisions_hourly_meter_id',
                  table_name='hourly_meter_revisions')
    op.drop_index('ix_hourly_meter_revisions_organisation_id',
                  table_name='hourly_meter_revisions')
    op.drop_table('hourly_meter_revisions')
    op.drop_index('uq_hourly_meter_live_point', table_name='hourly_meters')
    op.execute("DELETE FROM hourly_meters WHERE withdrawn_at IS NOT NULL")
    with op.batch_alter_table('hourly_meters') as batch:
        batch.create_unique_constraint('uq_hourly_meter_point',
                                       ['organisation_id', 'entity_id', 'metering_point'])
        batch.drop_column('withdrawal_reason')
        batch.drop_column('withdrawn_at')

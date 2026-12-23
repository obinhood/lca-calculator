"""screening passes, a finding's disposition history, and the pass a run's statement used

Revision ID: 3f311891de35
Revises: c96455801a7e
Create Date: 2026-12-23 12:00:00.000000

screening_passes (new table)
    One row per POST /activities/screen: when it ran, the screening version, the
    materiality_pct and trivial_floor_pct it applied, how many activities it read, the
    highest activity id, and a sha256 over every activity column the screen reads
    (services/screening_pass.SCREENED_COLUMNS). The screen's thresholds were used for its
    own response only, and every other reader of the ledger, the frozen run statement
    among them, re-evaluated it at the 5% default (UNC-08). And nothing recorded that a
    screen had run at all, so a run never screened, or computed after its data changed,
    froze the same statement as a clean screen (UNC-09). Tenant data, classified
    TENANT_DIRECT and exported (services/lifecycle.py). Empty after the upgrade: which
    data an earlier screen read was never recorded, so no pass is invented for it.

activity_findings.disposition_history
    TEXT NULL. A JSON list of the dispositions a re-opening cleared, with when and why. A
    finding marked corrected that a later screen detects again now re-opens (UNC-05), and
    a returning superseded one re-opens as before; neither discards what it carried. NULL
    on every existing finding, whose earlier clearings were discarded and are unknown;
    "[]" on every finding created after this revision.

run_screening_statements: screening_pass_id, trivial_floor_pct, activities_screened,
screened_fingerprint, activities_at_freeze, fingerprint_at_freeze
    All NULL on every existing statement, which is scr-v1 and is read exactly as it was,
    so a filed run's evidence pack keeps its content hash. A statement frozen from scr-v2
    on names the pass its ledger was judged against (a plain id, not a foreign key: the
    statement copies what it needs and never depends on the live row) and the activity
    count and fingerprint of the data that pass screened and of the data the run was
    computed from.

The downgrade drops the table and the columns: the passes, every finding's history of
cleared dispositions, and which pass each scr-v2 statement was judged against are lost.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3f311891de35'
down_revision: Union[str, None] = 'c96455801a7e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_STATEMENT_COLUMNS = (
    ('screening_pass_id', sa.Integer()),
    ('trivial_floor_pct', sa.Float()),
    ('activities_screened', sa.Integer()),
    ('screened_fingerprint', sa.String()),
    ('activities_at_freeze', sa.Integer()),
    ('fingerprint_at_freeze', sa.String()),
)


def upgrade() -> None:
    op.create_table(
        'screening_passes',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('screened_at', sa.String(), nullable=False),
        sa.Column('screening_version', sa.String(), nullable=False),
        sa.Column('materiality_pct', sa.Float(), nullable=False),
        sa.Column('trivial_floor_pct', sa.Float(), nullable=False),
        sa.Column('activities_screened', sa.Integer(), nullable=False),
        sa.Column('max_activity_id', sa.Integer(), nullable=True),
        sa.Column('activities_fingerprint', sa.String(), nullable=False),
        sa.CheckConstraint('materiality_pct > 0 AND materiality_pct <= 100',
                           name='ck_screening_pass_materiality'),
        sa.CheckConstraint('trivial_floor_pct >= 0', name='ck_screening_pass_trivial'),
        sa.CheckConstraint('activities_screened >= 0', name='ck_screening_pass_count'),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_screening_passes_organisation_id', 'screening_passes',
                    ['organisation_id'])
    op.add_column('activity_findings',
                  sa.Column('disposition_history', sa.Text(), nullable=True))
    for name, type_ in _STATEMENT_COLUMNS:
        op.add_column('run_screening_statements', sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(_STATEMENT_COLUMNS):
        op.drop_column('run_screening_statements', name)
    op.drop_column('activity_findings', 'disposition_history')
    op.drop_index('ix_screening_passes_organisation_id', table_name='screening_passes')
    op.drop_table('screening_passes')

"""a tenant's own crosswalk table can be retired

Revision ID: a3e1c07f5b92
Revises: 5c7ed663d18f
Create Date: 2026-12-22 20:00:00.000000

An unpinned chart-of-accounts hop resolves against the organisation's NEWEST table for the
pair, and tables are add-only. So a version registered by mistake answered every unpinned
chain from then on, with no way to withdraw it short of registering yet another version
and re-adding every row of the right one.

crosswalks
----------
  retired_at, retired_actor, retired_actor_user_id, retirement_reason
                    when, by whom (`attribution.actor_fields`) and why a tenant table was
                    withdrawn from resolution. NULL = live, as every existing row is:
                    nothing is back-filled. No ForeignKey on the user id, by the same
                    doctrine as every other `*_actor_user_id`. Plain add_column: none of
                    the four is in an index or constraint.

THE DOWNGRADE DELETES DATA. The earlier schema cannot say a table is retired, so a retired
table kept would answer lookups again, and the newest of them every unpinned one. The
downgrade therefore deletes every retired tenant table and its rows first, then drops the
columns.
"""
from alembic import op
import sqlalchemy as sa


revision: str = 'a3e1c07f5b92'
down_revision: str = '5c7ed663d18f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('crosswalks', sa.Column('retired_at', sa.String(), nullable=True))
    op.add_column('crosswalks', sa.Column('retired_actor', sa.String(), nullable=True))
    op.add_column('crosswalks',
                  sa.Column('retired_actor_user_id', sa.Integer(), nullable=True))
    op.add_column('crosswalks', sa.Column('retirement_reason', sa.Text(), nullable=True))


def downgrade() -> None:
    # Kept, a retired table would answer lookups again. Its rows first (FK), then it.
    op.execute("DELETE FROM crosswalk_mappings WHERE crosswalk_id IN "
               "(SELECT id FROM crosswalks WHERE retired_at IS NOT NULL)")
    op.execute("DELETE FROM crosswalks WHERE retired_at IS NOT NULL")
    op.drop_column('crosswalks', 'retirement_reason')
    op.drop_column('crosswalks', 'retired_actor_user_id')
    op.drop_column('crosswalks', 'retired_actor')
    op.drop_column('crosswalks', 'retired_at')

"""run_entity_boundary: how much a run counted of an entity on days it was not inside

Revision ID: a4c7e92d5b18
Revises: f5c2e8a70b14
Create Date: 2026-12-29 13:00:00.000000

`off_days_count` is frozen for an entity inside the boundary for only part of a run's period:
how many of the activities and removals counted of it fall on other days, or state none.

Every row already stored is left NULL, which the app reads as "not asked", never as none: such
a run is refused as it was, and says to compute it again. Nothing is filled in, because an
activity's window can have changed since the run and the verdict is of the day it was computed.
"""
import sqlalchemy as sa
from alembic import op

revision: str = 'a4c7e92d5b18'
down_revision: str = 'f5c2e8a70b14'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("run_entity_boundary",
                  sa.Column("off_days_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("run_entity_boundary", "off_days_count")

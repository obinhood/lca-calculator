"""an activity entered by mistake can be voided

Revision ID: b7e2d94c1f60
Revises: 6a0c3e1d9b42
Create Date: 2026-12-28 12:00:00

A mistyped activity that a run had read could not be taken out of later runs: DELETE only
erases its text, and no route edits a quantity. POST /activities/{id}/void stamps it, as a
removal and a credit are stamped (6a0c3e1d9b42), and no run counts it from then on.

activities
    voided_at, void_reason, voided_actor, voided_actor_user_id
                               When, why and who. NULL on every existing row: none has
                               been voided, so every run reads the set it read before.

The columns are added in place: activities is referenced by runs' line items, findings and
the mapping journal, so the table is never copied.

DOWNGRADE drops them. The older code has no void, so a voided row counts again in the next
run; each is logged. Nothing is deleted.
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b7e2d94c1f60'
down_revision: Union[str, None] = '6a0c3e1d9b42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    op.add_column("activities", sa.Column("voided_at", sa.String(), nullable=True))
    op.add_column("activities", sa.Column("void_reason", sa.Text(), nullable=True))
    op.add_column("activities", sa.Column("voided_actor", sa.String(), nullable=True))
    op.add_column("activities", sa.Column("voided_actor_user_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    again = [r[0] for r in op.get_bind().execute(sa.text(
        "SELECT id FROM activities WHERE voided_at IS NOT NULL ORDER BY id"))]
    if again:
        log.warning("activities: %d voided row(s) count again under the older schema, which "
                    "has no void (ids %s)", len(again), ", ".join(map(str, again)))
    for name in ("voided_actor_user_id", "voided_actor", "void_reason", "voided_at"):
        op.drop_column("activities", name)

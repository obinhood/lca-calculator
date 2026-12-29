"""a reporting entity can be corrected, and every correction is kept

Revision ID: c4d91e7a3b52
Revises: b7e2d94c1f60
Create Date: 2026-12-29 00:30:00

An entity's ownership share or control judgement, once declared, could not be changed: a
second POST /entities under its name is a 409. POST /entities/{id}/correct changes it.

reporting_entity_corrections
    Append-only: who corrected the entity, when, why, and each changed column's value
    before and after. TENANT_DIRECT and exported.
reporting_entities.declared_at
    When the facts were last corrected. NULL on every existing row: none has been, so they
    were asserted at created_at.
run_entity_boundary.declared_at
    The same, frozen onto the run. NULL on every existing row, which reads the entity's
    created_at as it did.

DOWNGRADE drops all three. A corrected entity keeps its corrected facts, and what it stated
before is lost with the table; how many corrections go is logged.
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c4d91e7a3b52'
down_revision: Union[str, None] = 'b7e2d94c1f60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

TABLE = "reporting_entity_corrections"
INDEXED = ("organisation_id", "entity_id")


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organisation_id", sa.Integer(), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("changes", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), nullable=True),
        sa.Column("at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["organisation_id"], ["organisations.id"]),
        sa.ForeignKeyConstraint(["entity_id"], ["reporting_entities.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in INDEXED:
        op.create_index(f"ix_{TABLE}_{column}", TABLE, [column])
    for table in ("reporting_entities", "run_entity_boundary"):
        op.add_column(table, sa.Column("declared_at", sa.String(), nullable=True))


def downgrade() -> None:
    lost = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {TABLE}")).scalar()
    if lost:
        log.warning("%s: %d correction(s) are dropped; the entities keep their corrected "
                    "facts, and what they stated before is no longer recorded", TABLE, lost)
    for table in ("run_entity_boundary", "reporting_entities"):
        op.drop_column(table, "declared_at")
    for column in reversed(INDEXED):
        op.drop_index(f"ix_{TABLE}_{column}", table_name=TABLE)
    op.drop_table(TABLE)

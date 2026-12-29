"""a reporting entity declared by mistake can be withdrawn

Revision ID: d8f3a1b6c927
Revises: c4d91e7a3b52
Create Date: 2026-12-29 09:00:00

An entity declared by mistake could be corrected and never removed: it was in the boundary
of every later run, and its name could not be declared again. POST /entities/{id}/withdraw
withdraws it.

reporting_entities.withdrawn_at, withdrawn_actor, withdrawn_actor_user_id, withdrawn_reason
    When, who and why. NULL on every existing row: none has been.
uq_entity_org_name (organisation_id, name) becomes the partial unique index
uq_entity_live_org_name, over the entities not withdrawn. Names are compared as they were,
letter for letter.

SQLite cannot drop a constraint from a table, so the table is rebuilt
(migrations/sqlite_rebuild.py); every row, CHECK and foreign key is kept.

DOWNGRADE drops the columns and restores the constraint. The older code has no withdrawal, so
a withdrawn entity is in the boundary again: how many, and which, is logged. It refuses to
run while two entities of an organisation share a name, naming them.
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from migrations.sqlite_rebuild import rebuild

# revision identifiers, used by Alembic.
revision: str = 'd8f3a1b6c927'
down_revision: Union[str, None] = 'c4d91e7a3b52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

TABLE = "reporting_entities"
INDEX, CONSTRAINT = "uq_entity_live_org_name", "uq_entity_org_name"
COLUMNS = (("withdrawn_at", sa.String()), ("withdrawn_actor", sa.String()),
           ("withdrawn_actor_user_id", sa.Integer()), ("withdrawn_reason", sa.Text()))
UNIQUE_SQL = f", \n\tCONSTRAINT {CONSTRAINT} UNIQUE (organisation_id, name)"
ORGANISATION_SQL = "FOREIGN KEY(organisation_id) REFERENCES organisations (id)"
_LISTED = 50


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        rebuild(bind, TABLE, (UNIQUE_SQL, ""))
    else:
        op.drop_constraint(CONSTRAINT, TABLE, type_="unique")
    for name, kind in COLUMNS:
        op.add_column(TABLE, sa.Column(name, kind, nullable=True))
    op.create_index(INDEX, TABLE, ["organisation_id", "name"], unique=True,
                    sqlite_where=sa.text("withdrawn_at IS NULL"),
                    postgresql_where=sa.text("withdrawn_at IS NULL"))


def downgrade() -> None:
    bind = op.get_bind()
    clash = bind.execute(sa.text(
        f"SELECT a.id, b.id, a.name FROM {TABLE} a JOIN {TABLE} b ON "
        "a.organisation_id = b.organisation_id AND a.name = b.name AND a.id < b.id "
        "ORDER BY a.id, b.id")).all()
    if clash:
        raise RuntimeError(
            f"cannot restore {CONSTRAINT}: these reporting entities share a name within one "
            "organisation, which this revision allows once all but one are withdrawn: "
            + "; ".join(f"ids {a} and {b} ({name!r})" for a, b, name in clash[:_LISTED])
            + (f"; and {len(clash) - _LISTED} more" if len(clash) > _LISTED else "")
            + ". Nothing was changed. Correct the name of the one still in the boundary "
              "(POST /entities/{id}/correct), or rename a withdrawn one in the database")
    back = [r[0] for r in bind.execute(sa.text(
        f"SELECT id FROM {TABLE} WHERE withdrawn_at IS NOT NULL ORDER BY id"))]
    if back:
        log.warning("%s: %d withdrawn entit(ies) are in the boundary of every new run again "
                    "under the older schema, which has no withdrawal; who withdrew each, when "
                    "and why is lost: ids %s%s", TABLE, len(back),
                    ", ".join(str(i) for i in back[:_LISTED]),
                    "" if len(back) <= _LISTED else f" and {len(back) - _LISTED} more")
    if bind.dialect.name == "sqlite":
        rebuild(bind, TABLE, (ORGANISATION_SQL, ORGANISATION_SQL + UNIQUE_SQL))
    else:
        op.create_unique_constraint(CONSTRAINT, TABLE, ["organisation_id", "name"])
    op.drop_index(INDEX, table_name=TABLE)
    for name, _ in reversed(COLUMNS):
        op.drop_column(TABLE, name)

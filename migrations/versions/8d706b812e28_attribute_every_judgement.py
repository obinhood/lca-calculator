"""every human judgement: record WHO made it

Revision ID: 8d706b812e28
Revises: 8a76d4cc5efc
Create Date: 2026-12-01 12:00:00.000000

d3e4f5a6b7c8 recorded the authenticated principal on the mapping journal, and the
evidence pack measured ISSA 5000's "who made each judgement" from that one table. The
platform holds five other records of a human judgement and none of them named anybody:

  * activity_findings          a misstatement disposition (corrected / accepted
                               uncorrected) — ISSA 5000 para 161's ledger;
  * scope3_category_declarations  a Scope 3 screen, including every exclusion. Its
                               `declared_by` is FREE TEXT any credential can fill with
                               any name, so it was never attribution;
  * organisations              the stated consolidation approach and its reason;
  * reporting_entities         the ownership and control assertions that decide whether
                               an entity is consolidated at 100% or 0%;
  * assurance_findings         the tenant's resolution of an assuror's finding, which
                               also had no timestamp;
  * assurance_engagements      the opinion itself — entered by a TENANT credential,
                               because the assuror only ever holds a read-only token.

NULL IS AN ANSWER, NOT A MISSING VALUE. Every row already in these tables was written
before the platform captured who made it. Those keep NULL and this migration back-fills
NOTHING: any default would assert of a filed run that somebody made a judgement when
nobody can know who. `declared_by` is in particular NOT copied into `declared_actor` —
that would launder a typed name into an authenticated one.

WHY NO FOREIGN KEY ON THE *_user_id COLUMNS. mapping_audit_events has one; these do not,
by the same doctrine as activities.entity_id. SQLite can only attach a constraint by
recreating the table, and three of these tables are FK TARGETS (organisations,
assurance_engagements) or carry CHECK constraints a batch recreate would have to
reproduce — on the tenant table itself. An FK also could not enforce the check that
matters, that the user belongs to the same tenant. `*_actor` is the evidence and stays
readable after the user row is gone; the id is a reporting convenience.

Purely additive: fourteen nullable columns, no server_default, no data change.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '8d706b812e28'
down_revision: str = '8a76d4cc5efc'
branch_labels = None
depends_on = None


# (table, [(column, type)]) — the order is the order they are added, and reversed on the
# way down.
_COLUMNS = (
    ("activity_findings", (("disposition_actor", sa.String()),
                           ("disposition_actor_user_id", sa.Integer()))),
    ("scope3_category_declarations", (("declared_actor", sa.String()),
                                      ("declared_actor_user_id", sa.Integer()))),
    ("organisations", (("consolidation_approach_actor", sa.String()),
                       ("consolidation_approach_actor_user_id", sa.Integer()),
                       ("consolidation_approach_decided_at", sa.String()))),
    ("reporting_entities", (("declared_actor", sa.String()),
                            ("declared_actor_user_id", sa.Integer()))),
    ("assurance_findings", (("resolved_actor", sa.String()),
                            ("resolved_actor_user_id", sa.Integer()),
                            ("resolved_at", sa.String()))),
    ("assurance_engagements", (("concluded_actor", sa.String()),
                               ("concluded_actor_user_id", sa.Integer()))),
)


def upgrade() -> None:
    # Plain ADD COLUMN only — never batch_alter_table: organisations and
    # assurance_engagements are FK targets (see b7c1d9e2f3a4 / c8d2e4f6a1b3 for why that
    # matters under PRAGMA foreign_keys=ON). Nullable with NO server_default, on purpose.
    for table, cols in _COLUMNS:
        for name, type_ in cols:
            op.add_column(table, sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for table, cols in reversed(_COLUMNS):
        for name, _type in reversed(cols):
            op.drop_column(table, name)

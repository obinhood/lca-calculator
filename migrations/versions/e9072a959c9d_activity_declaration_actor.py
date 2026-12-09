"""an activity's declarations: record WHO made each

Revision ID: e9072a959c9d
Revises: f4131847f67d
Create Date: 2026-12-09 20:00:00.000000

8d706b812e28 recorded the authenticated principal on every human judgement but one kind:
the declarations a preparer makes on an activity. Its declared scope, GHGP category and
entity, its consumption window, its screening series and its classification chain are
each written in bulk by an /activities/* endpoint and recorded nobody, so the evidence
pack kept the reviewer-identity gap open for any run that carried one, whoever made it.

Three nullable columns per declaration, the shape organisations.consolidation_approach_*
already has: `<decl>_actor` (Principal.actor), `<decl>_actor_user_id` (set only for a
named user) and `<decl>_declared_at`.

NULL IS AN ANSWER, NOT A MISSING VALUE. Every declaration already on a row was made
before the platform captured who made it, so this migration back-fills NOTHING: a default
would assert of a filed run that somebody made a judgement when nobody can know who. A
run counts such a declaration as "no actor recorded".

No foreign key on the *_user_id columns, by the doctrine 8d706b812e28 states: `activities`
is an FK target (emission_line_items references it), so a constraint would mean
recreating the table under PRAGMA foreign_keys=ON, and an FK could not enforce the check
that matters, that the user belongs to the same tenant.

Purely additive: eighteen nullable columns, no server_default, no data change. Not in
activities_fingerprint, so no existing run turns stale.
"""
from alembic import op
import sqlalchemy as sa


revision: str = 'e9072a959c9d'
down_revision: str = 'f4131847f67d'
branch_labels = None
depends_on = None


# The declarations, in the order their columns are added (reversed on the way down).
_DECLARATIONS = ("scope", "ghgp_category", "entity", "coverage_window", "series_key",
                 "crosswalk_chain")


def _columns():
    for decl in _DECLARATIONS:
        yield f"{decl}_actor", sa.String()
        yield f"{decl}_actor_user_id", sa.Integer()
        yield f"{decl}_declared_at", sa.String()


def upgrade() -> None:
    # Plain ADD COLUMN only — never batch_alter_table: `activities` is an FK target (see
    # e5b3c8d1f2a7). Nullable with NO server_default, on purpose.
    for name, type_ in _columns():
        op.add_column("activities", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _type in reversed(list(_columns())):
        op.drop_column("activities", name)

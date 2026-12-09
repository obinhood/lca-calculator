"""assurance engagements: record who granted the assuror's token

Revision ID: 834f66d3b500
Revises: 41e341834fa2
Create Date: 2026-12-09 23:00:00.000000

`POST /assurance/engagements/{id}/grant_access` issues a credential to a party outside the
tenant, and recorded only when (`access_granted_at`). Its revocation (41e341834fa2)
records who ended the token, so the file named who cut an assuror off but never who let
them in, though the grant is the more consequential act.

`grant_access` now records its principal here, through `actor_fields` like every other
judgement:

  assurance_engagements.access_granted_actor          who: `Principal.actor`
  assurance_engagements.access_granted_actor_user_id  the named user's id, if any

A re-grant replaces both, as it replaces `access_granted_at`; a revocation keeps them as
the record of the grant it ended. `services.assurance.assuror_access` serves them as
`granted_by`.

Purely additive and back-fills NOTHING: who granted a token before this revision was
never recorded, and any value written now would be a false record. Such a grant reads as
`granted_by: null` with `granted_by_unknown_reason`, never as nobody. Plain ADD COLUMN,
never batch_alter_table: assurance_engagements is an FK target (see 8d706b812e28). No
ForeignKey on the user id, by the same doctrine as every other `*_actor_user_id`.

The downgrade drops the two columns. Tokens are untouched either way: who granted one
does not decide whether it reads.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '834f66d3b500'
down_revision: str = '41e341834fa2'
branch_labels = None
depends_on = None


_COLUMNS = (
    ("access_granted_actor", sa.String()),
    ("access_granted_actor_user_id", sa.Integer()),
)


def upgrade() -> None:
    for name, type_ in _COLUMNS:
        op.add_column("assurance_engagements", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _type in reversed(_COLUMNS):
        op.drop_column("assurance_engagements", name)

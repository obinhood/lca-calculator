"""assurance engagements: the assuror's token can be revoked without minting another

Revision ID: 41e341834fa2
Revises: e9072a959c9d
Create Date: 2026-12-09 22:00:00.000000

Before this, the assuror's engagement token ended in only two ways: at its expiry
(f5753cfb5075), up to 60 days past conclusion, or when `grant_access` overwrote the hash,
which ISSUES A NEW LIVE TOKEN. A tenant whose assuror's token leaked, or whose engagement
ended early, had to mint a credential it did not want or wait.

`POST /assurance/engagements/{id}/revoke_access` clears `access_token_hash` and records
the revocation here:

  assurance_engagements.access_revoked_at             when (ISO-8601 UTC)
  assurance_engagements.access_revoked_actor          who: `Principal.actor`
  assurance_engagements.access_revoked_actor_user_id  the named user's id, if any

`services.assurance.assuror_access` reads `access_revoked_at` FIRST, so a revoked token
is reported as revoked, never as "never granted" (its hash is gone) or as expired. A
re-grant clears all three.

Purely additive and back-fills NOTHING: no token was ever revoked before this revision
(a re-grant replaced a token; it did not record a revocation, and inventing one now would
be a false record). Plain ADD COLUMN, never batch_alter_table: assurance_engagements is an
FK target (see 8d706b812e28). No ForeignKey on the user id, by the same doctrine as every
other `*_actor_user_id`.

The downgrade drops the three columns. A revoked row then has no hash and no revocation
record, which the code before this revision reads as "never granted": the token stays
dead, it is just no longer explained.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '41e341834fa2'
down_revision: str = 'e9072a959c9d'
branch_labels = None
depends_on = None


_COLUMNS = (
    ("access_revoked_at", sa.String()),
    ("access_revoked_actor", sa.String()),
    ("access_revoked_actor_user_id", sa.Integer()),
)


def upgrade() -> None:
    for name, type_ in _COLUMNS:
        op.add_column("assurance_engagements", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _type in reversed(_COLUMNS):
        op.drop_column("assurance_engagements", name)

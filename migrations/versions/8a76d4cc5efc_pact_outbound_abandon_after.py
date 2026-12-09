"""PACT outbound: abandon an event 72 hours after it was triggered

Revision ID: 8a76d4cc5efc
Revises: 033fba1fdf2d
Create Date: 2026-12-01 19:00:00.000000

Section 5.8 of the PACT v3 Technical Specifications says a data owner SHOULD abandon an
event 72 hours after it was triggered. 033fba1fdf2d's retry schedule ends inside 72 hours,
but nothing enforced the limit: a worker that was down for four days answered a request
its partner had long since given up on.

`abandon_after` is the instant past which the worker dead-letters the row instead of
sending it — acceptance + 72 h, re-armed to now + 72 h by a requeue or by the partner
resending the request.

NOTHING IS BACK-FILLED. A row written before this column has NULL, and the worker falls
back to `created_at` + 72 h for it — never to "no limit", and never to a deadline invented
here in SQL (string date arithmetic differs between SQLite and PostgreSQL).

A plain add_column, deliberately not batch mode: `pact_outbound_events` is an FK target of
`pact_delivery_attempts`, and a batch rebuild under PRAGMA foreign_keys=ON drops the parent
table (same note as b7c1d9e2f3a4 and c8d2e4f6a1b3). For the same reason "abandoned" is
recorded as status `dead` with `last_error_class = 'abandoned_after_72h'` rather than as a
new status, which would have meant rebuilding the status CHECK constraint.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '8a76d4cc5efc'
down_revision: str = '033fba1fdf2d'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('pact_outbound_events',
                  sa.Column('abandon_after', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('pact_outbound_events', 'abandon_after')

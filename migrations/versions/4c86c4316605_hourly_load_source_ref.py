"""hourly loads: record which source supplied each hour

Revision ID: 4c86c4316605
Revises: 0d19652e0a60
Create Date: 2026-12-01 20:00:00.000000

A Green Button import names a meter after its UsagePoint's href when the caller does
not, and two utilities that number usage points from 1 can produce the same name. An
hour must not be replaced by, or interleaved with, a different meter's hours under that
name — and a meter already stored must not be stored again under a second name. Both
decisions need to know which source supplied each stored hour: `source_ref` is the
JSON [host, path, atom id] of that UsagePoint, normalised so that one meter has one
identity.

A SEPARATE REVISION, NOT AN EDIT OF 0d19652e0a60
------------------------------------------------
This column first shipped as an in-place edit of 0d19652e0a60. A database that had
already run that revision would never have received it: alembic sees the revision id
as applied and `upgrade head` does nothing. So 0d19652e0a60 is exactly as first
published, and the column arrives here.

NULL means the source has no identity: a CSV row, or a row written before this column
existed. Nothing is back-filled — no row written before can be attributed to a usage
point after the fact — and the importer treats a NULL-identity hour as a different
source, so it is refused rather than replaced unless the caller names the meter.

Additive, nullable, no server default; the downgrade drops the column.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '4c86c4316605'
down_revision: str = '0d19652e0a60'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('hourly_loads', sa.Column('source_ref', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('hourly_loads', 'source_ref')

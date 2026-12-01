"""hourly loads: record the source, its identity, and the utility-estimated share

Revision ID: 0d19652e0a60
Revises: d3e4f5a6b7c8
Create Date: 2026-12-01 12:00:00.000000

Hourly load can now arrive as a Green Button (NAESB REQ.21 ESPI) interval file as well
as a CSV. Green Button readings carry a ReadingQuality, and a utility marks some of them
ESTIMATED. Those are imported — they are what the customer is billed on — but they are
not meter readings, and once summed into an hour nothing would distinguish them. So the
estimated part of each hour is stored, and the matching report states its share.

`source_ref` identifies WHICH source supplied an hour within its format — for Green
Button, the UsagePoint's host-qualified href and atom id. A Green Button import names
its meter after that href when the caller does not, and two utilities that both number
their usage points from 1 produce the same host-relative name; without the source
identity the second file would silently replace the first meter's load. With it, an
hour is replaced only by the same source (a re-import) or when the caller names the
meter explicitly.

NULL IS AN ANSWER, NOT A GAP TO FILL
------------------------------------
`estimated_kwh` IS NULL means the source had no way to say (a CSV carries no quality
flag). 0.0 means the source could have flagged estimation and flagged none. Back-filling
either value onto existing rows would assert something nobody knows, so nothing is
back-filled: every existing row keeps NULL in all three columns, NULL `source_format`
means "written before provenance was recorded", and NULL `source_ref` means the source
has no identity — which no derived-name import will ever treat as its own.

Additive, nullable, no server default; the downgrade drops all three columns.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '0d19652e0a60'
down_revision: str = 'd3e4f5a6b7c8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('hourly_loads', sa.Column('source_format', sa.String(), nullable=True))
    op.add_column('hourly_loads', sa.Column('source_ref', sa.String(), nullable=True))
    op.add_column('hourly_loads', sa.Column('estimated_kwh', sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column('hourly_loads', 'estimated_kwh')
    op.drop_column('hourly_loads', 'source_ref')
    op.drop_column('hourly_loads', 'source_format')

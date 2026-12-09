"""PACT: record which partner has been handed which published footprint, and tell it once

Revision ID: f4131847f67d
Revises: f5753cfb5075
Create Date: 2026-12-09 18:00:00.000000

PACT v3 section 5.8.4 sends a PublishedEvent "to relevant data recipients" when a
footprint is published or updated, and section 6.2.2 sends it to a recipient the data
owner has already sent a PCF to. Nothing recorded who that was: `GET /3/footprints`
served every footprint to every partner and logged no per-partner read, so the host could
not send a PublishedEvent without silently missing every partner that pulled
synchronously.

pact_footprint_holdings
-----------------------
One row per (partner credential, pfId) handed over — by the list, the by-id read, or a
queued RequestFulfilledEvent — with when and by which path it was first handed over.
UNIQUE (pact_client_id, pf_id) is what an insert-or-ignore resolves against, so repeated
and concurrent reads cannot make a second row. Indexed on (organisation_id, pf_id) for the
lookup a supersession does. TENANT_DIRECT, exported, and admin-only (access state).

pact_outbound_events.published_pf_id
------------------------------------
The one footprint a PublishedEvent announces; NULL for a request's answer. UNIQUE with
pact_client_id, so a partner has one notice of each current footprint although the import
and the read each look again after their commits; a notice that died is revived on that
row rather than duplicated (services/pact_holdings.py).

Additive: one new table, one new nullable column and its unique index; nothing back-filled.
Footprints served before this revision have no record, so their holders are not notified
when they are superseded; the table fills as partners read.

A NEW revision id. An earlier draft of this change shipped as 956fdeed261e revising
431092e0db2e; a database that ran it is not silently treated as up to date by this one —
`alembic upgrade` stops on the unknown revision. Downgrade it with the earlier
draft's code (`alembic downgrade -1`), then upgrade with this.
"""
from alembic import op
import sqlalchemy as sa


revision: str = 'f4131847f67d'
down_revision: str = 'f5753cfb5075'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'pact_footprint_holdings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('pact_client_id', sa.Integer(), nullable=False),
        sa.Column('pf_id', sa.String(), nullable=False),
        sa.Column('first_served_at', sa.String(), nullable=False),
        sa.Column('first_served_via', sa.String(), nullable=False),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id'], ),
        sa.ForeignKeyConstraint(['pact_client_id'], ['pact_clients.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('pact_client_id', 'pf_id', name='uq_pact_holding_client_pf'),
        sa.CheckConstraint("first_served_via IN ('list','get','request')",
                           name='ck_pact_holding_via'),
    )
    op.create_index('ix_pact_holding_org_pf', 'pact_footprint_holdings',
                    ['organisation_id', 'pf_id'], unique=False)
    op.add_column('pact_outbound_events',
                  sa.Column('published_pf_id', sa.String(), nullable=True))
    op.create_index('uq_pact_outbound_published', 'pact_outbound_events',
                    ['pact_client_id', 'published_pf_id'], unique=True)


def downgrade() -> None:
    op.drop_index('uq_pact_outbound_published', table_name='pact_outbound_events')
    with op.batch_alter_table('pact_outbound_events') as batch:
        batch.drop_column('published_pf_id')
    op.drop_index('ix_pact_holding_org_pf', table_name='pact_footprint_holdings')
    op.drop_table('pact_footprint_holdings')

"""PACT: record which partner has been handed which published footprint

Revision ID: 956fdeed261e
Revises: 431092e0db2e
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

Purely additive: one new table, nothing altered, nothing back-filled. Footprints served
before this revision have no record, so their holders are not notified when they are
superseded; the table fills as partners read.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '956fdeed261e'
down_revision: str = '431092e0db2e'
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


def downgrade() -> None:
    op.drop_index('ix_pact_holding_org_pf', table_name='pact_footprint_holdings')
    op.drop_table('pact_footprint_holdings')

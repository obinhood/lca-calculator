"""PACT outbound: recipient endpoints, a transactional outbox, and its delivery log

Revision ID: 033fba1fdf2d
Revises: 4c86c4316605
Create Date: 2026-12-01 10:00:00.000000

`POST /3/events` answered a RequestCreatedEvent synchronously, with a body describing the
callback it WOULD send, and sent nothing: there was no outbound HTTP client anywhere on a
request path. The v3 contract is the opposite — 200 with an empty body, then exactly one
RequestFulfilledEvent or RequestRejectedEvent delivered, asynchronously, to the requester's
own events endpoint, retried when that endpoint is unavailable. Three tables make that
possible.

pact_recipient_endpoints
------------------------
Where, and as whom, to deliver to one partner: the partner's events URL, its token URL, and
the client id and secret IT issued to this tenant. The secret has to be presented, so it
cannot be hashed like every credential this platform issues; it is ENCRYPTED under a key
from the environment, and the column name is in `lifecycle.NEVER_SERIALISE`. The table is
TENANT_DIRECT and EXPORT_EXCLUDED whole, for the reason `api_tokens` is.

pact_outbound_events
--------------------
The outbox. One row per event per recipient, written in the same transaction as the
decision that causes it, holding the exact CloudEvent to be POSTed with a stable `id` so a
redelivery is a duplicate the receiver can discard. Two uniqueness rules: an event is sent
to a recipient once, and a request (pact_client_id, request_event_id) is answered once.
TENANT_DIRECT, exported.

pact_delivery_attempts
----------------------
Every attempt, append-only: stage, outcome, status code, error class. Composed text only —
no response body, header or credential is ever stored. TENANT_VIA its outbox row, exported.

Purely additive: three new tables, nothing altered, nothing back-filled. The downgrade drops
them children-first.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '033fba1fdf2d'
down_revision: str = '4c86c4316605'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'pact_recipient_endpoints',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('pact_client_id', sa.Integer(), nullable=False),
        sa.Column('events_url', sa.String(), nullable=False),
        sa.Column('token_url', sa.String(), nullable=False),
        sa.Column('recipient_client_id', sa.String(), nullable=False),
        # Ciphertext only. The key lives in the environment, never in this database.
        sa.Column('client_secret_ciphertext', sa.Text(), nullable=False),
        sa.Column('created_at', sa.String(), nullable=True),
        sa.Column('updated_at', sa.String(), nullable=True),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id'], ),
        sa.ForeignKeyConstraint(['pact_client_id'], ['pact_clients.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('pact_client_id', name='uq_pact_recipient_client'),
    )
    op.create_index(op.f('ix_pact_recipient_endpoints_organisation_id'),
                    'pact_recipient_endpoints', ['organisation_id'], unique=False)

    op.create_table(
        'pact_outbound_events',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('pact_client_id', sa.Integer(), nullable=False),
        sa.Column('event_id', sa.String(), nullable=False),
        sa.Column('event_type', sa.String(), nullable=False),
        sa.Column('request_event_id', sa.String(), nullable=True),
        sa.Column('payload', sa.Text(), nullable=False),
        sa.Column('status', sa.String(), nullable=False, server_default='pending'),
        sa.Column('attempt_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('next_attempt_at', sa.String(), nullable=True),
        sa.Column('last_attempt_at', sa.String(), nullable=True),
        sa.Column('last_status_code', sa.Integer(), nullable=True),
        sa.Column('last_error_class', sa.String(), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.String(), nullable=False),
        sa.Column('delivered_at', sa.String(), nullable=True),
        sa.Column('closed_at', sa.String(), nullable=True),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id'], ),
        sa.ForeignKeyConstraint(['pact_client_id'], ['pact_clients.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('event_id', 'pact_client_id',
                            name='uq_pact_outbound_event_recipient'),
        sa.UniqueConstraint('pact_client_id', 'request_event_id',
                            name='uq_pact_outbound_request_answer'),
        sa.CheckConstraint(
            "status IN ('pending','delivered','failed','dead','undeliverable')",
            name='ck_pact_outbound_status'),
        sa.CheckConstraint('attempt_count >= 0',
                           name='ck_pact_outbound_attempts_nonneg'),
    )
    op.create_index(op.f('ix_pact_outbound_events_organisation_id'),
                    'pact_outbound_events', ['organisation_id'], unique=False)
    op.create_index('ix_pact_outbound_due', 'pact_outbound_events',
                    ['status', 'next_attempt_at'], unique=False)

    op.create_table(
        'pact_delivery_attempts',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('outbound_event_id', sa.Integer(), nullable=False),
        sa.Column('attempt_no', sa.Integer(), nullable=False),
        sa.Column('attempted_at', sa.String(), nullable=False),
        sa.Column('stage', sa.String(), nullable=False),
        sa.Column('outcome', sa.String(), nullable=False),
        sa.Column('status_code', sa.Integer(), nullable=True),
        sa.Column('error_class', sa.String(), nullable=True),
        sa.Column('detail', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['outbound_event_id'], ['pact_outbound_events.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("stage IN ('preflight','token','event')",
                           name='ck_pact_attempt_stage'),
        sa.CheckConstraint(
            "outcome IN ('delivered','retry','permanent','configuration')",
            name='ck_pact_attempt_outcome'),
    )
    op.create_index(op.f('ix_pact_delivery_attempts_outbound_event_id'),
                    'pact_delivery_attempts', ['outbound_event_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_pact_delivery_attempts_outbound_event_id'),
                  table_name='pact_delivery_attempts')
    op.drop_table('pact_delivery_attempts')
    op.drop_index('ix_pact_outbound_due', table_name='pact_outbound_events')
    op.drop_index(op.f('ix_pact_outbound_events_organisation_id'),
                  table_name='pact_outbound_events')
    op.drop_table('pact_outbound_events')
    op.drop_index(op.f('ix_pact_recipient_endpoints_organisation_id'),
                  table_name='pact_recipient_endpoints')
    op.drop_table('pact_recipient_endpoints')

"""PACT: which delivery configuration an attempt used, and one factor per held footprint

Revision ID: c96455801a7e
Revises: a3e1c07f5b92
Create Date: 2026-12-23 09:00:00.000000

pact_recipient_endpoints.config_version
    INTEGER NOT NULL DEFAULT 1. Bumped by every PUT /pact/clients/{client_id}/recipient,
    in SQL (config_version + 1), so two PUTs never share a version however close together.
    Every existing endpoint starts at 1. It replaces `updated_at` — whole seconds, so two
    PUTs in one second share it — as what tells one configuration from the next. The
    delivery worker cached a bearer token per (endpoint, updated_at) and so sent the token
    the OLD token endpoint issued to a NEW events_url PUT in the same second (pact-4); and
    revival compared updated_at with when the failing attempt ENDED, so a fix made while
    the attempt was in flight, or in the same second it closed, never released the row
    (pact-7).

pact_outbound_events.endpoint_version
    INTEGER NULL. The config_version the row's last recorded attempt read, 0 when it found
    no endpoint configured. An `undeliverable` row is revived once the endpoint's
    config_version differs. NULL on every existing row: which configuration their
    attempts used was never recorded, and a guess would either revive rows to fail again
    or strand rows a fix has released. They keep the rule they were written under,
    `updated_at > closed_at`.

uq_factor_pact_footprint
    UNIQUE (organisation_id, source, version) WHERE source = 'PACT' on emission_factors:
    one factor per (organisation, received footprint), the pf_id being the version.
    pact_factor.materialise looked for the factor and then inserted one, so two calls
    that both looked first minted two (pact-8). Partial, because other sources reuse a
    version across many rows by design. A NULL organisation_id is distinct in a unique
    index on SQLite and Postgres alike, and materialise always sets one.

STORED DUPLICATES ARE NOT MERGED: THE UPGRADE STOPS, HAVING CHANGED NOTHING
    A database already holding two PACT factors for one (organisation, pf_id) cannot build
    the index, and this migration cannot safely choose which to remove. Either may be
    bound (activities.factor_id, lca_items.factor_id, a reviewer's decision that
    mapping_audit_events records), and every calculation run names the factor each of its
    lines used in emission_line_items.details — a frozen record that must neither be
    rewritten nor left naming a deleted row. Re-pointing the bindings would rewrite
    reviewer decisions with no reviewer; relabelling a duplicate's `source` would take it
    out of every check that recognises a PACT factor. So the upgrade looks first, before
    any change, and stops with an error naming each (organisation, pf_id) and its factor
    ids. Resolve each by hand, then run it again. A fresh database (the hosted demo's, on
    every deploy) has none.

The downgrade drops the index and both columns: which configuration each attempt used is
lost, and rows are judged by `updated_at` against `closed_at` again.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c96455801a7e'
down_revision: Union[str, None] = 'a3e1c07f5b92'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "uq_factor_pact_footprint"
_PACT = "source = 'PACT'"

# Every (organisation, pf_id) holding more than one PACT factor, as the index would see
# them: rows with a NULL organisation or version never collide in a unique index.
_DUPLICATES = sa.text(
    "SELECT f.organisation_id, f.version, f.id FROM emission_factors f JOIN ("
    "  SELECT organisation_id, version FROM emission_factors "
    f"  WHERE {_PACT} AND organisation_id IS NOT NULL AND version IS NOT NULL "
    "  GROUP BY organisation_id, version HAVING COUNT(*) > 1) d "
    "ON d.organisation_id = f.organisation_id AND d.version = f.version "
    f"WHERE f.{_PACT} "
    "ORDER BY f.organisation_id, f.version, f.id")


def _refuse_duplicates(bind) -> None:
    groups = {}
    for organisation_id, version, factor_id in bind.execute(_DUPLICATES):
        groups.setdefault((organisation_id, version), []).append(factor_id)
    if not groups:
        return
    named = "; ".join(
        f"organisation {org}, pf_id {pf!r}: factor ids {', '.join(map(str, ids))}"
        for (org, pf), ids in groups.items())
    raise RuntimeError(
        f"emission_factors holds more than one PACT factor for {len(groups)} "
        f"(organisation, pf_id) pair(s), so the unique index {INDEX} cannot be built: "
        f"{named}. Nothing was changed. Leave one PACT factor per pair and run the "
        f"upgrade again; the others may be bound to activities or LCA items and named by "
        f"mapping_audit_events and by calculation runs' frozen lines "
        f"(emission_line_items.details), so decide by hand. See migration {revision}.")


def upgrade() -> None:
    # First, before any change: SQLite DDL is not transactional here, so a refusal after
    # the columns were added would leave them behind under the old revision.
    _refuse_duplicates(op.get_bind())
    op.add_column('pact_recipient_endpoints',
                  sa.Column('config_version', sa.Integer(), nullable=False,
                            server_default=sa.text('1')))
    op.add_column('pact_outbound_events',
                  sa.Column('endpoint_version', sa.Integer(), nullable=True))
    op.create_index(INDEX, 'emission_factors', ['organisation_id', 'source', 'version'],
                    unique=True, sqlite_where=sa.text(_PACT),
                    postgresql_where=sa.text(_PACT))


def downgrade() -> None:
    op.drop_index(INDEX, table_name='emission_factors')
    op.drop_column('pact_outbound_events', 'endpoint_version')
    op.drop_column('pact_recipient_endpoints', 'config_version')

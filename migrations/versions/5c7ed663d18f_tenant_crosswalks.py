"""a tenant's own chart-of-accounts crosswalk: crosswalks become mixed tenancy

Revision ID: 5c7ed663d18f
Revises: 22339abf9505
Create Date: 2026-12-22 18:00:00.000000

A preparer could not declare how its own ledger codes (GL 6100 "Office supplies") map to
UNSPSC, CPC or NAICS: concordances were platform reference data with no tenant column, so
a declared chain starting at CHART_OF_ACCOUNTS had no table to resolve against.

crosswalks
----------
  organisation_id   FK organisations, NULLABLE. NULL = a platform concordance, as every
                    existing row is (nothing is back-filled: every row was written by
                    the platform operator). Non-NULL = that tenant's own table.
  actor, actor_user_id
                    who registered a tenant table (`attribution.actor_fields`). NULL on
                    platform rows. No ForeignKey on the user id, by the same doctrine as
                    every other `*_actor_user_id`: the actor string is the evidence.
  ck_crosswalk_tenant_from_coa
                    a tenant row maps FROM CHART_OF_ACCOUNTS only.
  uq_crosswalk_scheme_version -> two partial unique indexes
                    uq_crosswalk_platform_version (from, to, version) WHERE
                    organisation_id IS NULL, and uq_crosswalk_org_version (organisation,
                    from, to, version) WHERE organisation_id IS NOT NULL. One constraint
                    over the nullable column would not do: unique indexes treat NULLs as
                    distinct on SQLite and PostgreSQL, so platform rows would stop being
                    unique per version. `alembic check` does not compare the WHERE
                    clauses; tests/test_tenant_crosswalks.py reads them back.

  SQLite drops a table constraint only by recreating the table (batch), and crosswalks
  is the FK target of crosswalk_mappings: under PRAGMA foreign_keys=ON the recreate's
  DROP TABLE runs an implicit DELETE that fails on any mapped row. So FK enforcement is
  turned off OUTSIDE the migration transaction around the recreate, as 4f04ee0a5694 does
  for emission_factors. PostgreSQL alters in place.

crosswalk_mappings
------------------
  actor, actor_user_id, created_at
                    who added a row and when. Plain add_column. NULL on every existing
                    row: who added it was never recorded, and nothing is back-filled.

THE DOWNGRADE DELETES DATA. The earlier schema has no column to say whose a table is, so a
tenant table kept would become a platform concordance answering every organisation's
lookups. The downgrade therefore deletes every tenant table (organisation_id IS NOT NULL)
and its rows first, then restores the single unique constraint (which platform rows,
unique per version under the partial index, satisfy) and drops the columns. Who added
each platform row is lost with the columns.
"""
from alembic import op
import sqlalchemy as sa


revision: str = '5c7ed663d18f'
down_revision: str = '22339abf9505'
branch_labels = None
depends_on = None

_PLATFORM = "organisation_id IS NULL"
_TENANT = "organisation_id IS NOT NULL"


def _foreign_keys(on: bool) -> None:
    if op.get_bind().dialect.name == "sqlite":
        with op.get_context().autocommit_block():
            op.execute(f"PRAGMA foreign_keys={'ON' if on else 'OFF'}")


def upgrade() -> None:
    _foreign_keys(False)
    with op.batch_alter_table('crosswalks') as batch:
        batch.add_column(sa.Column('organisation_id', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('actor', sa.String(), nullable=True))
        batch.add_column(sa.Column('actor_user_id', sa.Integer(), nullable=True))
        batch.create_foreign_key('fk_crosswalks_organisation_id', 'organisations',
                                 ['organisation_id'], ['id'])
        batch.drop_constraint('uq_crosswalk_scheme_version', type_='unique')
        batch.create_check_constraint(
            'ck_crosswalk_tenant_from_coa',
            "organisation_id IS NULL OR from_scheme = 'CHART_OF_ACCOUNTS'")
    _foreign_keys(True)
    op.create_index('uq_crosswalk_platform_version', 'crosswalks',
                    ['from_scheme', 'to_scheme', 'table_version'], unique=True,
                    sqlite_where=sa.text(_PLATFORM), postgresql_where=sa.text(_PLATFORM))
    op.create_index('uq_crosswalk_org_version', 'crosswalks',
                    ['organisation_id', 'from_scheme', 'to_scheme', 'table_version'],
                    unique=True,
                    sqlite_where=sa.text(_TENANT), postgresql_where=sa.text(_TENANT))
    op.add_column('crosswalk_mappings', sa.Column('actor', sa.String(), nullable=True))
    op.add_column('crosswalk_mappings',
                  sa.Column('actor_user_id', sa.Integer(), nullable=True))
    op.add_column('crosswalk_mappings',
                  sa.Column('created_at', sa.String(), nullable=True))


def downgrade() -> None:
    # Tenant tables cannot exist without organisation_id: kept, each would become a
    # platform concordance. Their rows first (FK), then the tables.
    op.execute("DELETE FROM crosswalk_mappings WHERE crosswalk_id IN "
               "(SELECT id FROM crosswalks WHERE organisation_id IS NOT NULL)")
    op.execute("DELETE FROM crosswalks WHERE organisation_id IS NOT NULL")
    op.drop_column('crosswalk_mappings', 'created_at')
    op.drop_column('crosswalk_mappings', 'actor_user_id')
    op.drop_column('crosswalk_mappings', 'actor')
    op.drop_index('uq_crosswalk_org_version', table_name='crosswalks')
    op.drop_index('uq_crosswalk_platform_version', table_name='crosswalks')
    _foreign_keys(False)
    with op.batch_alter_table('crosswalks') as batch:
        batch.drop_constraint('ck_crosswalk_tenant_from_coa', type_='check')
        batch.create_unique_constraint('uq_crosswalk_scheme_version',
                                       ['from_scheme', 'to_scheme', 'table_version'])
        batch.drop_constraint('fk_crosswalks_organisation_id', type_='foreignkey')
        batch.drop_column('actor_user_id')
        batch.drop_column('actor')
        batch.drop_column('organisation_id')
    _foreign_keys(True)

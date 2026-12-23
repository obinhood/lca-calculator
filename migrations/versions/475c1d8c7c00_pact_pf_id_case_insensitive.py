"""PACT: one footprint, and one factor, per pf_id whatever its letter case

Revision ID: 475c1d8c7c00
Revises: c96455801a7e
Create Date: 2026-12-23 12:00:00.000000

A pf_id is a UUID, and RFC 4122 makes a UUID case-insensitive on input. The import looks
for a held footprint so (lower(pf_id)), and so does every rule that ties a factor to its
footprint, but the two unique keys compared bytes.

uq_pf_org_lower_pfid
    UNIQUE (organisation_id, lower(pf_id)) on product_footprints. uq_pf_org_pfid compares
    bytes, so one id imported twice at once in two letter cases, each import looking
    before the other had stored, was stored twice: two footprints for one, each of which
    materialise would turn into a factor of its own. uq_pf_org_pfid stays: the new index
    implies it, and dropping a table constraint rebuilds the table on SQLite.

uq_factor_pact_footprint
    Rebuilt on (organisation_id, source, lower(version)) WHERE source = 'PACT', from
    (organisation_id, source, version): one factor per footprint whatever the letter case
    of the pf_id its version holds, as pact_factor.withdrawn_footprint and
    usable_factor_clause already tie a factor to its footprint.

STORED DUPLICATES ARE NOT MERGED: THE UPGRADE STOPS, HAVING CHANGED NOTHING
    A database already holding two footprints for one id in two letter cases cannot build
    the index, and this migration cannot choose which to keep. Each document is stored
    verbatim, as received, so the two may differ; either may have been materialised,
    bound through that factor and named by a filed run's frozen lines, handed to a PACT
    partner or announced to one, or named by another footprint's precedingPfIds. Merging
    them would rewrite that history with no one deciding. So the upgrade looks first,
    before any change, and stops with an error naming each (organisation, pf_id), its
    footprint ids and their spellings, and likewise each pair of PACT factors whose
    versions differ only in letter case. Resolve each by hand, then run it again. A fresh
    database (the hosted demo's, on every deploy) has none. Two footprints whose ids
    differ only by whitespace around one are named too: the index would admit them, but
    the import compares ids trimmed (pact_store._norm), and the validator admitted a
    trailing newline until it compared the whole string. So is any footprint id or PACT
    factor version with whitespace around it, twin or not: no import or correction finds
    it as stored, so a correction naming the id left it Active and its factor pricing
    lines, and the id imported again was stored beside it, with a factor of its own.

The downgrade drops uq_pf_org_lower_pfid and rebuilds uq_factor_pact_footprint on version,
as it was. Neither can fail: whatever a case-insensitive key admits, a byte-wise one does.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '475c1d8c7c00'
down_revision: Union[str, None] = 'c96455801a7e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PF_INDEX = "uq_pf_org_lower_pfid"
FACTOR_INDEX = "uq_factor_pact_footprint"
_PACT = "source = 'PACT'"

_FOOTPRINTS = sa.text(
    "SELECT organisation_id, pf_id, id FROM product_footprints "
    "WHERE pf_id IS NOT NULL ORDER BY organisation_id, id")
# As the index sees them: rows with a NULL organisation or version never collide.
_FACTORS = sa.text(
    f"SELECT organisation_id, version, id FROM emission_factors WHERE {_PACT} "
    "AND organisation_id IS NOT NULL AND version IS NOT NULL ORDER BY organisation_id, id")


def _groups(rows, key) -> dict:
    """{(organisation, key(value)): [(row id, spelling), ...]} for every key held more
    than once."""
    out = {}
    for organisation_id, value, row_id in rows:
        out.setdefault((organisation_id, key(str(value))), []).append((row_id, value))
    return {k: v for k, v in out.items() if len(v) > 1}


def _named(groups: dict, noun: str) -> str:
    return "; ".join(
        f"organisation {org}, pf_id {key!r}: {noun} ids "
        + ", ".join(f"{rid} ({spelling!r})" for rid, spelling in held)
        for (org, key), held in groups.items())


def _spaced(rows, noun: str) -> str:
    """Each id that is not its own trimmed form, as pact_store._norm trims it, named."""
    return "; ".join(f"organisation {org}, {noun} id {rid} ({value!r})"
                     for org, value, rid in rows if str(value) != str(value).strip())


def _refuse_duplicates(bind) -> None:
    # Footprint ids as the import compares them (pact_store._norm), trimmed and lower
    # case; factor versions as the index and pact_factor compare them, lower case.
    footprint_rows = bind.execute(_FOOTPRINTS).fetchall()
    factor_rows = bind.execute(_FACTORS).fetchall()
    footprints = _groups(footprint_rows, lambda v: v.strip().lower())
    factors = _groups(factor_rows, str.lower)
    problems = []
    if footprints:
        problems.append(
            f"product_footprints holds more than one footprint for {len(footprints)} "
            f"(organisation, pf_id) id(s), the same id in another letter case or with "
            f"whitespace around it, which the import takes for one footprint, so the "
            f"unique index {PF_INDEX} is not built over them: "
            f"{_named(footprints, 'footprint')}. Keep one footprint per id. Each document "
            f"is stored verbatim, so the two may differ, and either may have been "
            f"materialised (emission_factors.version holds its pf_id), handed to a PACT "
            f"partner (pact_footprint_holdings.pf_id), announced to one "
            f"(pact_outbound_events.published_pf_id) or named by another footprint's "
            f"precedingPfIds")
    if factors:
        problems.append(
            f"emission_factors holds more than one PACT factor for {len(factors)} "
            f"(organisation, pf_id) pair(s) whose versions differ only in letter case, so "
            f"the unique index {FACTOR_INDEX} cannot be rebuilt on lower(version): "
            f"{_named(factors, 'factor')}. Leave one PACT factor per "
            f"pair; the others may be bound to activities or LCA items and named by "
            f"mapping_audit_events and by calculation runs' frozen lines "
            f"(emission_line_items.details)")
    # Twin or not: the import and a correction compare an id trimmed and the keys do not,
    # so neither finds one held with whitespace. A correction naming it left it Active, its
    # factor pricing lines, and the id imported again was a second footprint (and factor).
    spaced = [s for s in (_spaced(footprint_rows, "footprint"),
                          _spaced(factor_rows, "factor")) if s]
    if spaced:
        problems.append(
            f"product_footprints.pf_id or a PACT factor's emission_factors.version holds "
            f"an id with whitespace around it, stored while the validator admitted a "
            f"newline after an id: {'; '.join(spaced)}. The import, a correction's "
            f"precedingPfIds and GET /3/footprints/{{id}} compare an id trimmed, so none "
            f"finds it as stored, and neither index would refuse the id beside it. Trim "
            f"each: a footprint's pf_id and the id in its document, a factor's version, "
            f"and the id wherever else it is held as stored (pact_footprint_holdings.pf_id, "
            f"pact_outbound_events.published_pf_id); or remove it")
    if problems:
        raise RuntimeError(
            ". ".join(problems) + f". Nothing was changed: decide by hand, then run the "
            f"upgrade again. See migration {revision}.")


def upgrade() -> None:
    # First, before any change: SQLite DDL is not transactional here, so a refusal after
    # an index was built would leave it behind under the old revision.
    _refuse_duplicates(op.get_bind())
    op.create_index(PF_INDEX, 'product_footprints',
                    ['organisation_id', sa.text('lower(pf_id)')], unique=True)
    op.drop_index(FACTOR_INDEX, table_name='emission_factors')
    op.create_index(FACTOR_INDEX, 'emission_factors',
                    ['organisation_id', 'source', sa.text('lower(version)')], unique=True,
                    sqlite_where=sa.text(_PACT), postgresql_where=sa.text(_PACT))


def downgrade() -> None:
    op.drop_index(FACTOR_INDEX, table_name='emission_factors')
    op.create_index(FACTOR_INDEX, 'emission_factors', ['organisation_id', 'source', 'version'],
                    unique=True, sqlite_where=sa.text(_PACT), postgresql_where=sa.text(_PACT))
    op.drop_index(PF_INDEX, table_name='product_footprints')

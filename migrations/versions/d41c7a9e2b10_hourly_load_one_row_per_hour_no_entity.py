"""hourly loads: one row per meter-hour with no entity

Revision ID: d41c7a9e2b10
Revises: c96455801a7e
Create Date: 2026-12-23 12:00:00.000000

uq_hourly_load_point_hour is unique on (organisation, entity, metering point, hour). A
unique index treats NULLs as distinct, on SQLite and PostgreSQL alike, and every row the
CSV upload and the Green Button import store has NO entity: a second row for one hour of
one meter was never refused by the database. The store looks for the hour and inserts
if it found none, so two uploads of one hour that both looked before either committed
both inserted. The hourly report then withheld that hour as stored twice, and every
later write into it was refused for the same reason.

uq_hourly_load_point_hour_no_entity
    Unique on (organisation, metering point, hour) over the rows with no entity. With the
    first, every meter-hour is one row at the database whether or not it names an entity.

EXISTING DUPLICATES
A database already holding two no-entity rows for one meter-hour cannot build the index.
The upgrade looks first, before any change:
  * a meter-hour whose rows all hold the same figure and provenance (kwh, grid_region,
    source_file, source_format, source_ref and estimated_kwh, NULL equal only to NULL)
    is one figure stored twice, as a repeated upload stores it: the oldest row (lowest
    id) is kept and the others are DELETED, and the log names every id deleted and kept;
  * a meter-hour whose rows differ in any of them holds two figures, and which is right
    is unknown, so the upgrade stops, having changed nothing, naming each such hour and
    its rows. The report withholds those hours already (`ambiguous_load` lists them by
    id); delete the wrong rows (DELETE /hourly/loads/{id}) and run the upgrade again.
No calculation run freezes hourly load (the hourly Scope 2 report is computed live), so
a deleted copy moves no filed figure.

The downgrade drops the index and restores no deleted copy: each held exactly what the
row kept holds, and putting it back would re-create the ambiguity the index prevents.
"""
import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd41c7a9e2b10'
down_revision: Union[str, None] = 'c96455801a7e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

INDEX = "uq_hourly_load_point_hour_no_entity"
_NO_ENTITY = "entity_id IS NULL"
# What a row says about its hour. Two rows equal in all of these are one figure twice.
_FIGURE = ("kwh", "grid_region", "source_file", "source_format", "source_ref",
           "estimated_kwh")
_NAMED = 20

# Every no-entity row of a meter-hour held more than once, as the index would see them.
_DUPLICATED = sa.text(
    "SELECT l.id, l.organisation_id, l.metering_point, l.hour_start, "
    f"{', '.join('l.' + c for c in _FIGURE)} "
    "FROM hourly_loads l JOIN ("
    "  SELECT organisation_id, metering_point, hour_start FROM hourly_loads "
    f"  WHERE {_NO_ENTITY} GROUP BY organisation_id, metering_point, hour_start "
    "  HAVING COUNT(*) > 1) d "
    "ON d.organisation_id = l.organisation_id AND d.metering_point = l.metering_point "
    "AND d.hour_start = l.hour_start "
    f"WHERE l.{_NO_ENTITY} "
    "ORDER BY l.organisation_id, l.metering_point, l.hour_start, l.id")


def _shown(point: str) -> str:
    if len(point) <= 120:
        return repr(point)
    return f"{point[:50]!r} ... {point[-50:]!r} ({len(point)} characters)"


def _differing(rows) -> list:
    return [c for c in _FIGURE if len({getattr(r, c) for r in rows}) > 1]


def _refusal(conflicting: dict) -> str:
    named = "; ".join(
        f"organisation {org}, metering point {_shown(point)}, hour {hour!r}: rows "
        + ", ".join(f"{r.id} ({r.kwh} kWh)" for r in rows)
        + f", differing in {', '.join(_differing(rows))}"
        for (org, point, hour), rows in list(conflicting.items())[:_NAMED])
    more = len(conflicting) - _NAMED
    return (
        f"hourly_loads holds {len(conflicting)} meter-hour(s) with no entity stored more "
        f"than once with different figures or provenance, so the unique index {INDEX} "
        f"cannot be built: {named}"
        + (f"; and {more} more (the hourly report lists each in ambiguous_load)"
           if more > 0 else "")
        + ". Nothing was changed. Which row of each is right is unknown, so none is "
          "chosen here: keep the right one and delete the others (DELETE "
          "/hourly/loads/{id} on the API as it runs now, or with SQL), then run the "
          f"upgrade again. See migration {revision}.")


def upgrade() -> None:
    bind = op.get_bind()
    groups = {}
    for r in bind.execute(_DUPLICATED):
        groups.setdefault((r.organisation_id, r.metering_point, r.hour_start), []).append(r)
    # Every duplicated hour is judged before anything is written: a refusal changes
    # nothing and names every hour that needs a person, not only the first.
    conflicting = {k: rows for k, rows in groups.items() if _differing(rows)}
    if conflicting:
        raise RuntimeError(_refusal(conflicting))
    kept = [rows[0].id for rows in groups.values()]
    copies = [r.id for rows in groups.values() for r in rows[1:]]
    delete = sa.text("DELETE FROM hourly_loads WHERE id IN :ids").bindparams(
        sa.bindparam("ids", expanding=True))
    for i in range(0, len(copies), 500):
        bind.execute(delete, {"ids": copies[i:i + 500]})
    op.create_index(INDEX, 'hourly_loads', ['organisation_id', 'metering_point',
                                            'hour_start'],
                    unique=True, sqlite_where=sa.text(_NO_ENTITY),
                    postgresql_where=sa.text(_NO_ENTITY))
    if copies:
        log.warning(
            "hourly_loads: deleted %d exact copies (ids %s) of %d meter-hour(s) with no "
            "entity, each stored more than once with the same figure and provenance; "
            "kept the oldest row of each (kept ids %s)", len(copies),
            ", ".join(map(str, copies)), len(kept), ", ".join(map(str, kept)))


def downgrade() -> None:
    # Drops the index only: a copy the upgrade deleted is not restored.
    op.drop_index(INDEX, table_name='hourly_loads')

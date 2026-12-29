"""an activity's id is never given to another on SQLite

Revision ID: f5c2e8a70b14
Revises: d8f3a1b6c927
Create Date: 2026-12-29 11:00:00

DELETE /activities/{id} deletes a row no run froze. SQLite then numbered the next upload one
above the highest id left, so erasing the highest gave its id to an unrelated row, and what
had been recorded about the first read as about the second. A finding's key is a hash of the
check and the ids it is about, and one that names the erased row beside another outlives it:
an accepted duplicate of rows 1 and 2 stayed accepted when 2 was erased and another invoice
stored as 2, and the new pair was never open for anyone to look at. A screening pass records
the highest id it saw, which the new row then had.

The table is rebuilt AUTOINCREMENT, as e2b7c4a19f58 did for granular_certificates, and its
sequence starts at the highest id the table holds or any record names (NAMED below and the
two JSON columns of a run), so an id already given away is not given again. PostgreSQL's
sequence never goes back, and its table is left as it is.

activities is the parent of three tables, so migrations/sqlite_rebuild.py does the rebuild;
the rebuild, the sequence and the version stamp are one transaction. An id given twice before
this cannot be told from the rows, since an activity does not record when it was stored: what
is recorded about one is left as it is.

DOWNGRADE rebuilds the table as it was, and with it the old numbering.
"""
import json
from typing import Iterator, Sequence, Union

from alembic import op
import sqlalchemy as sa

from migrations.sqlite_rebuild import rebuild

# revision identifiers, used by Alembic.
revision: str = 'f5c2e8a70b14'
down_revision: Union[str, None] = 'd8f3a1b6c927'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "activities"
PLAIN, KEY = "id INTEGER NOT NULL, ", "PRIMARY KEY (id), \n\t"
AUTOINCREMENT = "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
FIRST_CONSTRAINT = "CONSTRAINT fk_activities_suggested_factor "

# Every column that holds an activity's id, the table's own included.
NAMED = ((TABLE, "id"), ("emission_line_items", "activity_id"),
         ("activity_findings", "activity_id"), ("mapping_audit_events", "activity_id"),
         ("screening_passes", "max_activity_id"))


def _in_json(bind) -> Iterator:
    """Every activity id named inside a JSON column. Text that is not the shape the app
    writes names none."""
    def read(sql):
        for (raw,) in bind.exec_driver_sql(sql):
            try:
                yield json.loads(raw)
            except ValueError:
                continue
    for ids in read("SELECT related_activity_ids FROM activity_findings "
                    "WHERE related_activity_ids IS NOT NULL"):
        yield from ids if isinstance(ids, list) else ()
    # What a run left out, and the lines whose carrier nothing identified.
    for left_out in read("SELECT notes FROM calculation_runs WHERE notes IS NOT NULL"):
        yield from (n.get("activity_id") for n in (left_out if isinstance(left_out, list)
                                                   else ()) if isinstance(n, dict))
    for said in read("SELECT scope2_coverage_statement FROM calculation_runs "
                     "WHERE scope2_coverage_statement IS NOT NULL"):
        lines = said.get("unidentified_carrier") if isinstance(said, dict) else None
        for key in ("activity_ids", "residual_mix_not_applied"):
            ids = lines.get(key) if isinstance(lines, dict) else None
            yield from ids if isinstance(ids, list) else ()


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return
    rebuild(bind, TABLE, (PLAIN, AUTOINCREMENT), (KEY, ""))
    last = max([bind.execute(sa.text(f"SELECT max({c}) FROM {t}")).scalar() or 0
                for t, c in NAMED]
               + [i for i in _in_json(bind) if type(i) is int])
    # The copy left the table's own highest id there, or no row when it is empty.
    bind.execute(sa.text("DELETE FROM sqlite_sequence WHERE name = :t"), {"t": TABLE})
    bind.execute(sa.text("INSERT INTO sqlite_sequence (name, seq) VALUES (:t, :seq)"),
                 {"t": TABLE, "seq": last})


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        rebuild(bind, TABLE, (AUTOINCREMENT, PLAIN), (FIRST_CONSTRAINT, KEY + FIRST_CONSTRAINT))

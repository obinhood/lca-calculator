"""dates: store the YYYY-MM-DD each stored date names, where no filed run has read it

Revision ID: 91a6b71f09e4
Revises: d41c7a9e2b10
Create Date: 2026-12-23 14:00:00.000000

The writers of these columns now accept only YYYY-MM-DD and store the date they read
(services/dates.py):

  reporting_periods.start_date, reporting_periods.end_date
  financed_positions.as_of_date
  scope3_category_declarations.screened_at

Before, they stored the caller's text whenever date.fromisoformat could read it, which
includes "20250101" (ISO 8601 basic format), "2025-W01-1" (a week date) and blanks
around either, or did not read it at all. This revision rewrites each value that names a
date as YYYY-MM-DD, EXCEPT where a filed run has already read its text:

  * a reporting period that is frozen (closed to change), or that any calculation run
    is scoped to: its start and end are rendered into that run's evidence pack, inside
    content_hash;
  * a financed position frozen into any run (run_financed_lines): its as_of_date is
    inside that run's financed fingerprint;
  * a Scope 3 declaration frozen into any run (run_scope3_declarations): its
    screened_at is inside that run's declaration digest.

Rewriting those would move a filed run's hash, or change a closed period. The readers
compare parsed dates, so a value left as it was is still read as the date it names.

A value that names no date ("2025-02-30", "31/12/2025") is LEFT UNCHANGED: no rule can
say which date was meant. The log counts and names (up to 20 ids per line) the values
rewritten, those left because a run read them, those that cannot be read, and the
reporting periods longer than the 731 days the writer now allows, so an operator can
correct each through the API.

Idempotent: a second upgrade finds nothing to rewrite. The downgrade changes nothing:
the original spelling is not kept, and the code before this revision reads YYYY-MM-DD as
the same date. No schema change.

The parser is PINNED here, not imported: services.calc._parse_iso_date at this revision,
the rule every reader of these columns applies.
"""
import logging
from datetime import date

import sqlalchemy as sa
from alembic import op

revision: str = '91a6b71f09e4'
down_revision: str = 'd41c7a9e2b10'
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

MAX_PERIOD_DAYS = 731       # services.dates at this revision
NAMED = 20                  # ids named per log line; every count is whole

# (table, columns, SQL true when a filed run has read the row's text, the reason said)
COLUMNS = (
    ("reporting_periods", ("start_date", "end_date"),
     "t.frozen OR EXISTS (SELECT 1 FROM calculation_runs r "
     "WHERE r.reporting_period_id = t.id)",
     "the period is frozen or a run is scoped to it"),
    ("financed_positions", ("as_of_date",),
     "EXISTS (SELECT 1 FROM run_financed_lines l WHERE l.position_id = t.id)",
     "a run froze the position"),
    ("scope3_category_declarations", ("screened_at",),
     "EXISTS (SELECT 1 FROM run_scope3_declarations f WHERE f.declaration_id = t.id)",
     "a run froze the declaration"),
)


def _parse(value):
    """A date, or None. Pinned copy of services.calc._parse_iso_date."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        return None


def plan(rows) -> tuple:
    """For rows of (id, value, read_by_a_run): ([(id, YYYY-MM-DD)], counts), where
    counts holds the ids rewritten, left because a run read them, and unreadable. NULL
    (no date given) and a value already YYYY-MM-DD are neither."""
    out, counts = [], {"rewritten": [], "left_read": [], "unreadable": []}
    for rid, value, read in rows:
        if value is None:
            continue
        d = _parse(value)
        if d is None:
            counts["unreadable"].append(rid)
        elif value != d.isoformat():
            if read:
                counts["left_read"].append(rid)
            else:
                out.append((rid, d.isoformat()))
                counts["rewritten"].append(rid)
    return sorted(out), counts


def too_long(rows) -> list:
    """Ids of periods, rows of (id, start_date, end_date), longer than MAX_PERIOD_DAYS."""
    out = []
    for rid, start, end in rows:
        s, e = _parse(start), _parse(end)
        if s is not None and e is not None and (e - s).days + 1 > MAX_PERIOD_DAYS:
            out.append(rid)
    return sorted(out)


def _ids(ids) -> str:
    ids = sorted(ids)
    more = f" and {len(ids) - NAMED} more" if len(ids) > NAMED else ""
    return f"{ids[:NAMED]}{more}"


def upgrade() -> None:
    conn = op.get_bind()
    for table, columns, read_sql, reason in COLUMNS:
        for column in columns:
            rows = conn.execute(sa.text(
                f"SELECT t.id, t.{column}, CASE WHEN {read_sql} THEN 1 ELSE 0 END "
                f"FROM {table} t WHERE t.{column} IS NOT NULL")).fetchall()
            updates, counts = plan([(r[0], r[1], bool(r[2])) for r in rows])
            for rid, canonical in updates:
                conn.execute(sa.text(f"UPDATE {table} SET {column} = :v WHERE id = :i"),
                             {"v": canonical, "i": rid})
            log.info("%s.%s: %d value(s) rewritten as YYYY-MM-DD %s; %d left as stored "
                     "because %s %s; %d left unchanged because they name no date %s",
                     table, column, len(counts["rewritten"]), _ids(counts["rewritten"]),
                     len(counts["left_read"]), reason, _ids(counts["left_read"]),
                     len(counts["unreadable"]), _ids(counts["unreadable"]))
    long_ids = too_long([tuple(r) for r in conn.execute(sa.text(
        "SELECT id, start_date, end_date FROM reporting_periods")).fetchall()])
    log.info("reporting_periods: %d period(s) cover more than %d days, which the API now "
             "refuses; left as stored %s", len(long_ids), MAX_PERIOD_DAYS, _ids(long_ids))


def downgrade() -> None:
    pass

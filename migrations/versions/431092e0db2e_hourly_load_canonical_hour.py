"""hourly loads: store each hour under one canonical UTC key

Revision ID: 431092e0db2e
Revises: f3a4218309cf
Create Date: 2026-12-03 23:00:00.000000

Every writer now stores `hourly_loads.hour_start` as the canonical UTC hour
("YYYY-MM-DDTHH:00:00"), so "…T00:00:00Z", "…T00:00Z" and "…+00:00" upsert onto one row
instead of becoming rows the matcher sums. Rows written before that may hold other
spellings, and the upsert — which matches the string — would not find them. This
re-spells them, ONLY where that cannot merge two rows:

  * a row is rewritten when it parses, names the start of a UTC hour, and is the ONLY
    row of its (organisation, entity, metering point) in that hour. It then becomes
    exactly the row the writers would have stored; nothing else can share its key, so
    the unique index cannot be hit and no two figures become one.
  * two or more rows of one meter in one hour ("…T00:00:00" and "…T00:00:00Z", or a
    "+02:00" row that is now — correctly — read as the same UTC hour as another) are
    LEFT AS THEY ARE. Which figure is right is unknown; summing would double count and
    keeping one would delete a customer's data on a guess. The matcher withholds such
    an hour and reports every stored spelling and kWh (hour_coverage.ambiguous_load);
    the writers refuse to add another row to it.
  * a row that is not on the hour ("…T00:15:00") or has no time of day is left as it
    is, for the same reason: it is not an hour, and the matcher withholds its hour.
  * an unparseable row is left; the matcher names it and marks coverage incomplete.
    That includes an instant within a day of the edge of what Python's datetime can
    hold ("0001-01-01T00:00:00+01:00"): converting it used to raise OverflowError and
    abort the upgrade.

The parser is replicated here rather than imported, and PINNED to this revision's rule:
a migration must keep doing what it did when it ran, whatever services.hourly_time
becomes. An explicit offset is converted to UTC; no offset means UTC.

The downgrade does nothing: the original spellings are not kept, and the canonical one
names the same instant, which every earlier revision of the matcher also reads.
"""
import logging
import re
from datetime import datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision: str = '431092e0db2e'
down_revision: str = 'f3a4218309cf'
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

_OFFSET = re.compile(r"(?:([Zz])|([+-])(\d{2}):?(\d{2})?)$")
_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M", "%Y-%m-%dT%H", "%Y-%m-%d")
_EARLIEST = datetime.min + timedelta(days=1)
_LATEST = datetime.max - timedelta(days=1)


def _parse(value):
    """(UTC-naive datetime, has a time of day) or None. Pinned copy; see docstring."""
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    head, tail = s[:10], s[10:]
    offset = None
    m = _OFFSET.search(tail)
    if m:
        if m.group(1):
            offset = timedelta(0)
        else:
            hh, mm = int(m.group(3)), int(m.group(4) or 0)
            if hh > 23 or mm > 59:
                return None
            offset = timedelta(hours=hh, minutes=mm) * (1 if m.group(2) == "+" else -1)
        tail = tail[:m.start()]
    for fmt in _FORMATS:
        try:
            dt = datetime.strptime(head + tail, fmt)
        except ValueError:
            continue
        try:
            dt = dt - offset if offset is not None else dt
        except OverflowError:
            return None
        if not (_EARLIEST <= dt <= _LATEST):
            return None
        return dt, fmt != "%Y-%m-%d"
    return None


def plan(rows) -> tuple:
    """([(id, canonical key)] to rewrite, [ids left in an ambiguous hour]) for rows of
    (id, organisation_id, entity_id, metering_point, hour_start)."""
    hours = {}
    for rid, org, entity, point, stored in rows:
        parsed = _parse(stored)
        if parsed is None:
            continue
        dt, has_time = parsed
        key = dt.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00:00")
        on_hour = has_time and (dt.minute, dt.second, dt.microsecond) == (0, 0, 0)
        hours.setdefault((org, entity, point, key), []).append((rid, stored, on_hour))
    rewrite, left = [], []
    for (_, _, _, key), held in hours.items():
        if len(held) == 1 and held[0][2]:
            if held[0][1] != key:
                rewrite.append((held[0][0], key))
        elif len(held) > 1 or not held[0][2]:
            left.extend(rid for rid, _, _ in held)
    return sorted(rewrite), sorted(left)


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT id, organisation_id, entity_id, metering_point, hour_start "
        "FROM hourly_loads")).fetchall()
    rewrite, left = plan([tuple(r) for r in rows])
    for rid, key in rewrite:
        conn.execute(sa.text("UPDATE hourly_loads SET hour_start = :k WHERE id = :i"),
                     {"k": key, "i": rid})
    log.info("hourly_loads: %d row(s) re-spelled to the canonical UTC hour; %d row(s) "
             "left in ambiguous meter-hours (withheld by the matcher)",
             len(rewrite), len(left))


def downgrade() -> None:
    pass

"""assurance engagements: the assuror's token expires; bound every token already issued

Revision ID: f5753cfb5075
Revises: 431092e0db2e
Create Date: 2026-12-09 18:00:00.000000

`grant_access` now writes when it minted the assuror's token and the absolute instant
the token stops working:

  assurance_engagements.access_granted_at
  assurance_engagements.access_token_expires_at

and `services.assurance.assuror_access` reads that at use time, shortened to
concluded_at + 60 days once the engagement is concluded (ISSA 5000 A180).

NULL MUST NOT MEAN "NEVER EXPIRES". The app reads a token with no readable expiry as
expired, so leaving the existing tokens NULL would cut every assuror off the moment this
deploys. Each one is given an expiry instead:

  * open engagement (not concluded): migration time + 30 days. Nobody recorded when
    these tokens were minted, so they may be years old, which argues for short; cutting
    them off now would stop assurors mid-engagement without warning, which the product
    owner ruled out. 30 days lets the tenant see `assuror_access.expires_at` in the
    engagement view and grant a token with a deliberate lifetime (one call) before this
    one stops.
  * concluded engagement: concluded_at + 60 days, the end of the final-file assembly
    period. That is exactly the effective expiry the rule gives, with no grace on top:
    the standard's own period governs, and a token whose period has passed is ALREADY
    EXPIRED after this migration.
  * concluded engagement whose concluded_at cannot be read: migration time + 30 days is
    stored, and the app still refuses the token, because the conclusion bound cannot be
    computed and an unknown bound fails closed.

`access_granted_at` is left NULL on every back-filled row: the grant time is unknown, and
a stamp of the migration time would be a false record of when access was given.

The parser and the periods are PINNED here rather than imported: a migration must keep
doing what it did when it ran, whatever services.calc or services.assurance become. The
parse rule is `services.calc.parse_instant`'s: "Z" accepted, a naive stamp read as UTC.

The downgrade drops both columns. Code before this revision never reads them, so
downgrading restores tokens that do not expire.
"""
import logging
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from alembic import op

revision: str = 'f5753cfb5075'
down_revision: str = '431092e0db2e'
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

GRACE_DAYS = 30                 # open engagements: notice before an unbounded token ends
FINAL_FILE_ASSEMBLY_DAYS = 60   # ISSA 5000 A180; services.assurance at this revision


def _parse(value):
    """An aware datetime, or None. Pinned copy of services.calc.parse_instant."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def plan(rows, now: datetime) -> tuple:
    """([(id, access_token_expires_at)], counts) for rows of
    (id, access_token_hash, status, concluded_at)."""
    out = []
    counts = {"open": 0, "concluded": 0, "concluded_already_expired": 0,
              "concluded_unreadable": 0}
    grace = (now + timedelta(days=GRACE_DAYS)).isoformat()
    for rid, token_hash, status, concluded_at in rows:
        if not token_hash:
            continue                    # never granted: nothing to bound
        if status != "concluded" and not concluded_at:
            out.append((rid, grace))
            counts["open"] += 1
            continue
        concluded = _parse(concluded_at)
        try:
            bound = concluded + timedelta(days=FINAL_FILE_ASSEMBLY_DAYS) \
                if concluded is not None else None
        except OverflowError:
            bound = None
        if bound is None:
            out.append((rid, grace))
            counts["concluded_unreadable"] += 1
            continue
        out.append((rid, bound.isoformat()))
        counts["concluded"] += 1
        if bound <= now:
            counts["concluded_already_expired"] += 1
    return sorted(out), counts


def upgrade() -> None:
    op.add_column("assurance_engagements",
                  sa.Column("access_granted_at", sa.String(), nullable=True))
    op.add_column("assurance_engagements",
                  sa.Column("access_token_expires_at", sa.String(), nullable=True))
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT id, access_token_hash, status, concluded_at FROM assurance_engagements "
        "WHERE access_token_hash IS NOT NULL")).fetchall()
    now = datetime.now(timezone.utc)
    bounded, counts = plan([tuple(r) for r in rows], now)
    for rid, expires_at in bounded:
        conn.execute(sa.text("UPDATE assurance_engagements "
                             "SET access_token_expires_at = :e WHERE id = :i"),
                     {"e": expires_at, "i": rid})
    log.info("assurance_engagements: bounded %d assuror token(s) that never expired: "
             "%d on open engagements, now expiring %s (%d-day grace); %d on concluded "
             "engagements, expiring %d days after conclusion, of which %d already "
             "expired; %d on concluded engagements with an unreadable concluded_at, "
             "refused by the app",
             len(bounded), counts["open"], (now + timedelta(days=GRACE_DAYS)).isoformat(),
             GRACE_DAYS, counts["concluded"], FINAL_FILE_ASSEMBLY_DAYS,
             counts["concluded_already_expired"], counts["concluded_unreadable"])


def downgrade() -> None:
    op.drop_column("assurance_engagements", "access_token_expires_at")
    op.drop_column("assurance_engagements", "access_granted_at")

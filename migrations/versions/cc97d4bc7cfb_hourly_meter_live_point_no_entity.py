"""hourly meter register: one live registration per point with no entity

Revision ID: cc97d4bc7cfb
Revises: 22339abf9505
Create Date: 2026-12-22 18:23:18.064139

uq_hourly_meter_live_point (22339abf9505) is unique on (organisation, entity, metering
point) over the rows not withdrawn. A unique index treats NULLs as distinct, on SQLite
and Postgres alike, so two LIVE registrations of one metering point with NO entity were
not refused by the database: only the service's check stood in the way, and two
requests that both passed it before either committed both inserted. One meter was then
registered twice.

uq_hourly_meter_live_point_no_entity
    Unique on (organisation, metering point) over the rows with no entity and not
    withdrawn. With the first index, every live registration is unique at the database
    whether or not it names an entity.

EXISTING DUPLICATES
A database already holding two live no-entity registrations of one point could not build
the index. Each such group keeps its OLDEST registration (lowest id); every later one is
WITHDRAWN, as POST /hourly/meters/{id}/withdraw withdraws: `withdrawn_at` and a
`withdrawal_reason` naming this migration and the registration it duplicated, and a
`withdrawn` revision in hourly_meter_revisions with the same `changes` shape and actor
'engine' (a machine withdrew it, not a person). Nothing is deleted: the row and its
history stay, and the register reads it as withdrawn (in no period's register).

The downgrade drops the index and does NOT un-withdraw: which registrations this upgrade
withdrew is recorded (their reason and revision name it), but putting them back would
re-create the duplicates the index exists to prevent.
"""
import json
import logging
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'cc97d4bc7cfb'
down_revision: Union[str, None] = '22339abf9505'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

INDEX = "uq_hourly_meter_live_point_no_entity"
_LIVE_NO_ENTITY = "entity_id IS NULL AND withdrawn_at IS NULL"

# Every live no-entity registration that is NOT the oldest of its (organisation, point).
_LATER_DUPLICATES = sa.text(
    "SELECT m.id, m.organisation_id, m.metering_point, k.keep_id "
    "FROM hourly_meters m JOIN ("
    "  SELECT organisation_id, metering_point, MIN(id) AS keep_id FROM hourly_meters "
    f"  WHERE {_LIVE_NO_ENTITY} GROUP BY organisation_id, metering_point "
    "  HAVING COUNT(*) > 1) k "
    "ON k.organisation_id = m.organisation_id AND k.metering_point = m.metering_point "
    "WHERE m.entity_id IS NULL AND m.withdrawn_at IS NULL AND m.id <> k.keep_id "
    "ORDER BY m.id")


def _reason(point: str, keep_id: int) -> str:
    return (f"withdrawn by database migration {revision}, not by a person: a second live "
            f"registration of metering point {point!r} with no entity, which the "
            f"database now refuses. It duplicated registration id {keep_id}, the oldest, "
            f"which stays in the register.")


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(timezone.utc).isoformat()
    later = bind.execute(_LATER_DUPLICATES).all()
    for meter_id, organisation_id, point, keep_id in later:
        why = _reason(point, keep_id)
        bind.execute(sa.text(
            "UPDATE hourly_meters SET withdrawn_at = :now, withdrawal_reason = :why "
            "WHERE id = :id"), {"now": now, "why": why, "id": meter_id})
        # The revision POST /hourly/meters/{id}/withdraw writes, with the machine as actor.
        changes = {"withdrawn_at": {"before": None, "after": now},
                   "withdrawal_reason": {"before": None, "after": why}}
        bind.execute(sa.text(
            "INSERT INTO hourly_meter_revisions (organisation_id, hourly_meter_id, action, "
            "changes, reason, actor, actor_user_id, at) VALUES (:org, :id, 'withdrawn', "
            ":changes, :why, 'engine', NULL, :now)"),
            {"org": organisation_id, "id": meter_id,
             "changes": json.dumps(changes, sort_keys=True), "why": why, "now": now})
    if later:
        log.info("hourly_meters: withdrew %d live registration(s) duplicating an older one "
                 "with no entity (ids %s); none deleted", len(later),
                 ", ".join(str(r[0]) for r in later))
    op.create_index(INDEX, 'hourly_meters', ['organisation_id', 'metering_point'],
                    unique=True, sqlite_where=sa.text(_LIVE_NO_ENTITY),
                    postgresql_where=sa.text(_LIVE_NO_ENTITY))


def downgrade() -> None:
    # Drops the index only: a registration the upgrade withdrew stays withdrawn.
    op.drop_index(INDEX, table_name='hourly_meters')

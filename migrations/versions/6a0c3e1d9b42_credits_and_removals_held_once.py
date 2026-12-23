"""credits and removals held once: identity keys, submission hashes, and voids

Revision ID: 6a0c3e1d9b42
Revises: d41c7a9e2b10
Create Date: 2026-12-23 11:00:00

carbon_credits was unique on the RAW (registry, serial_number), so 'puro' and 'Puro', or a
serial with a trailing space, were different credits: one credit could be registered,
held and retired two or three times, by one organisation or by two. A credit with no
serial, and any removal record, could be sent twice and counted twice. And neither table
could correct a record entered by mistake.

carbon_credits
    registry_key, serial_key   The registry and serial as identity compares them (NFKC,
                               case-folded, format characters dropped, a run of
                               whitespace one space, stripped;
                               services/credit_identity.py). The
                               raw unique constraint uq_credit_registry_serial is
                               replaced by uq_credit_live_serial_key on the keys, over
                               the entries not voided.
    submission_hash            For a credit with no serial: SHA-256 of its fields, unique
                               per organisation over the live entries.
    voided_at, void_reason, voided_actor, voided_actor_user_id
                               A void: when, why and who. A voided entry counts toward no
                               claim, and its serial may be registered again.
    voided_applied_to_run_id   The run a voided entry had been applied to. A retirement
                               is not undone by a void (`retired` stays); the record of
                               which run it was applied to moves here.
removal_records
    submission_hash            SHA-256 of the submitted fields (prose excluded), unique
                               per organisation over the live records.
    voided_at, void_reason, voided_actor, voided_actor_user_id

EXISTING ROWS
Every row is keyed, with the identity this revision defines, replicated below and PINNED to
cc-v1 and rr-v1: a migration must keep doing what it did when it ran.

    * Two live credits with one serial key are ONE credit entered twice, since a registry
      issues each serial once. Each such group keeps its OLDEST entry (lowest id), which is
      the one POST /credits would have kept had it compared keys from the start; every
      later one is VOIDED as POST /credits/{id}/void voids, with a reason naming this
      migration and actor 'engine'. Its retirement stays; a run it was applied to no longer
      counts it, which is the point: neutrality counted the one tonne once per entry.
    * Two records with one submission hash MAY be two real records (two deliveries of the
      same size, two batches bought with no serial recorded), so nothing is voided: the
      oldest keeps the hash and the later ones keep NULL, so both still count and the
      database refuses any NEW copy. The removals gate warns of them in every run.

    * A removal's as_of_date is left as stored, '20250615' included (POST /removals
      accepted any ISO spelling until it wrote the day YYYY-MM-DD). The run's window reads
      it as a day (services/removals.counted_by_as_of), and rewriting it would move the
      rm-v1 removals fingerprint of every run that froze it, blocking a filed run whose
      figure is right.

Each group is logged (alembic.runtime.migration) by table, ids and the id it repeats.
Nothing is deleted.

DOWNGRADE drops the keys, hashes and voids. The raw constraint is restored, so it refuses
to run while two rows share a raw (registry, serial_number), naming them. The older code
has no void: a voided credit is live again, applied to no run, and a voided removal is
live again and counted; each is logged.
"""
import hashlib
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '6a0c3e1d9b42'
down_revision: Union[str, None] = 'd41c7a9e2b10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

LIVE = "voided_at IS NULL"
SERIAL_INDEX = "uq_credit_live_serial_key"
CREDIT_SUBMISSION_INDEX = "uq_credit_live_submission"
REMOVAL_SUBMISSION_INDEX = "uq_removal_live_submission"
VOID_COLUMNS = ("voided_at", "void_reason", "voided_actor", "voided_actor_user_id")


# --- identity as this revision defines it (services/credit_identity.py, cc-v1 / rr-v1) ----

def _key(value):
    if value is None:
        return None
    text = unicodedata.normalize(
        "NFKC", unicodedata.normalize("NFKC", str(value)).casefold())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    key = re.sub(r"\s+", " ", text).strip()
    return key or None


def _number(value):
    return None if value is None else repr(float(value))


def _flag(value):
    return None if value is None else bool(value)


def _day(value):
    if value is None:
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return text or None


def _digest(parts) -> str:
    blob = json.dumps(parts, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def credit_hash(r) -> str:
    return _digest(["cc-v1", r["organisation_id"], _key(r["registry"]), _key(r["project_id"]),
                    r["vintage_year"], _number(r["quantity_tco2e"]), r["credit_type"],
                    _flag(r["ccp_approved"]), _key(r["vcmi_claim"])])


REMOVAL_FIELDS = (
    "reporting_period_id", "entity_id", "record_kind", "reverses_record_id",
    "removal_category", "method", "scope", "quantity_tco2e", "quantification_method",
    "storage_medium", "expected_durability_years", "monitoring_period_years",
    "attribute_retained", "credit_registry", "credit_serial_if_sold", "uncertainty_pct",
    "buffer_pct", "vintage_year", "as_of_date")
_KEYED = ("method", "storage_medium", "credit_registry", "credit_serial_if_sold")
_FLOATS = ("quantity_tco2e", "uncertainty_pct", "buffer_pct")


def removal_hash(r) -> str:
    parts = ["rr-v1", r["organisation_id"]]
    for name in REMOVAL_FIELDS:
        v = r[name]
        if name in _KEYED:
            v = _key(v)
        elif name in _FLOATS:
            v = _number(v)
        elif name == "attribute_retained":
            v = _flag(v)
        elif name == "as_of_date":
            v = _day(v)
        parts.append(v)
    return _digest(parts)


# --- the backfill ---------------------------------------------------------------------------

def _void_reason(r, kept_id, kept_org) -> str:
    whose = (f"credit id {kept_id}, registered first" if kept_org == r["organisation_id"]
             else "an earlier entry, registered first by another organisation")
    return (f"voided by database migration {revision}, not by a person: registry "
            f"{r['registry']!r} serial {r['serial_number']!r} is the credit already held "
            f"as {whose}. A registry issues each serial once, so the database now keeps "
            f"one live entry per registry serial however it is typed. A retirement "
            f"recorded on this entry is kept; the run it was applied to is kept as "
            f"voided_applied_to_run_id and no longer counts it.")


def _key_credits(bind, now: str) -> None:
    rows = bind.execute(sa.text(
        "SELECT id, organisation_id, registry, project_id, serial_number, vintage_year, "
        "quantity_tco2e, credit_type, ccp_approved, vcmi_claim FROM carbon_credits "
        "ORDER BY id")).mappings().all()
    first_serial, first_hash, voided, unhashed = {}, {}, [], []
    for r in rows:
        reg, ser, h = _key(r["registry"]), _key(r["serial_number"]), None
        if ser is None:
            h = credit_hash(r)
            if (r["organisation_id"], h) in first_hash:
                unhashed.append((r["id"], first_hash[(r["organisation_id"], h)]))
                h = None
            else:
                first_hash[(r["organisation_id"], h)] = r["id"]
        bind.execute(sa.text(
            "UPDATE carbon_credits SET registry_key = :reg, serial_key = :ser, "
            "submission_hash = :h WHERE id = :id"),
            {"reg": reg, "ser": ser, "h": h, "id": r["id"]})
        if ser is None or reg is None:
            continue
        kept = first_serial.setdefault((reg, ser), (r["id"], r["organisation_id"]))
        if kept[0] != r["id"]:
            bind.execute(sa.text(
                "UPDATE carbon_credits SET voided_at = :now, void_reason = :why, "
                "voided_actor = 'engine', voided_actor_user_id = NULL, "
                "voided_applied_to_run_id = applied_to_run_id, applied_to_run_id = NULL "
                "WHERE id = :id"),
                {"now": now, "why": _void_reason(r, *kept), "id": r["id"]})
            voided.append((r["id"], kept[0]))
    if voided:
        log.info("carbon_credits: voided %d entr(ies) repeating an older entry's registry "
                 "serial (id repeats id: %s); none deleted", len(voided),
                 ", ".join(f"{i} repeats {k}" for i, k in voided))
    if unhashed:
        log.info("carbon_credits: %d credit(s) with no serial repeat an older one field for "
                 "field (id repeats id: %s); left counted, with no submission hash",
                 len(unhashed), ", ".join(f"{i} repeats {k}" for i, k in unhashed))


def _key_removals(bind) -> None:
    rows = bind.execute(sa.text(
        "SELECT id, organisation_id, " + ", ".join(REMOVAL_FIELDS)
        + " FROM removal_records ORDER BY id")).mappings().all()
    first, unhashed = {}, []
    for r in rows:
        h = removal_hash(r)
        if (r["organisation_id"], h) in first:
            unhashed.append((r["id"], first[(r["organisation_id"], h)]))
            continue
        first[(r["organisation_id"], h)] = r["id"]
        bind.execute(sa.text("UPDATE removal_records SET submission_hash = :h WHERE id = :id"),
                     {"h": h, "id": r["id"]})
    if unhashed:
        log.info("removal_records: %d record(s) repeat an older one field for field (id "
                 "repeats id: %s); left counted, with no submission hash", len(unhashed),
                 ", ".join(f"{i} repeats {k}" for i, k in unhashed))


def _void_columns():
    return [sa.Column("voided_at", sa.String(), nullable=True),
            sa.Column("void_reason", sa.Text(), nullable=True),
            sa.Column("voided_actor", sa.String(), nullable=True),
            sa.Column("voided_actor_user_id", sa.Integer(), nullable=True)]


def upgrade() -> None:
    # SQLite cannot drop a table constraint in place -> batch (copy-and-move) mode. No
    # table references carbon_credits, so the copy is safe with foreign keys on.
    with op.batch_alter_table('carbon_credits') as batch:
        batch.add_column(sa.Column("registry_key", sa.String(), nullable=True))
        batch.add_column(sa.Column("serial_key", sa.String(), nullable=True))
        batch.add_column(sa.Column("submission_hash", sa.String(), nullable=True))
        for column in _void_columns():
            batch.add_column(column)
        batch.add_column(sa.Column("voided_applied_to_run_id", sa.Integer(), nullable=True))
        batch.drop_constraint('uq_credit_registry_serial', type_='unique')
    # removal_records is referenced (run_removal_lines, its own reversals): columns are
    # added in place, never by copying the table.
    op.add_column("removal_records", sa.Column("submission_hash", sa.String(), nullable=True))
    for column in _void_columns():
        op.add_column("removal_records", column)

    bind = op.get_bind()
    _key_credits(bind, datetime.now(timezone.utc).isoformat())
    _key_removals(bind)

    where = dict(sqlite_where=sa.text(LIVE), postgresql_where=sa.text(LIVE))
    op.create_index(SERIAL_INDEX, 'carbon_credits', ['registry_key', 'serial_key'],
                    unique=True, **where)
    op.create_index(CREDIT_SUBMISSION_INDEX, 'carbon_credits',
                    ['organisation_id', 'submission_hash'], unique=True, **where)
    op.create_index(REMOVAL_SUBMISSION_INDEX, 'removal_records',
                    ['organisation_id', 'submission_hash'], unique=True, **where)


def downgrade() -> None:
    bind = op.get_bind()
    clash = bind.execute(sa.text(
        "SELECT registry, serial_number, MIN(id), MAX(id), COUNT(*) FROM carbon_credits "
        "WHERE serial_number IS NOT NULL GROUP BY registry, serial_number "
        "HAVING COUNT(*) > 1 ORDER BY MIN(id)")).all()
    if clash:
        raise RuntimeError(
            "cannot restore uq_credit_registry_serial: these carbon_credits rows share a raw "
            "(registry, serial_number), which this revision allows once all but one are "
            "voided: " + "; ".join(f"{reg!r} {ser!r} ({n} rows, ids {lo}..{hi})"
                                   for reg, ser, lo, hi, n in clash)
            + ". Nothing was changed. Delete or re-spell the voided ones first, if they "
              "are no longer needed.")
    for table, what in (("carbon_credits", "entr(ies) are live again, applied to no run,"),
                        ("removal_records", "record(s) are live again, and counted,")):
        live_again = [r[0] for r in bind.execute(sa.text(
            f"SELECT id FROM {table} WHERE voided_at IS NOT NULL ORDER BY id"))]
        if live_again:
            log.warning("%s: %d voided %s under the older schema, which has no void (ids "
                        "%s)", table, len(live_again), what, ", ".join(map(str, live_again)))
    op.drop_index(REMOVAL_SUBMISSION_INDEX, table_name='removal_records')
    op.drop_index(CREDIT_SUBMISSION_INDEX, table_name='carbon_credits')
    op.drop_index(SERIAL_INDEX, table_name='carbon_credits')
    for name in ("submission_hash",) + VOID_COLUMNS:
        op.drop_column("removal_records", name)
    with op.batch_alter_table('carbon_credits') as batch:
        batch.create_unique_constraint('uq_credit_registry_serial',
                                       ['registry', 'serial_number'])
        for name in ("registry_key", "serial_key", "submission_hash") + VOID_COLUMNS + (
                "voided_applied_to_run_id",):
            batch.drop_column(name)

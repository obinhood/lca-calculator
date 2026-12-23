"""hourly certificates, grid intensities and deliverability links: one row whatever the
spelling

Revision ID: 9b3e5d7c1a2f
Revises: 91a6b71f09e4
Create Date: 2026-12-23 18:00:00.000000

Each of the three unique keys compared what was typed, and the matcher reads the value
normalised. So one certificate registered as 'EnergyTagCo'/'GC-0001' and again as
'energytagco'/'GC-0001 ' was two rows, both matched; one region-hour's rate published
again as 'gb' replaced the rate in force for every tenant; one pair of regions declared
again as 'de'->'nl' was a second link. The writers now store the normalised value and
refuse a blank one (services.hourly_certificate_register). This revision makes the rows
already stored hold to the same rule:

granular_certificates
    issuer and certificate_ref composed (Unicode NFC: 'É' stored as one code point or as
    'E' and a combining accent is one text) and stripped of surrounding whitespace, and
    grid_region stripped and upper case, as the writer now stores them; then
    uq_gc_issuer_lower_ref, UNIQUE (lower(issuer), certificate_ref). uq_gc_issuer_ref
    stays: the new index implies it, and dropping a table constraint rebuilds the table
    on SQLite.
hourly_grid_intensities
    grid_region stripped and upper case (hourly_inputs._region), so that
    uq_hourly_intensity_region_hour_source holds over the region the matcher reads.
deliverability_links
    from_region and to_region likewise, so that uq_deliverability_pair does.
granular_certificate_withdrawals (new)
    What a certificate withdrawn from the register was, who withdrew it and why: POST
    /hourly/certificates/{id}/withdraw writes one, and so does this upgrade. TENANT_DIRECT
    and exported.

ROWS THAT COLLIDE ONCE NORMALISED ARE REAL DUPLICATES
Grouped by the key normalised as the index compares it (the issuer by the database's
own lower()), each group keeps its EARLIEST row (the lowest id). The later rows are
reported, never deleted in silence:
  * a later certificate is moved to granular_certificate_withdrawals under its own
    organisation, actor 'engine', with a reason naming the copy it duplicated (by id when
    that copy is the same organisation's; another organisation's is named as such, not
    by id), retired_for_period_id kept if it was retired; and the log names every id
    moved and kept. Its organisation's hourly report no longer counts it: it was the
    same certificate counted again. A retirement is its organisation's claim: when the
    row kept is unretired and a later copy of the SAME organisation is retired, the row
    kept takes that retirement (the earliest such copy's period and time), and the log
    and the copy's record say so. Another organisation's retirement is never carried,
    its period being that organisation's; nor is a later one over the kept row's own.
  * a later grid intensity or deliverability link is deleted, and the log names each one
    (id, its spelling, its figures or basis) beside the row kept. For an intensity the
    rate in force for that region-hour reverts to the first publication of that source
    and version: a later one under another spelling was the duplicate the key should
    have refused, and the way to change a rate is to publish a new version.
A blank region (a certificate's or a link's) or an identity holding a character that does
not print is left as it is and named in the log: the writers refuse them now, and which
region or identity was meant is not known here.

The downgrade drops uq_gc_issuer_lower_ref and granular_certificate_withdrawals, with
every withdrawal record (the earlier schema has no place for one), and restores no row
this upgrade removed and no spelling it normalised.
"""
import logging
import unicodedata
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9b3e5d7c1a2f'
down_revision: Union[str, None] = '91a6b71f09e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

CERT_INDEX = "uq_gc_issuer_lower_ref"
WITHDRAWALS = "granular_certificate_withdrawals"
_CERT_COLUMNS = ("id", "organisation_id", "issuer", "certificate_ref", "production_start",
                 "production_end", "kwh", "technology", "grid_region",
                 "production_device_id", "kg_co2e_per_kwh", "retired_at",
                 "retired_for_period_id", "created_at")


def _region(value) -> str:
    return (value or "").strip().upper()


def _identity(value) -> str:
    """An issuer or reference as the writer stores it (hourly_certificate_register.
    identity_part): composed, then stripped."""
    return unicodedata.normalize("NFC", value or "").strip()


def _ids(rows) -> str:
    return ", ".join(str(r.id) for r in rows)


def _groups(rows, key) -> dict:
    out = {}
    for r in sorted(rows, key=lambda r: r.id):
        out.setdefault(key(r), []).append(r)
    return out


def _delete(bind, table: str, ids: list) -> None:
    delete = sa.text(f"DELETE FROM {table} WHERE id IN :ids").bindparams(
        sa.bindparam("ids", expanding=True))
    for i in range(0, len(ids), 500):
        bind.execute(delete, {"ids": ids[i:i + 500]})


def _claim(r, kept, held, carry) -> str:
    """What became of later copy `r`'s retirement, for its withdrawal record: `held` is
    the row whose retirement the kept row now carries, `carry` the copy it came from."""
    p = r.retired_for_period_id
    if p is None:
        return ""
    if r is carry:
        return (f" Its retirement against period {p}, this organisation's claim, is "
                f"carried to id {kept.id}.")
    if r.organisation_id != kept.organisation_id:
        return (f" Its retirement against period {p} is not kept: the certificate is "
                f"another organisation's.")
    if p == held.retired_for_period_id:
        return f" Id {kept.id} is retired against period {p} too: that claim stands, once."
    return (f" Its retirement against period {p} is not kept: id {kept.id} is retired "
            f"against period {held.retired_for_period_id}, and one certificate is retired "
            f"once.")


def _create_withdrawals() -> None:
    op.create_table(
        WITHDRAWALS,
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('certificate_id', sa.Integer(), nullable=False),
        sa.Column('issuer', sa.String(), nullable=False),
        sa.Column('certificate_ref', sa.String(), nullable=False),
        sa.Column('production_start', sa.String(), nullable=False),
        sa.Column('production_end', sa.String(), nullable=False),
        sa.Column('kwh', sa.Float(), nullable=False),
        sa.Column('technology', sa.String(), nullable=True),
        sa.Column('grid_region', sa.String(), nullable=False),
        sa.Column('production_device_id', sa.String(), nullable=True),
        sa.Column('kg_co2e_per_kwh', sa.Float(), nullable=True),
        sa.Column('registered_at', sa.String(), nullable=True),
        sa.Column('retired_for_period_id', sa.Integer(), nullable=True),
        sa.Column('retired_at', sa.String(), nullable=True),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('actor', sa.String(), nullable=False),
        sa.Column('actor_user_id', sa.Integer(), nullable=True),
        sa.Column('withdrawn_at', sa.String(), nullable=False),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_granular_certificate_withdrawals_organisation_id', WITHDRAWALS,
                    ['organisation_id'])


def _certificates(bind) -> None:
    rows = list(bind.execute(sa.text(
        f"SELECT {', '.join(_CERT_COLUMNS)} FROM granular_certificates")))
    lower = {v: bind.execute(sa.text("SELECT lower(:v)"), {"v": v}).scalar()
             for v in {_identity(r.issuer) for r in rows}}
    groups = _groups(rows, lambda r: (lower[_identity(r.issuer)],
                                      _identity(r.certificate_ref)))
    now = datetime.now(timezone.utc).isoformat()
    insert = sa.text(
        f"INSERT INTO {WITHDRAWALS} (organisation_id, certificate_id, issuer, "
        "certificate_ref, production_start, production_end, kwh, technology, grid_region, "
        "production_device_id, kg_co2e_per_kwh, registered_at, retired_for_period_id, "
        "retired_at, reason, actor, actor_user_id, withdrawn_at) VALUES (:org, :id, "
        ":issuer, :ref, :start, :end, :kwh, :tech, :region, :device, :kg, :created, "
        ":period, :retired_at, :reason, 'engine', NULL, :now)")
    copies, carried, retirement = [], [], {}
    for kept, *later in groups.values():
        carry = None if kept.retired_for_period_id is not None else next(
            (r for r in later if r.organisation_id == kept.organisation_id
             and r.retired_for_period_id is not None), None)
        if carry is not None:
            carried.append((carry, kept))
        held = kept if carry is None else carry
        retirement[kept.id] = (held.retired_for_period_id, held.retired_at)
        for r in later:
            same = r.organisation_id == kept.organisation_id
            whose = (f"id {kept.id}, {kept.issuer!r}/{kept.certificate_ref!r}, registered "
                     f"earlier by this organisation" if same
                     else "one registered earlier by another organisation")
            claim = _claim(r, kept, held, carry)
            bind.execute(insert, {
                "org": r.organisation_id, "id": r.id, "issuer": r.issuer,
                "ref": r.certificate_ref, "start": r.production_start,
                "end": r.production_end, "kwh": r.kwh, "tech": r.technology,
                "region": r.grid_region, "device": r.production_device_id,
                "kg": r.kg_co2e_per_kwh, "created": r.created_at,
                "period": r.retired_for_period_id, "retired_at": r.retired_at,
                "reason": (f"Withdrawn by migration {revision}: the same certificate as "
                           f"{whose}, under another spelling of its issuer or reference "
                           f"({r.issuer!r}/{r.certificate_ref!r}). One certificate is "
                           f"counted once, so the earliest registration is kept.{claim}"),
                "now": now})
            copies.append((r, kept))
    _delete(bind, "granular_certificates", [r.id for r, _ in copies])
    update = sa.text("UPDATE granular_certificates SET issuer = :i, certificate_ref = :c, "
                     "grid_region = :g, retired_for_period_id = :p, retired_at = :at "
                     "WHERE id = :id")
    for kept, *_ in groups.values():
        norm = (_identity(kept.issuer), _identity(kept.certificate_ref),
                _region(kept.grid_region), *retirement[kept.id])
        if norm != (kept.issuer, kept.certificate_ref, kept.grid_region,
                    kept.retired_for_period_id, kept.retired_at):
            bind.execute(update, dict(zip(("i", "c", "g", "p", "at"), norm), id=kept.id))
    op.create_index(CERT_INDEX, 'granular_certificates',
                    [sa.text('lower(issuer)'), 'certificate_ref'], unique=True)
    if copies:
        log.warning(
            "granular_certificates: moved %d certificate(s) registered again under another "
            "spelling to %s and deleted them, keeping the earliest of each: %s", len(copies),
            WITHDRAWALS, "; ".join(
                f"id {r.id} (organisation {r.organisation_id}, {r.issuer!r}/"
                f"{r.certificate_ref!r}, {r.kwh} kWh"
                + (f", retired for period {r.retired_for_period_id}"
                   if r.retired_for_period_id is not None else "")
                + f") duplicated id {k.id} (organisation {k.organisation_id})"
                for r, k in copies))
    if carried:
        log.warning(
            "granular_certificates: carried %d retirement(s) of a later copy to the "
            "registration kept, in the same organisation: %s", len(carried), "; ".join(
                f"id {r.id}'s against period {r.retired_for_period_id} to id {k.id}"
                for r, k in carried))
    blank = [kept for kept, *_ in groups.values()
             if not _identity(kept.issuer) or not _identity(kept.certificate_ref)
             or not _region(kept.grid_region)
             or not (_identity(kept.issuer) + _identity(kept.certificate_ref)).isprintable()]
    if blank:
        log.warning(
            "granular_certificates: %d certificate(s) with a blank issuer, reference or "
            "grid_region, or an identity holding a character that does not print, left as "
            "they are (POST /hourly/certificates refuses them now; withdraw and register "
            "them again): ids %s", len(blank), _ids(blank))


def _intensities(bind) -> None:
    rows = list(bind.execute(sa.text(
        "SELECT id, grid_region, hour_start, source, version, kg_co2e_per_kwh_average, "
        "kg_co2e_per_kwh_residual FROM hourly_grid_intensities")))
    groups = _groups(rows, lambda r: (_region(r.grid_region), r.hour_start, r.source,
                                      r.version))
    copies = [(r, kept) for kept, *later in groups.values() for r in later]
    _delete(bind, "hourly_grid_intensities", [r.id for r, _ in copies])
    update = sa.text("UPDATE hourly_grid_intensities SET grid_region = :g WHERE id = :id")
    for kept, *_ in groups.values():
        if _region(kept.grid_region) != kept.grid_region:
            bind.execute(update, {"g": _region(kept.grid_region), "id": kept.id})
    if copies:
        log.warning(
            "hourly_grid_intensities: deleted %d rate(s) published again under another "
            "spelling of their region, keeping the earliest of each, now the rate in force "
            "for that source and version (publish a new version to change one): %s",
            len(copies), "; ".join(
                f"id {r.id} ({r.grid_region!r}, {r.hour_start}, source {r.source!r} "
                f"version {r.version!r}: average {r.kg_co2e_per_kwh_average}, residual "
                f"{r.kg_co2e_per_kwh_residual}) duplicated id {k.id} (average "
                f"{k.kg_co2e_per_kwh_average}, residual {k.kg_co2e_per_kwh_residual})"
                for r, k in copies))
    blank = [kept for kept, *_ in groups.values() if not _region(kept.grid_region)]
    if blank:
        log.warning("hourly_grid_intensities: %d rate(s) with a blank grid_region left as "
                    "they are: ids %s", len(blank), _ids(blank))


def _links(bind) -> None:
    rows = list(bind.execute(sa.text(
        "SELECT id, organisation_id, from_region, to_region, basis "
        "FROM deliverability_links")))
    groups = _groups(rows, lambda r: (r.organisation_id, _region(r.from_region),
                                      _region(r.to_region)))
    copies = [(r, kept) for kept, *later in groups.values() for r in later]
    _delete(bind, "deliverability_links", [r.id for r, _ in copies])
    update = sa.text("UPDATE deliverability_links SET from_region = :f, to_region = :t "
                     "WHERE id = :id")
    for kept, *_ in groups.values():
        norm = (_region(kept.from_region), _region(kept.to_region))
        if norm != (kept.from_region, kept.to_region):
            bind.execute(update, {"f": norm[0], "t": norm[1], "id": kept.id})
    if copies:
        # The basis is a code; the rationale is narrative, and stays out of the log.
        log.warning(
            "deliverability_links: deleted %d link(s) declared again under another "
            "spelling of their regions, keeping the earliest of each: %s", len(copies),
            "; ".join(f"id {r.id} (organisation {r.organisation_id}, {r.from_region!r} -> "
                      f"{r.to_region!r}, basis {r.basis!r}) duplicated id {k.id} (basis "
                      f"{k.basis!r})" for r, k in copies))
    odd = [kept for kept, *_ in groups.values()
           if not _region(kept.from_region) or not _region(kept.to_region)
           or _region(kept.from_region) == _region(kept.to_region)]
    if odd:
        log.warning("deliverability_links: %d link(s) from or to a blank region, or from a "
                    "region to itself, left as they are (POST /hourly/deliverability_links "
                    "refuses them now): ids %s", len(odd), _ids(odd))


def upgrade() -> None:
    bind = op.get_bind()
    _create_withdrawals()
    _certificates(bind)
    _intensities(bind)
    _links(bind)


def downgrade() -> None:
    # Restores no row the upgrade removed and no spelling it normalised.
    op.drop_index(CERT_INDEX, table_name='granular_certificates')
    op.drop_index('ix_granular_certificate_withdrawals_organisation_id',
                  table_name=WITHDRAWALS)
    op.drop_table(WITHDRAWALS)

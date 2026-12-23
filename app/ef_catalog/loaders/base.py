"""Emission-factor loader framework.

Source adapters parse a published EF file into normalised ``FactorRow``s; the
loader inserts them under a pinned ``source`` + ``version`` and — because the
inventory is immutable and version-pinned — marks an OLDER vintage of each
matching platform factor as superseded, so the resolver (which excludes
superseded rows) picks the newest automatically without ever mutating a factor
in place. Which row is older is decided by vintage (year, then version), never
by the order the files happened to be loaded in.
"""
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ...models import EmissionFactor, FactorGasMass, factor_visible_to
from ...services.gwp import COLUMN_BACKED_GASES, is_known_gas
from ...services.pact_factor import PACT_FACTOR_SOURCE

# Key that identifies "the same factor across versions" for supersession.
_KEY = ("category", "subcategory", "geography", "unit", "gwp_set")

# A version tag with a DEFINED order: integers joined by ".", "-" or "_", with an
# optional leading "v" ("2024", "2024.1", "v1.3"). Any other tag has no order.
_ORDERABLE_VERSION = re.compile(r"^[vV]?(\d+(?:[._-]\d+)*)$")


def refuse_reserved_source(source: Optional[str]) -> None:
    """Raise if ``source`` is the label reserved for tenant-owned factors.

    services/pact_factor.materialise writes each tenant's supplier footprints under
    ``PACT_FACTOR_SOURCE``, and usable_factor_clause prices a row with that label only
    while its tenant holds the footprint. A platform load under the same label stores
    rows that price for nobody, and its supersede lookup would reach the tenants'
    own rows. Every operator entry point (load_factors, refresh_source) calls this.
    """
    if (source or "").strip().upper() == PACT_FACTOR_SOURCE.upper():
        raise ValueError(
            f"source name {source!r} is reserved: {PACT_FACTOR_SOURCE} labels the supplier "
            f"footprints a tenant materialises, never an operator catalogue load")


def _version_order(version: Optional[str]) -> Optional[Tuple[int, ...]]:
    """The sortable form of a version tag, or None when the tag has no defined order."""
    m = _ORDERABLE_VERSION.match((version or "").strip())
    if m is None:
        return None
    parts = [int(p) for p in re.split(r"[._-]", m.group(1))]
    while len(parts) > 1 and parts[-1] == 0:        # "2024.0" is "2024"
        parts.pop()
    return tuple(parts)


def _supersede_target(session: Session, source: str, version: str, r: "FactorRow"):
    """(the live platform row ``r`` supersedes or None, a conflict message or None).

    Candidates are the LIVE platform rows of the same source and key under another
    version. A candidate of an earlier year is older; one of a later year is newer
    and stays live (the resolver's newest-year order prefers it). Within one year
    the version order decides — and where it cannot (a tag with no order, or a
    back-fill behind a newer live version), the row is a conflict: left live beside
    the other, the resolver would price whichever row was loaded LAST.
    """
    superseded = session.query(EmissionFactor.supersedes_id).filter(
        EmissionFactor.supersedes_id.isnot(None))
    live = session.query(EmissionFactor).filter(
        factor_visible_to(None),        # platform rows only: never a tenant's own factor
        EmissionFactor.source == source,
        EmissionFactor.version != version,
        EmissionFactor.category == r.category,
        EmissionFactor.subcategory == r.subcategory,
        EmissionFactor.geography == r.geography,
        EmissionFactor.unit == r.unit,
        EmissionFactor.gwp_set == r.gwp_set,
        ~EmissionFactor.id.in_(superseded),
    ).all()
    year, order = int(r.year or 0), _version_order(version)
    older = []
    for p in live:
        p_year = int(p.year or 0)
        if p_year < year:
            older.append(p)
        elif p_year == year:
            p_order = _version_order(p.version)
            if order is None or p_order is None or order == p_order:
                return None, (f"{r.category}/{r.subcategory or '-'} {r.geography} {r.unit}: "
                              f"version {version!r} has no defined order against the live "
                              f"version {p.version!r} of the same year ({year})")
            if order < p_order:
                return None, (f"{r.category}/{r.subcategory or '-'} {r.geography} {r.unit}: "
                              f"version {p.version!r} of the same year ({year}) is already "
                              f"live and newer than {version!r}")
            older.append(p)
    if not older:
        return None, None
    return max(older, key=lambda p: (int(p.year or 0), _version_order(p.version) or (),
                                     p.id)), None


def _gas_masses_ok(gas_masses: Optional[Dict[str, float]]) -> bool:
    """True if every entry is a loadable (gas, mass) pair.

    Fail-closed, for the same reason the aggregate ``value`` is checked: a factor
    carrying an unknown gas identity would raise at CALCULATION time — after the
    catalog was accepted — and a negative or non-finite mass would either net a
    removal into the gross total or poison every line using the factor. Rejecting
    the row at load time puts the failure where an operator can see and fix it.
    """
    import math
    for gas, kg in (gas_masses or {}).items():
        if not gas or gas in COLUMN_BACKED_GASES or not is_known_gas(gas):
            return False
        try:
            m = float(kg)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(m) or m < 0:
            return False
    return True


@dataclass
class FactorRow:
    category: str
    subcategory: str
    unit: str
    value: float
    geography: str = "Global"
    year: int = 0
    gwp_set: str = "AR6"
    kg_co2: Optional[float] = None
    kg_ch4: Optional[float] = None
    kg_n2o: Optional[float] = None
    ch4_origin: Optional[str] = None
    method_type: str = "average_data"
    lca_boundary: Optional[str] = None
    base_year: Optional[int] = None
    price_basis: Optional[str] = None
    # Masses (kg of ACTUAL GAS per activity unit) for every gas WITHOUT a dedicated
    # column: the HFCs, PFCs, SF6 and NF3 that complete the Kyoto basket, plus
    # refrigerant blends by name. Keys are services/gwp.py gas identities. An EMPTY
    # dict means "this source published no other gases"; it is not interchangeable
    # with a gas mapped to 0.0, which means "published, and zero".
    gas_masses: Dict[str, float] = field(default_factory=dict)
    # Biogenic CO2, kg per activity unit: reported SEPARATELY from the scopes (ISO 14067)
    # and never part of ``value``. None means the source published none, which for a
    # biogenic fuel leaves a run's pool NOT DETERMINED (services/biogenic), never 0.
    kg_co2_biogenic: Optional[float] = None


def load_factors(session: Session, rows: List[FactorRow], source: str, version: str,
                 supersede: bool = True) -> dict:
    """Insert ``rows`` under (source, version); supersede matching OLDER vintages.

    Returns a summary. Fail-closed on obviously bad values (non-finite/negative
    factor values are skipped and counted) rather than poisoning the catalog.

    Supersession compares VINTAGES, so the order files are loaded in never decides
    which figure is live: a row supersedes the newest live platform row of the same
    source and key that is older than it (an earlier year, or the same year under a
    lower version). A back-fill of an earlier year supersedes nothing newer: both
    stay live and the resolver's newest-year order picks the newer one. A same-year
    row that cannot be placed after the live one (a version with no defined order,
    or one older than the live version) is refused — ValueError, nothing written —
    because the resolver would otherwise price whichever was loaded last. Tenant
    rows are never candidates, and the label reserved for them is refused outright.

    A row's ``gas_masses`` become ``FactorGasMass`` association rows, which is how
    every gas without a dedicated column (HFCs, PFCs, SF6, NF3) reaches the engine.
    Those are validated on the SAME fail-closed principle as ``value``: an unknown
    gas identity, or a non-finite/negative mass, skips the whole row rather than
    loading a factor whose F-gas component would silently evaluate to zero or net a
    removal into the gross total. A row's ``kg_co2_biogenic`` is checked the same way:
    a non-finite or negative figure skips the row rather than poisoning the separate pool
    or netting an uptake into it.
    """
    import math
    refuse_reserved_source(source)
    accepted, skipped = [], 0
    for r in rows:
        if r.value is None or not math.isfinite(r.value) or r.value < 0:
            skipped += 1
            continue
        if not _gas_masses_ok(r.gas_masses):
            skipped += 1
            continue
        if r.kg_co2_biogenic is not None and (not math.isfinite(r.kg_co2_biogenic)
                                              or r.kg_co2_biogenic < 0):
            skipped += 1
            continue
        accepted.append(r)

    # Decide every supersession BEFORE writing, so a refused load writes nothing.
    targets, conflicts = [], []
    for r in accepted:
        target, conflict = (_supersede_target(session, source, version, r)
                            if supersede else (None, None))
        targets.append(target)
        if conflict:
            conflicts.append(conflict)
    if conflicts:
        shown = "; ".join(conflicts[:5]) + (f"; and {len(conflicts) - 5} more"
                                            if len(conflicts) > 5 else "")
        raise ValueError(
            f"{source} version {version!r}: {len(conflicts)} row(s) cannot "
            f"be ordered after the live factor of the same year, and left live beside it "
            f"the resolver would price whichever was loaded last ({shown}). Load it under "
            f"a version tag that sorts after the live one (e.g. 2024.1 after 2024)")

    added = []
    for r, target in zip(accepted, targets):
        ef = EmissionFactor(
            source=source, version=version, geography=r.geography, year=r.year,
            category=r.category, subcategory=r.subcategory, unit=r.unit,
            gwp_set=r.gwp_set, value=r.value, kg_co2=r.kg_co2, kg_ch4=r.kg_ch4,
            kg_n2o=r.kg_n2o, ch4_origin=r.ch4_origin, method_type=r.method_type,
            lca_boundary=r.lca_boundary, base_year=r.base_year, price_basis=r.price_basis,
            kg_co2_biogenic=r.kg_co2_biogenic)
        for gas, kg in (r.gas_masses or {}).items():
            ef.gas_masses.append(FactorGasMass(gas=gas, kg_per_unit=float(kg)))
        if target is not None:
            ef.supersedes_id = target.id
        session.add(ef)
        added.append(ef)
    n_superseded = sum(1 for ef in added if ef.supersedes_id is not None)

    session.commit()
    return {"source": source, "version": version,
            "added": len(added), "skipped": skipped, "superseded": n_superseded}

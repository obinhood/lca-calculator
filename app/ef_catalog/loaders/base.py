"""Emission-factor loader framework.

Source adapters parse a published EF file into normalised ``FactorRow``s; the
loader inserts them under a pinned ``source`` + ``version`` and — because the
inventory is immutable and version-pinned — marks an OLDER vintage of each
matching platform factor as superseded, so the resolver (which excludes
superseded rows) picks the newest automatically without ever mutating a factor
in place. Which row is older is decided by vintage (year, then version), never
by the order the files happened to be loaded in; and two loads of one source in
flight at once run one after the other, so neither writes on a look the other
has made stale.
"""
import hashlib
import math
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List, NamedTuple, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from ...models import EmissionFactor, FactorGasMass, factor_visible_to
from ...services.calc_method import AVERAGE_DATA, METHODS, method_of
from ...services.gwp import COLUMN_BACKED_GASES, is_known_gas
from ...services.pact_factor import PACT_FACTOR_SOURCE

# Key that identifies "the same factor across versions" for supersession.
_KEY = ("category", "subcategory", "geography", "unit", "gwp_set")

# A version tag with a DEFINED order: integers joined by ".", "-" or "_", with an
# optional leading "v" ("2024", "2024.1", "v1.3"). Any other tag has no order.
_ORDERABLE_VERSION = re.compile(r"^[vV]?(\d+(?:[._-]\d+)*)$")
ORDERABLE_VERSIONS = ("integers joined by '.', '-' or '_', optionally after a 'v' "
                      "(e.g. '2024', '2024.1', 'v1.3')")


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


def refuse_unorderable_version(version: Optional[str]) -> None:
    """Raise unless ``version`` has a defined order.

    A row supersedes the live row of its key that it is NEWER than, and within one year
    only the version says which is newer. A tag with no order ("2024-final", "operator-1")
    could never be placed before or after the next load of its year, so it is refused
    before anything is fetched or written: by load_factors whether or not it supersedes,
    and by refresh_source, a dry run included. A tag loaded before this rule keeps the
    place insertion order gave it (``_supersede_target``).
    """
    if _version_order(version) is None:
        raise ValueError(
            f"version {version!r} has no defined order, so no later load of the same year "
            f"could be placed before or after it. Use {ORDERABLE_VERSIONS}")


# Why a row cannot be placed against the live factor of its key, or beside another row.
_OLDER, _SAME, _UNDATED, _REPEATED = "older", "same", "undated", "repeated"


def _vintage(p: EmissionFactor) -> tuple:
    """Sort key of a live row: year, then version order (a tag with none first), then id."""
    return int(p.year or 0), _version_order(p.version) or (), p.id


def _supersede_target(session: Session, source: str, version: str,
                      order: Tuple[int, ...], r: "FactorRow"):
    """(the live platform row ``r`` supersedes or None, (kind, what, live version) or None).

    ``order`` is the sortable form of ``version`` (refuse_unorderable_version has passed
    it). Candidates are the LIVE platform rows of the same source and key, under any
    version: the tag being loaded included, which re-loaded is the same version, not a
    newer one. One of an earlier year is older; one of a later year is newer and stays live
    (the resolver's newest-year order prefers it). Within one year the version order
    decides. Where nothing can decide, the row is a conflict, because left live beside the
    other the resolver would price whichever was loaded LAST, or the newer-year row it
    prefers, so that the load silently changes nothing:

      * ``older``: a version of the same year that sorts AFTER this one is live;
      * ``same``: a version of the same year that sorts alike is live ("v2024" and "2024",
        or "2024" itself);
      * ``undated``: the row has no year (0) and the live row has one.

    A live row with no year is older than a dated one, as the resolver ranks it; rows with
    no year at all are ordered by version alone. A live tag with no order was loaded before
    tags needed one, when every load superseded the one before it; it keeps that place,
    older than any ordered tag of its year, so a correction can still supersede it.
    """
    superseded = session.query(EmissionFactor.supersedes_id).filter(
        EmissionFactor.supersedes_id.isnot(None))
    live = session.query(EmissionFactor).filter(
        factor_visible_to(None),        # platform rows only: never a tenant's own factor
        EmissionFactor.source == source,
        EmissionFactor.category == r.category,
        EmissionFactor.subcategory == r.subcategory,
        EmissionFactor.geography == r.geography,
        EmissionFactor.unit == r.unit,
        EmissionFactor.gwp_set == r.gwp_set,
        ~EmissionFactor.id.in_(superseded),
    ).all()
    label = f"{r.category}/{r.subcategory or '-'} {r.geography} {r.unit}"
    year = int(r.year or 0)
    dated = [p for p in live if int(p.year or 0) > 0]
    if year == 0 and dated:
        p = max(dated, key=_vintage)
        return None, (_UNDATED, f"{label}: {p.version!r} (year {p.year}) is live", p.version)
    older = []
    for p in live:
        p_year = int(p.year or 0)
        if p_year > year:
            continue                        # newer: stays live, and the resolver prefers it
        if p_year == year:
            p_order = _version_order(p.version)
            if p_order is not None and p_order == order:
                return None, (_SAME, f"{label}: {p.version!r} is live", p.version)
            if p_order is not None and p_order > order:
                return None, (_OLDER, f"{label}: {p.version!r} is live", p.version)
        older.append(p)                     # an earlier year, no year, or an older version
    if not older:
        return None, None
    return max(older, key=_vintage), None


_CONFLICTS = {
    _OLDER: ("{n} row(s) are OLDER than the version of the same year already live ({shown}). "
             "That version already supersedes these figures, so there is nothing to load: "
             "loaded under a version that sorts after it, this file's older figures would "
             "replace the newer ones."),
    _SAME: ("{n} row(s) carry a version that sorts the same as the live one of the same year "
            "({shown}). If this file is that version, it is already loaded; if it corrects "
            "it, load it under a version that sorts after the live one (e.g. {example!r})."),
    _REPEATED: ("{n} row(s) repeat the factor and year of an earlier row of this file "
                "({shown}), so which of their figures is the factor would be a guess: give "
                "the file one row per factor and year."),
    _UNDATED: ("{n} row(s) have no year while the live factor of their key has one "
               "({shown}), so they cannot be placed before or after it: loaded, they would "
               "change nothing. Give every row its year (the generic CSV's year column; a "
               "DESNZ file states it in its 'GHG Conversion Factor <year>' header)."),
}


def _conflict_message(source: str, version: str, conflicts: list) -> str:
    """One refusal for a load, each kind of conflict with the way out it has."""
    by_kind: Dict[str, list] = {}
    for kind, what, live_version in conflicts:
        by_kind.setdefault(kind, []).append((what, live_version))
    parts = []
    for kind, items in by_kind.items():
        shown = "; ".join(w for w, _v in items[:3]) + (
            f"; and {len(items) - 3} more" if len(items) > 3 else "")
        parts.append(_CONFLICTS[kind].format(n=len(items), shown=shown,
                                             example=f"{items[0][1]}.1"))
    return (f"{source} version {version!r}: {len(conflicts)} row(s) cannot be placed "
            f"against the live factor of their key, or beside another row of this file, so "
            f"nothing was loaded. " + " ".join(parts))


def _lock_key(source: str) -> int:
    """A stable 64-bit advisory-lock key for one source (Python's hash() is per process)."""
    digest = hashlib.sha256(f"ef_catalog.load_factors:{source}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _hold_the_catalogue(session: Session, source: str) -> bool:
    """Make every other load of ``source`` wait until this one commits or rolls back.
    True when this call BEGAN the transaction holding the lock, which load_factors then
    ends whatever happens, so the lock never outlives the load.

    load_factors decides what each row supersedes by LOOKING at what is live, then writes.
    Two loads in flight at once (an operator's and a scheduled refresh) could each look
    before the other committed: both supersede the same row, both stay live, and the
    resolver prices whichever was inserted last. Taken before the look, this lock makes
    the second load wait, and its look then sees what the first committed.

    SQLite: the transaction is opened IMMEDIATE, as a writer (as database.one_transaction
    does), so a second writer waits for it (sqlite3's busy timeout) and fails loudly past
    it. A connection already in a transaction is left in it, since BEGIN cannot nest: the
    sqlite3 module opens one only before a write, which already holds the write lock. A
    session that has only READ is in SQLAlchemy's transaction but not in sqlite3's, so the
    BEGIN is this call's even then.
    PostgreSQL: an advisory lock keyed on the source, held to the end of the transaction,
    whose look must see what a load that committed while this one waited wrote. So a
    transaction this call begins runs at READ COMMITTED, whatever the database's default:
    at REPEATABLE READ its snapshot is taken by the lock's own statement, before the wait.
    One already open at another level is refused rather than locked to no effect.
    """
    bind = session.get_bind()
    opens = not session.in_transaction() and not (
        isinstance(bind, Connection) and bind.in_transaction())
    if opens and bind.dialect.name == "postgresql":
        conn = session.connection(execution_options={"isolation_level": "READ COMMITTED"})
    else:
        conn = session.connection()
    raw = conn.connection.dbapi_connection
    if isinstance(raw, sqlite3.Connection):
        if raw.in_transaction:
            return False
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        return True
    if conn.dialect.name == "postgresql":
        level = conn.exec_driver_sql("SHOW transaction_isolation").scalar()
        if level != "read committed":
            raise ValueError(
                f"a factor load cannot run in a transaction already open at {level} "
                f"isolation: its look would read the snapshot taken before it waited for "
                f"another load of {source}, and both could supersede one row. Run it in a "
                f"session of its own, as the CLIs do, or at READ COMMITTED")
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _lock_key(source)})
    return opens


def _gas_masses_ok(gas_masses: Optional[Dict[str, float]]) -> bool:
    """True if every entry is a loadable (gas, mass) pair.

    Fail-closed, for the same reason the aggregate ``value`` is checked: a factor
    carrying an unknown gas identity would raise at CALCULATION time — after the
    catalog was accepted — and a negative or non-finite mass would either net a
    removal into the gross total or poison every line using the factor. Rejecting
    the row at load time puts the failure where an operator can see and fix it.
    """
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
    method_type: str = AVERAGE_DATA         # in any spelling services/calc_method reads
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
    # Set by an adapter for a published figure it could not place: nothing is loaded for
    # the row, and load_factors counts it as skipped and reports why.
    skip_reason: Optional[str] = None


def _why_skipped(r: FactorRow) -> Optional[str]:
    """Why ``r`` cannot load (fail-closed on obviously bad values), or None."""
    label = f"{r.category}/{r.subcategory or '-'} {r.geography} {r.unit}"
    if r.skip_reason:
        return r.skip_reason
    if r.value is None or not math.isfinite(r.value) or r.value < 0:
        return f"{label}: value {r.value!r} is not a finite, non-negative number"
    if not _gas_masses_ok(r.gas_masses):
        return f"{label}: a gas mass names no known gas or is not a finite, non-negative number"
    if r.kg_co2_biogenic is not None and (not math.isfinite(r.kg_co2_biogenic)
                                          or r.kg_co2_biogenic < 0):
        return (f"{label}: biogenic CO2 {r.kg_co2_biogenic!r} is not a finite, "
                f"non-negative number")
    if method_of(r.method_type) not in METHODS:
        # Loaded, it priced as a default: no inflation or exchange rate for a spend factor,
        # and the worst reliability score for a supplier's own figure.
        return (f"{label}: method_type {r.method_type!r} is not a calculation method this "
                f"build knows: one of {', '.join(METHODS)}.")
    return None


class LoadPlan(NamedTuple):
    rows: List[FactorRow]                       # the rows that load...
    targets: List[Optional[EmissionFactor]]     # ...and the live row each supersedes
    skip_reasons: List[str]                     # one per row that does not load

    def summary(self, source: str, version: str) -> dict:
        return {"source": source, "version": version, "added": len(self.rows),
                "skipped": len(self.skip_reasons), "skip_reasons": list(self.skip_reasons),
                "superseded": sum(1 for t in self.targets if t is not None)}


def plan_load(session: Session, rows: List[FactorRow], source: str, version: str,
              supersede: bool = True) -> LoadPlan:
    """What load_factors would write for ``rows``, refusing exactly what it refuses.

    Reads the catalogue and writes nothing, so a dry run (refresh_source) previews the
    real load: the same rows skipped, the same supersessions, the same refusal.
    """
    refuse_reserved_source(source)
    refuse_unorderable_version(version)
    order = _version_order(version)
    accepted, reasons = [], []
    for r in rows:
        why = _why_skipped(r)
        if why is None:
            accepted.append(r)
        else:
            reasons.append(why)

    targets, conflicts, planned = [], [], set()
    for r in accepted:
        # Each row is planned against the catalogue as it was before the load, so a second
        # row of one factor and year would supersede the same live row as the first, and
        # both would stay live. Superseding or not, which of the two is the factor is a guess.
        factor = tuple(getattr(r, k) for k in _KEY) + (int(r.year or 0),)
        if factor in planned:
            conflicts.append((_REPEATED, f"{r.category}/{r.subcategory or '-'} {r.geography} "
                                         f"{r.unit} ({r.year or 'no year'})", None))
            continue
        planned.add(factor)
        target, conflict = (_supersede_target(session, source, version, order, r)
                            if supersede else (None, None))
        targets.append(target)
        if conflict:
            conflicts.append(conflict)
    if conflicts:
        raise ValueError(_conflict_message(source, version, conflicts))
    return LoadPlan(accepted, targets, reasons)


def load_factors(session: Session, rows: List[FactorRow], source: str, version: str,
                 supersede: bool = True) -> dict:
    """Insert ``rows`` under (source, version); supersede matching OLDER vintages.

    Returns a summary. Fail-closed on obviously bad values (non-finite/negative
    factor values are skipped and counted, each with its reason) rather than poisoning
    the catalog.

    Supersession compares VINTAGES, so the order files are loaded in never decides
    which figure is live: a row supersedes the newest live platform row of the same
    source and key that is older than it (an earlier year, or the same year under a
    lower version). A back-fill of an earlier year supersedes nothing newer: both
    stay live and the resolver's newest-year order picks the newer one. A version with
    no defined order is refused outright, and a row that cannot be placed against the
    live one (older than the live version of its year, the same version, or no year at
    all) is refused — ValueError, nothing written — because left live beside it the
    resolver would price whichever was loaded last; so are two rows of one factor and
    year in one load, and a re-load of the live version itself. Tenant rows are never
    candidates, and the label reserved for them is refused outright. The decision and the
    writes run under ``_hold_the_catalogue``, so an overlapping load of the source waits.

    load_factors owns the transaction it runs in: it COMMITS it on success, with whatever
    the session held pending, and on a refusal or any error it rolls back a transaction it
    began, so the lock never outlives the load. To make a load part of larger work that
    lands whole or not at all, run it in database.one_transaction, where its commit only
    releases a savepoint; never inside database.savepoint(), whose outer transaction its
    commit would end.

    A row's ``gas_masses`` become ``FactorGasMass`` association rows, which is how
    every gas without a dedicated column (HFCs, PFCs, SF6, NF3) reaches the engine.
    Those are validated on the SAME fail-closed principle as ``value``: an unknown
    gas identity, or a non-finite/negative mass, skips the whole row rather than
    loading a factor whose F-gas component would silently evaluate to zero or net a
    removal into the gross total. A row's ``kg_co2_biogenic`` is checked the same way:
    a non-finite or negative figure skips the row rather than poisoning the separate pool
    or netting an uptake into it.
    """
    began = _hold_the_catalogue(session, source)
    try:
        plan = plan_load(session, rows, source, version, supersede)
        for r, target in zip(plan.rows, plan.targets):
            ef = EmissionFactor(
                source=source, version=version, geography=r.geography, year=r.year,
                category=r.category, subcategory=r.subcategory, unit=r.unit,
                gwp_set=r.gwp_set, value=r.value, kg_co2=r.kg_co2, kg_ch4=r.kg_ch4,
                kg_n2o=r.kg_n2o, ch4_origin=r.ch4_origin,
                method_type=method_of(r.method_type),
                lca_boundary=r.lca_boundary, base_year=r.base_year,
                price_basis=r.price_basis, kg_co2_biogenic=r.kg_co2_biogenic)
            for gas, kg in (r.gas_masses or {}).items():
                ef.gas_masses.append(FactorGasMass(gas=gas, kg_per_unit=float(kg)))
            if target is not None:
                ef.supersedes_id = target.id
            session.add(ef)
        session.commit()
    except BaseException:
        if began:
            session.rollback()      # a refusal or an error: end the transaction the lock began
        raise
    return plan.summary(source, version)

"""What the sample data is, and how to tell its rows from an organisation's own.

POST /demo/seed (services/demo_seed.py) loads a year of a fictional company's activity,
one metered day with its certificates, and a Scope 3 screen. This module says what
those rows ARE, so that the seed and the check in front of it read one definition of
them.

THE SAMPLE NEVER WRITES ONTO AN ORGANISATION'S OWN DATA. It used to load into any
workspace: an organisation's own electricity and gas were enrolled under the sample's
series keys as the engine, its FY2025 Scope 3 screen was declared with the sample's
justifications, its own fiscal FY2025 was taken for the sample's year, and the sample's
metered day and retired certificates were added beside its own figures. Not all of that
can be kept off the organisation's own data by touching only the sample's rows: a screen
is declared over a whole period, and a period holds every activity the organisation
dated inside it. So the sample loads only into a workspace that holds nothing of its own
(`own_data`), and answers any other with what it holds and nothing loaded.
"""
import re
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    ActivityRecord, Base, GranularCertificate, HourlyLoad, ReportingPeriod,
    Scope3CategoryDeclaration,
)

DEMO_YEAR = 2025
DEMO_REGION = "GB"
DEMO_ISSUER = "EnergyTag (demo)"
GRID_SOURCE, GRID_VERSION = "DEMO", "v1"
SAMPLE_METER = "HQ"
SAMPLE_SOURCE_FILE = "demo"
# An upload's upload_hash is the SHA-256 of its file, so no upload can carry this one.
SAMPLE_UPLOAD_HASH = "demo_seed"
SAMPLE_DECLARED_BY = "demo seed"
# When the sample's screen was declared and its certificates retired.
SAMPLE_SCREENED_AT = f"{DEMO_YEAR + 1}-01-15T00:00:00"

# A representative day. 24 hours of load with a solar-shaped certificate supply,
# which is the shape that makes the point: annual matching would call this 100% clean,
# and hourly matching does not, because the certificates arrive in daylight and the load
# does not stop at night.
LOAD_KWH = [
    40, 38, 36, 35, 35, 38, 52, 68, 82, 90, 94, 96,
    96, 94, 92, 90, 88, 86, 80, 72, 64, 56, 48, 44,
]
CERT_KWH = [
    0, 0, 0, 0, 0, 0, 0, 6, 24, 52, 78, 96,
    104, 98, 80, 54, 26, 6, 0, 0, 0, 0, 0, 0,
]
# Residual mix is always >= the average: uncovered load is priced at the residual, never
# at the grid average, so the two are seeded separately.
AVERAGE, RESIDUAL = 0.19, 0.31


def hour(h: int) -> str:
    return f"{DEMO_YEAR}-06-15T{h:02d}:00:00"


_HOUR_OF = {hour(h): h for h in range(24)}


# --- the periods, the screen, the hourly day ----------------------------------------------

def period_identity(year: int) -> tuple:
    """(label, start, end) of the sample's reporting year `year`."""
    return f"FY{year}", f"{year}-01-01", f"{year}-12-31"


def sample_period(db: Session, organisation_id: int, year: int = DEMO_YEAR):
    """The sample's reporting year `year`: a period with its label AND its dates, never
    one that shares only the label (a fiscal FY2025 holds neither the sample's day nor
    most of its activities). The first, if the organisation made another since."""
    label, start, end = period_identity(year)
    return db.query(ReportingPeriod).filter(
        ReportingPeriod.organisation_id == organisation_id, ReportingPeriod.label == label,
        ReportingPeriod.start_date == start, ReportingPeriod.end_date == end) \
        .order_by(ReportingPeriod.id).first()


def sample_certificates(organisation_id: int, period_id: int) -> dict:
    """{hour: the sample's certificate for that hour}, every column but its reference.
    What the seed writes, and what a certificate must be to be taken for the sample's."""
    return {h: dict(
        organisation_id=organisation_id, issuer=DEMO_ISSUER,
        production_start=hour(h),
        production_end=hour(h + 1) if h < 23 else f"{DEMO_YEAR}-06-16T00:00:00",
        kwh=float(kwh), technology="solar", grid_region=DEMO_REGION,
        production_device_id=None, kg_co2e_per_kwh=0.0,
        retired_at=SAMPLE_SCREENED_AT, retired_for_period_id=period_id)
        for h, kwh in enumerate(CERT_KWH) if kwh > 0}


# A reference the sample has given: the organisation's own (DEMO-ORG<id>-GC-<hour>), and
# the one everyone was given before that.
_REFERENCE = re.compile(r"DEMO-(?:ORG(\d+)-)?GC-(\d\d)")


def sample_certificate_hour(c: GranularCertificate, period_id) -> Optional[int]:
    """The hour `c` is the sample's certificate for, or None: under the sample's issuer
    and one of its references, and every other column the sample's."""
    m = _REFERENCE.fullmatch(c.certificate_ref or "")
    if c.issuer != DEMO_ISSUER or m is None or period_id is None:
        return None
    if m.group(1) is not None and int(m.group(1)) != c.organisation_id:
        return None
    h = int(m.group(2))
    want = sample_certificates(c.organisation_id, period_id).get(h)
    if want is None or any(getattr(c, k) != v for k, v in want.items()):
        return None
    return h


def is_sample_load(r) -> bool:
    """One of the 24 rows of the sample's metered day, exactly as the seed writes it.
    Every other writer stores a source_format (hourly_load_store), and one that
    overwrites a sample row stores its own."""
    h = _HOUR_OF.get(r.hour_start)
    return (h is not None and r.metering_point == SAMPLE_METER and r.entity_id is None
            and r.kwh == float(LOAD_KWH[h]) and r.grid_region == DEMO_REGION
            and r.source_file == SAMPLE_SOURCE_FILE and r.source_format is None
            and r.source_ref is None and r.estimated_kwh is None)


def is_sample_declaration(d: Scope3CategoryDeclaration, period_id) -> bool:
    """One of the sample's Scope 3 screen: the engine's, in the sample's year, or one
    the seed wrote before it stamped an actor (NULL, which no declaration written
    through the API can be). A category the organisation declared again is its own."""
    return (period_id is not None and d.reporting_period_id == period_id
            and d.declared_actor in ("engine", None)
            and d.declared_by == SAMPLE_DECLARED_BY
            and d.screened_at == SAMPLE_SCREENED_AT)


# --- what a workspace holds of its own ------------------------------------------------------

# Tenant tables that hold no data of the organisation's own: its credentials and
# integration settings, and what loading the sample writes besides its rows (a run,
# which is never changed once made, and the mapping's audit trail).
_NOT_DATA = frozenset(("users", "api_tokens", "pact_clients", "pact_tokens",
                       "pact_recipient_endpoints", "calculation_runs",
                       "mapping_audit_events"))


def _count(db: Session, table: str, organisation_id: int) -> int:
    t = Base.metadata.tables[table]
    return db.execute(select(func.count()).select_from(t).where(
        t.c.organisation_id == organisation_id)).scalar_one()


def own_data(db: Session, organisation_id: int) -> tuple:
    """({table: rows}, [its own reporting periods]) of everything this organisation holds
    that is not the sample's.

    FAIL CLOSED: every tenant table counts (lifecycle.TENANT_DIRECT, and the rows an
    organisation contributed to the mixed tables) unless it is listed above as holding
    no data, so a table added later counts too. Where the sample writes, its own rows
    are told apart by what they are: its activities by upload_hash, its two years by
    label and dates, its day's load and certificates column by column, its screen by
    the engine that declared it in its year.
    """
    from .lifecycle import MIXED_TENANCY, TENANT_DIRECT
    fy, prior = sample_period(db, organisation_id), sample_period(
        db, organisation_id, DEMO_YEAR - 1)
    fy_id = fy.id if fy is not None else None
    periods = [p for p in db.query(ReportingPeriod).filter(
        ReportingPeriod.organisation_id == organisation_id).order_by(ReportingPeriod.id)
        if p not in (fy, prior)]
    certs = db.query(GranularCertificate).filter(
        GranularCertificate.organisation_id == organisation_id,
        GranularCertificate.issuer == DEMO_ISSUER).all()
    loads = db.query(HourlyLoad).filter(
        HourlyLoad.organisation_id == organisation_id,
        HourlyLoad.metering_point == SAMPLE_METER,
        HourlyLoad.source_format.is_(None)).all()
    decls = db.query(Scope3CategoryDeclaration).filter(
        Scope3CategoryDeclaration.organisation_id == organisation_id,
        Scope3CategoryDeclaration.reporting_period_id == fy_id).all() if fy_id else []
    sample = {
        "activities": db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == organisation_id,
            ActivityRecord.upload_hash == SAMPLE_UPLOAD_HASH).count(),
        "reporting_periods": sum(1 for p in (fy, prior) if p is not None),
        "granular_certificates": sum(
            1 for c in certs if sample_certificate_hour(c, fy_id) is not None),
        "hourly_loads": sum(1 for r in loads if is_sample_load(r)),
        "scope3_category_declarations": sum(
            1 for d in decls if is_sample_declaration(d, fy_id)),
    }
    held = {}
    for table in TENANT_DIRECT:
        if table not in _NOT_DATA:
            n = _count(db, table, organisation_id) - sample.get(table, 0)
            if n:
                held[table] = n
    for table in MIXED_TENANCY:
        n = _count(db, table, organisation_id)
        if n:
            held[f"{table} (its own)"] = n
    return held, periods


def describe(held: dict, periods: list) -> str:
    """'activities: 2; reporting periods: 1, FY2025 (2025-07-01 to 2026-06-30)'"""
    named = "; ".join(f"{p.label} ({p.start_date} to {p.end_date})" for p in periods[:5])
    return "; ".join(
        f"{t.replace('_', ' ')}: {n}"
        + (f", {named}" if t == "reporting_periods" and named else "")
        for t, n in sorted(held.items()))


def refusal(db: Session, organisation_id: int) -> Optional[tuple]:
    """(409, message, context) for a workspace the sample may not load into, or None.

    One that holds data of its own (`own_data`): the sample never writes onto, or
    declares a judgement over, an organisation's own data."""
    held, periods = own_data(db, organisation_id)
    if held:
        return 409, (
            f"This workspace holds data of its own ({describe(held, periods)}). The "
            f"sample data loads only into an empty workspace, so that none of it is mixed "
            f"into the organisation's own figures and nothing it declares is declared "
            f"over them: nothing was loaded. To explore the sample, load it into a new "
            f"organisation."), {"own_data": held}
    return None

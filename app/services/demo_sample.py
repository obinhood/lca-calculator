"""What the sample data is, and how to tell its rows from an organisation's own.

POST /demo/seed (services/demo_seed.py) loads a year of a fictional company's activity,
one metered day with its certificates, and a Scope 3 screen. This module says what
those rows ARE, so that the seed, the check in front of it and the hourly matcher read
one definition of them.

THE SAMPLE NEVER WRITES ONTO AN ORGANISATION'S OWN DATA. It used to load into any
workspace: an organisation's own electricity and gas were enrolled under the sample's
series keys as the engine, its FY2025 Scope 3 screen was declared with the sample's
justifications, its own fiscal FY2025 was taken for the sample's year, and the sample's
metered day and retired certificates were added beside its own figures. Not all of that
can be kept off the organisation's own data by touching only the sample's rows: a screen
is declared over a whole period, and a period holds every activity the organisation
dated inside it. So the sample loads only into a workspace that holds nothing of its own
(`own_data`), and answers any other with what it holds and nothing loaded.

ITS SERIES ARE REAL SERIES. A series key says "these rows are one meter over time", so
each of the sample's energy rows carries its own here (SAMPLE_SERIES), one per site and
fuel. The seed gave the Workshop's electricity HQ's key, and the screen reported two
sites as one trend.

NO OTHER TENANT CAN BLOCK IT. Its certificate references were DEMO-ORG<id>-GC-<hour>,
which any tenant could register for an organisation id not yet used, and that
organisation's sample was then refused. They are now drawn at random
(`new_certificate_refs`), and a load finds the certificates it holds by what they are,
never by recomputing a reference. Its grid intensities are reference rows every
tenant's matcher reads, so they price only the sample's own load
(`sample_load_buckets`).
"""
import re
import secrets
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    ActivityFinding, ActivityRecord, Base, GranularCertificate, HourlyLoad, Organisation,
    ReportingPeriod, Scope3CategoryDeclaration,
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


# --- the activities ----------------------------------------------------------------------

def _identity(d, cat, sub, desc, qty, unit, geo) -> tuple:
    return (d, cat, sub or "", desc, float(qty), unit, geo)


def _sample_activities():
    """A realistic FULL-YEAR dataset for a mid-sized UK company across two sites. Every
    row uses a category/subcategory/unit the demo factor catalogue holds, so it
    AUTO-MAPS, and monthly energy carries real seasonality. Each energy row declares its
    series: one per site and fuel."""
    rows, series = [], {}

    def add(row, key=None):
        rows.append(row)
        if key is not None:
            series[_identity(*row)] = key
    # Monthly electricity (kWh) — HQ + workshop; summer dip, winter peak.
    hq_elec = [4200, 3900, 3600, 3200, 2900, 2700, 2650, 2700, 3000, 3400, 3900, 4300]
    ws_elec = [2600, 2500, 2400, 2300, 2200, 2150, 2100, 2150, 2250, 2400, 2550, 2700]
    # Monthly gas (kWh) — heating-driven, near zero in summer.
    hq_gas = [6800, 6200, 4900, 3100, 1500, 600, 400, 450, 1300, 3300, 5200, 6600]
    for m in range(12):
        d = f"2025-{m + 1:02d}-15"
        add((d, "electricity", "", f"HQ office electricity — {d[:7]}", hq_elec[m], "kWh",
             "GB"), "demo:electricity:HQ")
        add((d, "electricity", "", f"Workshop electricity — {d[:7]}", ws_elec[m], "kWh",
             "GB"), "demo:electricity:Workshop")
        add((d, "gas", "", f"HQ gas heating — {d[:7]}", hq_gas[m], "kWh", "GB"),
            "demo:gas:HQ")
    # Quarterly standby-generator diesel (L) — Scope 1 fuel.
    for q, (d, litres) in enumerate([("2025-02-10", 180), ("2025-05-12", 120),
                                     ("2025-08-11", 95), ("2025-11-09", 210)]):
        add((d, "diesel", "", f"Standby generator refuel Q{q + 1}", litres, "L", "GB"))
    # Business travel (Scope 3) — flights, rail, road.
    for row in [
        ("2025-02-18", "flight", "short_haul_economy", "London–Paris return, 2 pax", 1720, "pkm", "GB"),
        ("2025-04-22", "flight", "short_haul_economy", "London–Munich return, 3 pax", 5100, "pkm", "GB"),
        ("2025-06-09", "flight", "long_haul_economy", "London–New York return, 2 pax", 22200, "pkm", "GB"),
        ("2025-09-30", "flight", "long_haul_economy", "London–Singapore return, 1 pax", 21500, "pkm", "GB"),
        ("2025-03-01", "train", "average", "Commuter and intercity rail Q1", 8400, "pkm", "GB"),
        ("2025-06-02", "train", "average", "Commuter and intercity rail Q2", 7900, "pkm", "GB"),
        ("2025-09-01", "train", "average", "Commuter and intercity rail Q3", 6800, "pkm", "GB"),
        ("2025-12-01", "train", "average", "Commuter and intercity rail Q4", 8100, "pkm", "GB"),
        ("2025-03-12", "car", "average", "Pool car mileage Q1", 4200, "km", "GB"),
        ("2025-06-13", "car", "average", "Pool car mileage Q2", 3900, "km", "GB"),
        ("2025-09-15", "car", "average", "Pool car mileage Q3", 3600, "km", "GB"),
        ("2025-12-11", "car", "average", "Pool car mileage Q4", 4400, "km", "GB"),
    ]:
        add(row)
    # Waste to landfill (kg), quarterly.
    for q, (d, kg) in enumerate([("2025-03-25", 1450), ("2025-06-24", 1310),
                                 ("2025-09-23", 1180), ("2025-12-19", 1520)]):
        add((d, "waste", "landfill_msw", f"General waste to landfill Q{q + 1}", kg, "kg", "GB"))
    # Purchased goods & services (Scope 3, spend-based GBP) — shows the spend method and a
    # lower data-quality tier alongside the activity-based rows.
    for row in [
        ("2025-02-28", "spend", "professional_services", "Legal and audit fees", 48000, "GBP", "GB"),
        ("2025-07-31", "spend", "professional_services", "Consultancy retainer", 32000, "GBP", "GB"),
        ("2025-04-15", "spend", "it_equipment", "Laptop and server refresh", 26500, "GBP", "GB"),
        ("2025-10-20", "spend", "it_equipment", "Networking hardware", 9800, "GBP", "GB"),
        ("2025-05-30", "spend", "construction", "Workshop mezzanine fit-out", 74000, "GBP", "GB"),
    ]:
        add(row)
    return rows, series


# (date, category, subcategory, description, quantity, unit, geo) per row, and the series
# key each energy row declares.
SAMPLE_ACTIVITIES, SAMPLE_SERIES = _sample_activities()


def series_key_of(a: ActivityRecord) -> Optional[str]:
    """The series one of the sample's rows declares, read from the row as stored: None
    for a row that is not the sample's, or is no longer what the sample loaded."""
    if a.upload_hash != SAMPLE_UPLOAD_HASH or a.quantity is None:
        return None
    return SAMPLE_SERIES.get(_identity(a.date, a.category, a.subcategory, a.description,
                                       a.quantity, a.unit, a.geo))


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


# A reference the sample has given: one drawn at random, the organisation's own before
# that (DEMO-ORG<id>-GC-<hour>), and the one everyone was given before that.
_REFERENCE = re.compile(r"DEMO-(?:ORG(\d+)-|[0-9a-f]{16}-)?GC-(\d\d)")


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


def new_certificate_refs(db: Session, hours) -> dict:
    """{hour: reference} for the sample's certificates, under a token no certificate
    holds. Drawn at random so that no other tenant can know it, and so take it first:
    (issuer, certificate_ref) is unique across the database, and a reference another
    tenant had registered refused this organisation's sample."""
    for _ in range(8):
        token = secrets.token_hex(8)
        refs = {h: f"DEMO-{token}-GC-{h:02d}" for h in hours}
        if db.query(GranularCertificate.id).filter(
                GranularCertificate.issuer == DEMO_ISSUER,
                GranularCertificate.certificate_ref.in_(sorted(refs.values()))) \
                .first() is None:
            return refs
    raise RuntimeError("no unused reference for the sample's certificates")


def is_sample_load(r) -> bool:
    """One of the 24 rows of the sample's metered day, exactly as the seed writes it.
    Every other writer stores a source_format (hourly_load_store), and one that
    overwrites a sample row stores its own."""
    h = _HOUR_OF.get(r.hour_start)
    return (h is not None and r.metering_point == SAMPLE_METER and r.entity_id is None
            and r.kwh == float(LOAD_KWH[h]) and r.grid_region == DEMO_REGION
            and r.source_file == SAMPLE_SOURCE_FILE and r.source_format is None
            and r.source_ref is None and r.estimated_kwh is None)


def is_sample_grid_row(r) -> bool:
    """One of the sample day's grid intensities, exactly as the seed writes them."""
    return (r.source == GRID_SOURCE and r.version == GRID_VERSION
            and r.grid_region == DEMO_REGION and r.hour_start in _HOUR_OF
            and r.kg_co2e_per_kwh_average == AVERAGE
            and r.kg_co2e_per_kwh_residual == RESIDUAL)


def is_sample_declaration(d: Scope3CategoryDeclaration, period_id) -> bool:
    """One of the sample's Scope 3 screen: the engine's, in the sample's year, or one
    the seed wrote before it stamped an actor (NULL, which no declaration written
    through the API can be). A category the organisation declared again is its own."""
    return (period_id is not None and d.reporting_period_id == period_id
            and d.declared_actor in ("engine", None)
            and d.declared_by == SAMPLE_DECLARED_BY
            and d.screened_at == SAMPLE_SCREENED_AT)


def sample_load_buckets(db: Session, organisation_id: int, start, end) -> set:
    """{(hour, region)} in [start, end) where this organisation has load and every row
    of it is the sample's: the only buckets the sample's grid intensities may price.

    hourly_grid_intensities has no tenant column, so the sample's rates were read for
    every tenant: another organisation's own GB load on the sample's day was priced at
    them and its total published. Bucketed as the matcher buckets load
    (hourly_inputs._load_by_hour). An organisation that holds none of the sample's rows
    answers from one query.
    """
    from .hourly_inputs import _region
    from .hourly_time import _hour_key, _parse_hour
    if not any(is_sample_load(r) for r in db.query(HourlyLoad).filter(
            HourlyLoad.organisation_id == organisation_id,
            HourlyLoad.metering_point == SAMPLE_METER,
            HourlyLoad.source_file == SAMPLE_SOURCE_FILE,
            HourlyLoad.source_format.is_(None)).all()):
        return set()
    only = {}
    for r in db.query(HourlyLoad).filter(HourlyLoad.organisation_id == organisation_id):
        dt = _parse_hour(r.hour_start)
        if dt is None or not (start <= dt < end):
            continue
        bucket = (_hour_key(dt), _region(r.grid_region))
        only[bucket] = only.get(bucket, True) and is_sample_load(r)
    return {b for b, sample in only.items() if sample}


# --- what a workspace holds of its own ------------------------------------------------------

# Tenant tables that hold no data of the organisation's own: its credentials and
# integration settings, and what loading the sample writes besides its rows (a run and
# a screening pass, records of a computation that are never changed once made, and the
# mapping's audit trail).
_NOT_DATA = frozenset(("users", "api_tokens", "pact_clients", "pact_tokens",
                       "pact_recipient_endpoints", "calculation_runs", "screening_passes",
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
    are told apart by what they are: its activities by upload_hash, the screen's
    findings by the activity each is about, its two years by label and dates, its day's
    load and certificates column by column, its Scope 3 screen by the engine that
    declared it in its year.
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
        "activity_findings": db.query(ActivityFinding).join(
            ActivityRecord, ActivityFinding.activity_id == ActivityRecord.id).filter(
            ActivityFinding.organisation_id == organisation_id,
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


def frozen(period: ReportingPeriod) -> tuple:
    """(409, message, context) for a sample year that is frozen."""
    return 409, (
        f"The sample data's reporting period {period.label} ({period.start_date} to "
        f"{period.end_date}) is frozen, so nothing was loaded: loading the sample "
        f"computes a new run for that period, and a frozen period takes none. To explore "
        f"the sample, load it into a new organisation."), {"frozen_period": {
            "id": period.id, "label": period.label, "start_date": period.start_date,
            "end_date": period.end_date}}


def refusal(db: Session, organisation_id: int) -> Optional[tuple]:
    """(409, message, context) for a workspace the sample may not load into, or None.

    One that holds data of its own (`own_data`): the sample never writes onto, or
    declares a judgement over, an organisation's own data. One whose sample year is
    frozen: loading computes a run for it."""
    held, periods = own_data(db, organisation_id)
    if held:
        return 409, (
            f"This workspace holds data of its own ({describe(held, periods)}). The "
            f"sample data loads only into an empty workspace, so that none of it is mixed "
            f"into the organisation's own figures and nothing it declares is declared "
            f"over them: nothing was loaded. To explore the sample, load it into a new "
            f"organisation."), {"own_data": held}
    fy = sample_period(db, organisation_id)
    if fy is not None and fy.frozen:
        return frozen(fy)
    return None


def wait_for_a_load(db: Session, organisation_id: int) -> None:
    """Waits for a load of the sample into the organisation that is unfinished, so that
    what is read next is what it committed. For a write of the organisation's own that
    is decided by what it reads first: the hours an hourly upload replaces, the id that
    orders a new period after the sample's year, the inventory a calculation prices.

    The load holds the organisation's row FOR UPDATE (demo_seed._one_load_at_a_time).
    This is the FOR KEY SHARE that the write's insert takes through its foreign key
    anyway, taken before the read rather than at the insert, so only FOR UPDATE makes
    it wait (the load, or the organisation's deletion): the organisation's other writes
    do not wait for each other here. PostgreSQL only: SQLite's dialect drops the clause,
    and there such a write still reads first, then waits at its first write.
    """
    db.execute(select(Organisation.id).where(Organisation.id == organisation_id)
               .with_for_update(read=True, key_share=True))

"""Extra demo data, so the one-click demo shows the platform rather than a subset.

`POST /demo/seed` used to populate exactly two tables — EmissionFactor and
ActivityRecord — so an evaluator landed on a spend-and-energy calculator and saw none of
the hourly Scope 2 matching, period-over-period screening or Scope 3 screening that the
product is largely made of. Built, shipped, and invisible without hand-crafting fixtures.

It also, as of the intensity-denominator gates, needed a REPORTING PERIOD: an intensity
ratio divides a period-scoped total by a per-period quantity, so an unscoped demo run
would make SECR, CDP, ESRS E1 and EcoVadis all refuse. A demo whose reports all block is
a worse advert than no demo.

Everything here is idempotent and additive: it never touches a run, and re-seeding an org
that already has this data does nothing.

ONE DATABASE, MANY ORGANISATIONS. The hosted demo keeps every visitor's workspace in one
database, so nothing the seed writes may assume it is the first to write there. The
sample certificates' references were the same for everyone, and (issuer,
certificate_ref) is unique across the database, so every organisation after the first was
refused with a 500 and kept half a seed. They are now each organisation's own
(`demo_certificate_ref`). And `load_sample_data`, which is all of POST /demo/seed, writes
in ONE transaction: a step that fails leaves the organisation with nothing of the sample,
not with a first-pass run and some of its rows.
"""
import logging
from contextlib import contextmanager
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import one_transaction, savepoint
from ..models import (
    ReportingPeriod, HourlyLoad, GranularCertificate, HourlyGridIntensity,
    ActivityRecord, Scope3CategoryDeclaration, Organisation,
)

log = logging.getLogger("app.demo_seed")

DEMO_YEAR = 2025
DEMO_REGION = "GB"
DEMO_ISSUER = "EnergyTag (demo)"

# A representative winter day. 24 hours of load with a solar-shaped certificate supply,
# which is the shape that makes the point: annual matching would call this 100% clean,
# and hourly matching does not, because the certificates arrive in daylight and the load
# does not stop at night.
_LOAD_KWH = [
    40, 38, 36, 35, 35, 38, 52, 68, 82, 90, 94, 96,
    96, 94, 92, 90, 88, 86, 80, 72, 64, 56, 48, 44,
]
_CERT_KWH = [
    0, 0, 0, 0, 0, 0, 0, 6, 24, 52, 78, 96,
    104, 98, 80, 54, 26, 6, 0, 0, 0, 0, 0, 0,
]
# Residual mix is always >= the average: uncovered load is priced at the residual, never
# at the grid average, so the two are seeded separately.
_AVG = 0.19
_RESIDUAL = 0.31


def _hour(h: int) -> str:
    return f"{DEMO_YEAR}-06-15T{h:02d}:00:00"


def demo_certificate_ref(organisation_id: int, hour: int) -> str:
    """The reference of the sample certificate for `hour`: this organisation's own.

    (issuer, certificate_ref) is unique across the whole database, because a certificate
    is a real-world instrument and two holders of one count it twice. Keyed by the
    organisation, the sample's references differ between organisations and are the same
    on every seeding of one, so that guard still refuses the day's certificates to an
    organisation that already holds them.
    """
    return f"DEMO-ORG{organisation_id}-GC-{hour:02d}"


class SampleDataNotLoaded(Exception):
    """POST /demo/seed's refusal: nothing of the sample was kept. `status` and `message`
    are the answer; `context` (always `failed_step`) is what a client can act on."""

    def __init__(self, status: int, message: str, **context):
        super().__init__(message)
        self.status, self.message, self.context = status, message, context


class CertificateReferenceTaken(Exception):
    """A reference the sample gives this organisation names a certificate that is not
    the sample's: one another organisation holds (`elsewhere`), or one of this
    organisation's own that differs from the sample's (`not_the_sample`)."""

    def __init__(self, elsewhere: list, not_the_sample: list):
        self.elsewhere, self.not_the_sample = elsewhere, not_the_sample
        self.refs = sorted(elsewhere + not_the_sample)
        super().__init__(", ".join(self.refs))

    def message(self) -> str:
        said = []
        if self.elsewhere:
            said.append(f"Another organisation holds a certificate under a reference the "
                        f"sample data gives this one ({', '.join(self.elsewhere)}).")
        if self.not_the_sample:
            said.append(f"This organisation holds a certificate of its own under a "
                        f"reference the sample data gives it "
                        f"({', '.join(self.not_the_sample)}), and it is not the sample's: "
                        f"its window, energy, technology, region or retirement differ.")
        return " ".join(said) + (" A reference names one certificate, and a certificate "
                                 "has one holder, so nothing was loaded.")


class _StepFailed(Exception):
    def __init__(self, step: str):
        super().__init__(f"the sample data failed at {step}")
        self.step = step


@contextmanager
def _step(name: str):
    """Names the step a failure came from; the innermost name wins."""
    try:
        yield
    except _StepFailed:
        raise
    except Exception as exc:
        raise _StepFailed(name) from exc


def ensure_period(db: Session, organisation_id: int) -> ReportingPeriod:
    """The reporting year the demo activities fall in."""
    label = f"FY{DEMO_YEAR}"
    row = db.query(ReportingPeriod).filter(
        ReportingPeriod.organisation_id == organisation_id,
        ReportingPeriod.label == label).first()
    if row is None:
        row = ReportingPeriod(organisation_id=organisation_id, label=label,
                              start_date=f"{DEMO_YEAR}-01-01",
                              end_date=f"{DEMO_YEAR}-12-31", frozen=False)
        db.add(row); db.commit(); db.refresh(row)
    return row


def ensure_prior_period(db: Session, organisation_id: int) -> ReportingPeriod:
    """A prior year, so period-over-period screening has something to compare against."""
    label = f"FY{DEMO_YEAR - 1}"
    row = db.query(ReportingPeriod).filter(
        ReportingPeriod.organisation_id == organisation_id,
        ReportingPeriod.label == label).first()
    if row is None:
        row = ReportingPeriod(organisation_id=organisation_id, label=label,
                              start_date=f"{DEMO_YEAR - 1}-01-01",
                              end_date=f"{DEMO_YEAR - 1}-12-31", frozen=False)
        db.add(row); db.commit(); db.refresh(row)
    return row


def _sample_certificates(organisation_id: int, period_id: int) -> dict:
    """{reference: the sample's certificate, column by column}. What the seed writes,
    and what a certificate this organisation holds under that reference must be to be
    taken for the sample's."""
    return {demo_certificate_ref(organisation_id, h): dict(
        organisation_id=organisation_id, issuer=DEMO_ISSUER,
        certificate_ref=demo_certificate_ref(organisation_id, h),
        production_start=_hour(h),
        production_end=_hour(h + 1) if h < 23 else f"{DEMO_YEAR}-06-16T00:00:00",
        kwh=float(kwh), technology="solar", grid_region=DEMO_REGION,
        production_device_id=None, kg_co2e_per_kwh=0.0,
        retired_at=f"{DEMO_YEAR + 1}-01-15T00:00:00", retired_for_period_id=period_id)
        for h, kwh in enumerate(_CERT_KWH) if kwh > 0}


def seed_hourly(db: Session, organisation_id: int, period_id: int) -> dict:
    """One metered day with certificates and grid intensity, for hourly Scope 2.

    An organisation with no hourly load may still hold the day's certificates: deleting
    the sample meter's load (DELETE /hourly/loads) leaves the certificates it was matched
    against. Those it already holds are not written again. A reference that names any
    other certificate is refused by name (CertificateReferenceTaken), never worked
    around, because the reference is what stops a certificate being counted twice: one
    held by ANOTHER organisation, or one this organisation registered itself that is not
    the sample's. Taking the latter for the sample's left the day without the sample's
    energy in that hour while the answer reported the whole day's.
    """
    if db.query(HourlyLoad).filter(
            HourlyLoad.organisation_id == organisation_id).first() is not None:
        return {"seeded": False, "reason": "hourly data already present"}

    sample = _sample_certificates(organisation_id, period_id)
    holding = db.query(GranularCertificate).filter(
        GranularCertificate.issuer == DEMO_ISSUER,
        GranularCertificate.certificate_ref.in_(sorted(sample))).all()
    elsewhere = sorted(f"{DEMO_ISSUER}/{c.certificate_ref}" for c in holding
                       if c.organisation_id != organisation_id)
    not_the_sample = sorted(
        f"{DEMO_ISSUER}/{c.certificate_ref}" for c in holding
        if c.organisation_id == organisation_id
        and {k: getattr(c, k) for k in sample[c.certificate_ref]} != sample[c.certificate_ref])
    if elsewhere or not_the_sample:
        raise CertificateReferenceTaken(elsewhere, not_the_sample)
    # Every one of these is now this organisation's, and the sample's own.
    held = {c.certificate_ref for c in holding}

    _seed_grid_hours(db)
    for h, kwh in enumerate(_LOAD_KWH):
        db.add(HourlyLoad(organisation_id=organisation_id, metering_point="HQ",
                          hour_start=_hour(h), kwh=float(kwh), grid_region=DEMO_REGION,
                          source_file="demo"))
    for ref, columns in sample.items():
        if ref not in held:
            db.add(GranularCertificate(**columns))
    db.commit()
    return {"seeded": True, "hours": 24,
            "certificate_kwh": float(sum(_CERT_KWH)), "load_kwh": float(sum(_LOAD_KWH))}


def _grid_hours_missing(db: Session, hours) -> list:
    """Those of the demo day's `hours` with no stored intensity for the demo region, from
    any source: a stored figure is never replaced or duplicated by the demo's."""
    return [h for h in hours if db.query(HourlyGridIntensity.id).filter(
        HourlyGridIntensity.grid_region == DEMO_REGION,
        HourlyGridIntensity.hour_start == _hour(h)).first() is None]


def _seed_grid_hours(db: Session) -> None:
    """The demo day's grid intensity, where none is stored.

    Reference data every organisation shares, unique per (region, hour, source,
    version). Two organisations seeding a fresh database at once can both read an hour as
    missing (on Postgres, under READ COMMITTED; SQLite has one writer at a time), and the
    second's insert collides with the first's. Under a savepoint that collision undoes
    only these rows, and the hours are read again: what the other seed stored is the same
    demo figure. An hour still missing after that is not that race, and the error stands.
    """
    missing = _grid_hours_missing(db, range(24))
    if not missing:
        return
    try:
        with savepoint(db):
            for h in missing:
                db.add(HourlyGridIntensity(
                    grid_region=DEMO_REGION, hour_start=_hour(h),
                    kg_co2e_per_kwh_average=_AVG, kg_co2e_per_kwh_residual=_RESIDUAL,
                    source="DEMO", version="v1"))
            db.flush()
    except IntegrityError:
        if _grid_hours_missing(db, missing):
            raise


def seed_series_keys(db: Session, organisation_id: int) -> dict:
    """Enrol the energy activities in period-over-period screening.

    Declared, never inferred: the key is the thing that says "these rows are the same
    meter over time", and guessing it would make the screen compare unrelated series.
    A machine declares these, and the rows say so: 'engine', as the seeded Scope 3
    screens do — never the caller of /demo/seed, and never NULL.
    """
    from .attribution import ENGINE_ACTOR, stamp_declaration
    from .calc import _utcnow_iso
    updated = 0
    now = _utcnow_iso()
    for a in db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == organisation_id,
            ActivityRecord.series_key.is_(None)).all():
        if a.category in ("electricity", "gas"):
            a.series_key = f"demo:{a.category}:HQ"
            stamp_declaration(a, "series_key", ENGINE_ACTOR, now)
            updated += 1
    db.commit()
    return {"activities_enrolled": updated}


def seed_scope3_declarations(db: Session, organisation_id: int, period_id: int,
                             *, categories_with_lines=None,
                             scope12_energy: bool = False) -> dict:
    """Screen all 15 categories, so SBTi significance is determinable.

    Without a screen every category reads as un-inventoried and significance suspends —
    correctly, but it makes the demo look broken rather than strict.

    `categories_with_lines` is READ FROM A RUN, not guessed. Declaring a category
    "included" that carries no lines is itself a blocker, and the first version of this
    seed guessed the set and produced exactly that — a demo shipping the defect the
    product exists to catch.
    """
    have = {d.category for d in db.query(Scope3CategoryDeclaration).filter(
        Scope3CategoryDeclaration.organisation_id == organisation_id,
        Scope3CategoryDeclaration.reporting_period_id == period_id).all()}
    if len(have) >= 15:
        return {"seeded": False, "reason": "already screened"}

    with_lines = set(categories_with_lines or ())
    # GHGP anti-gaming rule B9: category 3 (fuel- and energy-related activities) CANNOT
    # be not_applicable while the run reports Scope 1/2 energy — upstream fuel and T&D
    # necessarily occur. It is not_material with a screening estimate, or it is included.
    has_energy = bool(scope12_energy)
    added = 0
    for cat in range(1, 16):
        if cat in have:
            continue
        if cat in with_lines:
            kw = dict(status="included",
                      method_description="Activity data x emission factor for the "
                                         "period (demo dataset).")
        elif cat == 3 and has_energy:
            kw = dict(status="not_material", screening_estimate_tco2e=0.4,
                      materiality_threshold_pct=5.0,
                      screening_method="spend_and_energy_proxy",
                      justification="Upstream fuel and T&D on the demo energy volumes "
                                    "screen below the 5% threshold. A real inventory "
                                    "must screen this on its own figures.")
        else:
            kw = dict(status="not_applicable",
                      justification="Demo dataset does not model this category; a real "
                                    "inventory must justify each exclusion on its own "
                                    "facts, and this text would not satisfy an assuror.")
        db.add(Scope3CategoryDeclaration(
            organisation_id=organisation_id, reporting_period_id=period_id,
            category=cat, standard_version="2004-revised",
            screened_at=f"{DEMO_YEAR + 1}-01-15T00:00:00", declared_by="demo seed",
            # A machine wrote these, and the record says so: 'engine', never the caller
            # of /demo/seed (who decided nothing) and never NULL (which would read as
            # "made before attribution existed"). See services/attribution.py.
            declared_actor="engine", **kw))
        added += 1
    db.commit()
    return {"categories_declared": added}


def scope3_categories_in_run(db: Session, run) -> set:
    """Which GHGP Scope 3 categories the run's frozen lines actually carry."""
    from ..models import EmissionLineItem
    from .frozen import parse_detail
    out = set()
    for (details,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id == run.id,
            EmissionLineItem.method == "location",
            EmissionLineItem.scope == "3").all():
        cat = parse_detail(details).get("ghgp_category")
        if isinstance(cat, int):
            out.add(cat)
    return out


def _run_has_scope12_energy(db: Session, run) -> bool:
    from ..models import EmissionLineItem
    return db.query(EmissionLineItem).filter(
        EmissionLineItem.run_id == run.id,
        EmissionLineItem.method == "location",
        EmissionLineItem.scope.in_(("1", "2"))).first() is not None


def seed_all(db: Session, organisation_id: int, *, run=None) -> dict:
    """Everything above, in order. Returns what each step did.

    `run` is a first-pass calculation used only to read which Scope 3 categories actually
    carry lines. The realistic workflow is screen-then-compute: you cannot honestly
    declare a category included until you have looked at what is in it.

    Each step commits what it writes, so this holds together only inside
    `one_transaction`, as `load_sample_data` runs it.
    """
    with _step("the reporting periods"):
        period = ensure_period(db, organisation_id)
        prior = ensure_prior_period(db, organisation_id)
    with _step("the hourly Scope 2 day"):
        hourly = seed_hourly(db, organisation_id, period.id)
    with _step("the series screening keys"):
        series = seed_series_keys(db, organisation_id)
    with _step("the Scope 3 screen"):
        with_lines = scope3_categories_in_run(db, run) if run is not None else set()
        has_energy = _run_has_scope12_energy(db, run) if run is not None else False
        screen = seed_scope3_declarations(
            db, organisation_id, period.id, categories_with_lines=with_lines,
            scope12_energy=has_energy)
    return {
        "reporting_period": {"id": period.id, "label": period.label},
        "prior_period": {"id": prior.id, "label": prior.label},
        "hourly_scope2": hourly,
        "series_screening": series,
        "scope3_screen": screen,
    }


def load_sample_data(db: Session, organisation_id: int, activities) -> dict:
    """POST /demo/seed: the sample activities (if the organisation has none), a
    calculation, everything `seed_all` adds, and the run the reports read.

    ALL OR NOTHING. It runs in ONE transaction of `db`'s connection (`one_transaction`),
    so the commits the engine and each step make only release savepoints, and a step
    that fails rolls back everything the seed wrote: the organisation is left without
    an activity, a period, an hourly row, a certificate, a screen or a run of the
    sample, and the refusal (SampleDataNotLoaded) names the step. Before this a failure
    kept whatever the steps before it had committed, a first-pass run among them.
    """
    try:
        with one_transaction(db) as s:
            return _load(s, organisation_id, activities)
    except _StepFailed as failed:
        cause = failed.__cause__
        from .pact_withdrawal import WithdrawnMeanwhile
        if isinstance(cause, WithdrawnMeanwhile):
            # Every attempt priced a supplier figure withdrawn as it computed: the same
            # 503 as POST /calculate/run, naming the figures, with nothing loaded.
            raise SampleDataNotLoaded(503, str(cause), failed_step=failed.step,
                                      withdrawn=cause.withdrawn) from cause
        if isinstance(cause, CertificateReferenceTaken):
            raise SampleDataNotLoaded(409, cause.message(), failed_step=failed.step,
                                      certificates=cause.refs) from cause
        log.error("sample data not loaded", exc_info=failed, extra={"fields": {
            "organisation_id": organisation_id, "failed_step": failed.step}})
        raise SampleDataNotLoaded(
            500, f"Loading the sample data failed at {failed.step}, so nothing was "
                 f"loaded: everything this attempt wrote was undone, its calculation "
                 f"runs included.", failed_step=failed.step) from cause
    except Exception as exc:
        step = "saving the sample data"
        log.error("sample data not loaded", exc_info=exc, extra={"fields": {
            "organisation_id": organisation_id, "failed_step": step}})
        raise SampleDataNotLoaded(
            500, "Saving the sample data failed, so nothing was loaded: everything this "
                 "attempt wrote was undone, its calculation runs included.",
            failed_step=step) from exc


def _one_load_at_a_time(db: Session, organisation_id: int) -> None:
    """Waits until no other load of the sample into this organisation is unfinished.

    Two clicks of 'Load sample data' overlap (two tabs, a page changed mid-load, a
    retrying client). On PostgreSQL under READ COMMITTED, its default (the engine sets
    no other), the second's count could not see the first's uncommitted activities, so
    it wrote the sample again, then found the hourly day the first had committed by
    then, so nothing collided: the sample twice, under two 200s. This row lock, taken
    before anything is read, makes the second wait for the first to commit or roll
    back, and every later statement reads what it committed. FOR NO KEY UPDATE, not FOR
    UPDATE: each row inserted for the organisation takes FOR KEY SHARE on it, left free.
    SQLite renders no clause and needs none: `one_transaction`'s BEGIN IMMEDIATE already
    makes a second writer wait for the first.
    """
    db.query(Organisation.id).filter(Organisation.id == organisation_id) \
        .with_for_update(key_share=True).one()


def _load(db: Session, organisation_id: int, activities) -> dict:
    # As POST /calculate/run: each run releases lines resting on a withdrawn PACT figure
    # first, and looks again as it commits.
    from .pact_withdrawal import compute_current, reproposable
    from .resolver import auto_map_activity
    with _step("the sample activities"):
        _one_load_at_a_time(db, organisation_id)
        existing = db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == organisation_id).count()
        seeded = 0
        if existing == 0:
            db.add_all([ActivityRecord(
                organisation_id=organisation_id, date=d, category=cat, subcategory=sub,
                description=desc, quantity=float(qty), unit=unit, geo=geo,
                source_file="demo", upload_hash="demo_seed", provenance="process")
                for (d, cat, sub, desc, qty, unit, geo) in activities])
            db.flush()
            seeded = len(activities)
    if seeded:
        # The auto-mapper binds each activity to a factor exactly as an upload would. A
        # failure here used to be swallowed, leaving the sample unmapped under a 200 and
        # two runs that carried none of it; now it is a step that failed.
        with _step("mapping the sample activities"):
            for a in db.query(ActivityRecord).filter(
                    ActivityRecord.organisation_id == organisation_id,
                    ActivityRecord.factor_id.is_(None),
                    ActivityRecord.mapping_status.in_(
                        ["unmapped", "needs_review", None]),
                    reproposable()).all():
                auto_map_activity(db, a)
            db.flush()
    # A run that priced a PACT figure withdrawn while it computed is discarded and
    # computed again (pact_withdrawal.compute_current), by a rollback that returns to the
    # last savepoint. Release this one first, so a retry discards that run and its
    # release, not the sample the run prices or the lock above.
    db.commit()

    # Screen-then-compute, which is the realistic workflow: a first pass shows which
    # Scope 3 categories actually carry lines, the screen is declared against that, and
    # the final run freezes the screen. Guessing the set instead produced a category
    # declared "included" with no lines — the demo shipping the defect the product
    # exists to catch.
    with _step("the first-pass calculation"):
        first_pass = compute_current(db, organisation_id, gwp_set="AR6")
    # Everything the demo used to omit: a reporting period, an hourly day with
    # certificates, series keys, and a Scope 3 screen. Without them the demo showed a
    # spend-and-energy calculator and none of the rest of the product — and since the
    # intensity gates landed, an unscoped run would make SECR, CDP, ESRS E1 and EcoVadis
    # all refuse, which is a worse advert than no demo at all.
    extras = seed_all(db, organisation_id, run=first_pass)
    # Always (re)compute so a run exists for the reports to read — SCOPED to the demo
    # reporting period, which is what every intensity ratio needs.
    with _step("the final calculation"):
        run = compute_current(db, organisation_id, gwp_set="AR6",
                              reporting_period_id=extras["reporting_period"]["id"])
        return {
            "seeded_activities": seeded,
            "already_had_activities": existing > 0,
            "run_id": run.id,
            "total_co2e_kg": run.total_co2e,
            "also_seeded": extras,
            "next": "Open the Dashboard to see the run, then the Reports tab to generate "
                    "disclosures. Hourly Scope 2, period-over-period screening and the "
                    "Scope 3 screen now have data too.",
        }

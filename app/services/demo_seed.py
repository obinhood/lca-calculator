"""Extra demo data, so the one-click demo shows the platform rather than a subset.

`POST /demo/seed` used to populate exactly two tables — EmissionFactor and
ActivityRecord — so an evaluator landed on a spend-and-energy calculator and saw none of
the hourly Scope 2 matching, period-over-period screening or Scope 3 screening that the
product is largely made of. Built, shipped, and invisible without hand-crafting fixtures.

It also, as of the intensity-denominator gates, needed a REPORTING PERIOD: an intensity
ratio divides a period-scoped total by a per-period quantity, so an unscoped demo run
would make SECR, CDP, ESRS E1 and EcoVadis all refuse. A demo whose reports all block is
a worse advert than no demo.

What the sample IS, and how its rows are told from an organisation's own, is
services/demo_sample.py. It loads ONLY INTO A WORKSPACE THAT HOLDS NOTHING OF ITS OWN: a
workspace that holds any data is refused (409) with what it holds, before anything is
written, and so is one whose sample year is frozen. Loading it again into a workspace
that holds only the sample adds nothing but the two runs every load computes.

ONE DATABASE, MANY ORGANISATIONS. The hosted demo keeps every visitor's workspace in one
database, so nothing the seed writes may assume it is the first to write there. The
sample certificates' references were the same for everyone, and (issuer,
certificate_ref) is unique across the database, so every organisation after the first was
refused with a 500 and kept half a seed; then they were each organisation's own, and
predictable, so any tenant could take one first. They are drawn at random now. And
`load_sample_data`, which is all of POST /demo/seed, writes in ONE transaction: a step
that fails leaves the organisation with nothing of the sample, not with a first-pass run
and some of its rows.
"""
import logging
import sqlite3
from contextlib import contextmanager

from sqlalchemy.exc import IntegrityError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from ..database import one_transaction, savepoint
from ..models import (
    ReportingPeriod, HourlyLoad, GranularCertificate, HourlyGridIntensity,
    ActivityRecord, Scope3CategoryDeclaration, Organisation,
)
from . import demo_sample as sample
from .demo_sample import DEMO_ISSUER, DEMO_REGION, DEMO_YEAR  # noqa: F401  (re-exported)

log = logging.getLogger("app.demo_seed")


class SampleDataNotLoaded(Exception):
    """POST /demo/seed's refusal: nothing of the sample was kept. `status` and `message`
    are the answer; `context` is what a client can act on."""

    def __init__(self, status: int, message: str, **context):
        super().__init__(message)
        self.status, self.message, self.context = status, message, context


class _StepFailed(Exception):
    def __init__(self, step: str):
        super().__init__(f"the sample data failed at {step}")
        self.step = step


@contextmanager
def _step(name: str):
    """Names the step a failure came from; the innermost name wins. A refusal is an
    answer, not a failure, and passes through."""
    try:
        yield
    except (_StepFailed, SampleDataNotLoaded):
        raise
    except Exception as exc:
        raise _StepFailed(name) from exc


def _ensure_year(db: Session, organisation_id: int, year: int) -> ReportingPeriod:
    """The calendar year `year` as a reporting period labelled FY<year>, made if absent.

    Found by its label AND its dates (demo_sample.sample_period). By the label alone, an
    organisation's own fiscal FY2025 (July to June) was taken for it, and the sample's
    day and its retired certificates fell outside the period the answer named."""
    row = sample.sample_period(db, organisation_id, year)
    if row is None:
        label, start, end = sample.period_identity(year)
        row = ReportingPeriod(organisation_id=organisation_id, label=label,
                              start_date=start, end_date=end, frozen=False)
        db.add(row); db.commit(); db.refresh(row)
    return row


def ensure_period(db: Session, organisation_id: int) -> ReportingPeriod:
    """The reporting year the demo activities fall in."""
    return _ensure_year(db, organisation_id, DEMO_YEAR)


def ensure_prior_period(db: Session, organisation_id: int) -> ReportingPeriod:
    """A prior year, so period-over-period screening has something to compare against."""
    return _ensure_year(db, organisation_id, DEMO_YEAR - 1)


def seed_hourly(db: Session, organisation_id: int, period_id: int) -> dict:
    """One metered day with certificates and grid intensity, for hourly Scope 2.

    An organisation with no hourly load may still hold the day's certificates: deleting
    the sample meter's load (DELETE /hourly/loads) leaves the certificates it was matched
    against. They are found by what they are (demo_sample.sample_certificate_hour), never
    by a reference worked out again, and are not written twice. The others are written
    under references drawn at random (demo_sample.new_certificate_refs): no other tenant
    can know them, so none can hold them first, and (issuer, certificate_ref) stays the
    guard against one certificate counted twice.
    """
    if db.query(HourlyLoad).filter(
            HourlyLoad.organisation_id == organisation_id).first() is not None:
        return {"seeded": False, "reason": "hourly data already present"}

    held = {sample.sample_certificate_hour(c, period_id)
            for c in db.query(GranularCertificate).filter(
                GranularCertificate.organisation_id == organisation_id,
                GranularCertificate.issuer == DEMO_ISSUER)}
    missing = {h: columns for h, columns in
               sample.sample_certificates(organisation_id, period_id).items()
               if h not in held}
    _seed_grid_hours(db)
    for h, kwh in enumerate(sample.LOAD_KWH):
        db.add(HourlyLoad(organisation_id=organisation_id,
                          metering_point=sample.SAMPLE_METER, hour_start=sample.hour(h),
                          kwh=float(kwh), grid_region=DEMO_REGION,
                          source_file=sample.SAMPLE_SOURCE_FILE))
    refs = sample.new_certificate_refs(db, sorted(missing)) if missing else {}
    for h, columns in missing.items():
        db.add(GranularCertificate(certificate_ref=refs[h], **columns))
    db.commit()
    return {"seeded": True, "hours": 24,
            "certificate_kwh": float(sum(sample.CERT_KWH)),
            "load_kwh": float(sum(sample.LOAD_KWH))}


def _grid_hours_missing(db: Session, hours) -> list:
    """Those of the demo day's `hours` with no stored intensity for the demo region, from
    any source: a stored figure is never replaced or duplicated by the demo's."""
    return [h for h in hours if db.query(HourlyGridIntensity.id).filter(
        HourlyGridIntensity.grid_region == DEMO_REGION,
        HourlyGridIntensity.hour_start == sample.hour(h)).first() is None]


def _seed_grid_hours(db: Session) -> None:
    """The demo day's grid intensity, where none is stored.

    Reference data every organisation shares, unique per (region, hour, source,
    version), and read by every tenant's matcher: it prices only the sample's own load
    (demo_sample.sample_load_buckets). Two organisations seeding a fresh database at
    once can both read an hour as missing (on Postgres, under READ COMMITTED; SQLite has
    one writer at a time), and the second's insert collides with the first's. Under a
    savepoint that collision undoes only these rows, and the hours are read again: what
    the other seed stored is the same demo figure. An hour still missing after that is
    not that race, and the error stands.
    """
    missing = _grid_hours_missing(db, range(24))
    if not missing:
        return
    try:
        with savepoint(db):
            for h in missing:
                db.add(HourlyGridIntensity(
                    grid_region=DEMO_REGION, hour_start=sample.hour(h),
                    kg_co2e_per_kwh_average=sample.AVERAGE,
                    kg_co2e_per_kwh_residual=sample.RESIDUAL,
                    source=sample.GRID_SOURCE, version=sample.GRID_VERSION))
            db.flush()
    except IntegrityError:
        if _grid_hours_missing(db, missing):
            raise


def seed_series_keys(db: Session, organisation_id: int) -> dict:
    """Enrol the sample's energy activities in period-over-period screening.

    Declared, never inferred: the key is the thing that says "these rows are the same
    meter over time", and guessing it would make the screen compare unrelated series.
    Each of the sample's rows carries its own (demo_sample.SAMPLE_SERIES): one series
    per site and fuel. Every electricity row used to get HQ's key, the Workshop's
    included, and so did any row of the organisation's own. A machine declares these,
    and the rows say so: 'engine', as the seeded Scope 3 screens do — never the caller
    of /demo/seed, and never NULL.
    """
    from .attribution import ENGINE_ACTOR, stamp_declaration
    from .calc import _utcnow_iso
    updated = 0
    now = _utcnow_iso()
    for a in db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == organisation_id,
            ActivityRecord.upload_hash == sample.SAMPLE_UPLOAD_HASH,
            ActivityRecord.series_key.is_(None)).all():
        key = sample.series_key_of(a)
        if key is not None:
            a.series_key = key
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
            screened_at=sample.SAMPLE_SCREENED_AT, declared_by=sample.SAMPLE_DECLARED_BY,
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
    `one_transaction`, as `load_sample_data` runs it, and only over a workspace that
    holds nothing but the sample, which `load_sample_data` checks first.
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


# A lock the database refused: PostgreSQL's serialization failure, deadlock and lock not
# available. SQLite's is "database is locked", past the busy timeout.
_BUSY_SQLSTATES = {"40001", "40P01", "55P03"}


def _busy(exc) -> bool:
    """Whether `exc` comes of another write holding what this one needed: a 503 to try
    again, not a fault."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, PoolTimeout) or (isinstance(exc, sqlite3.OperationalError)
                                            and "locked" in str(exc)):
            return True
        if (getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)) \
                in _BUSY_SQLSTATES:
            return True
        exc = getattr(exc, "orig", None) or exc.__cause__ or exc.__context__
    return False


def _busy_refusal(step: str) -> SampleDataNotLoaded:
    return SampleDataNotLoaded(
        503, "The database was busy with another write and could not take the sample "
             "data in time, so nothing was loaded: everything this attempt wrote was "
             "undone. Try again in a moment.", failed_step=step)


def load_sample_data(db: Session, organisation_id: int, activities) -> dict:
    """POST /demo/seed: the sample activities (if the organisation has none), a
    calculation, everything `seed_all` adds, and the run the reports read.

    ALL OR NOTHING. It runs in ONE transaction of `db`'s connection (`one_transaction`),
    so the commits the engine and each step make only release savepoints, and a step
    that fails rolls back everything the seed wrote: the organisation is left without
    an activity, a period, an hourly row, a certificate, a screen or a run of the
    sample, and the refusal (SampleDataNotLoaded) names the step. Before this a failure
    kept whatever the steps before it had committed, a first-pass run among them.

    A workspace with data of its own, or a frozen sample year, is a 409 that says so; a
    database too busy to take the write in time is a 503 that says to try again (it was
    a 500, 'Saving the sample data failed'); anything else is a 500 naming the step.
    """
    try:
        with one_transaction(db) as s:
            return _load(s, organisation_id, activities)
    except SampleDataNotLoaded:
        raise
    except _StepFailed as failed:
        cause = failed.__cause__
        from .pact_withdrawal import WithdrawnMeanwhile
        if isinstance(cause, WithdrawnMeanwhile):
            # Every attempt priced a supplier figure withdrawn as it computed: the same
            # 503 as POST /calculate/run, naming the figures, with nothing loaded.
            raise SampleDataNotLoaded(503, str(cause), failed_step=failed.step,
                                      withdrawn=cause.withdrawn) from cause
        if _busy(cause):
            raise _busy_refusal(failed.step) from cause
        log.error("sample data not loaded", exc_info=failed, extra={"fields": {
            "organisation_id": organisation_id, "failed_step": failed.step}})
        raise SampleDataNotLoaded(
            500, f"Loading the sample data failed at {failed.step}, so nothing was "
                 f"loaded: everything this attempt wrote was undone, its calculation "
                 f"runs included.", failed_step=failed.step) from cause
    except Exception as exc:
        step = "saving the sample data"
        if _busy(exc):
            raise _busy_refusal(step) from exc
        log.error("sample data not loaded", exc_info=exc, extra={"fields": {
            "organisation_id": organisation_id, "failed_step": step}})
        raise SampleDataNotLoaded(
            500, "Saving the sample data failed, so nothing was loaded: everything this "
                 "attempt wrote was undone, its calculation runs included.",
            failed_step=step) from exc


def _one_load_at_a_time(db: Session, organisation_id: int) -> None:
    """Waits until no other load of the sample into this organisation is unfinished,
    and holds off every write of the organisation's own until this one ends.

    Two clicks of 'Load sample data' overlap (two tabs, a page changed mid-load, a
    retrying client). On PostgreSQL under READ COMMITTED, its default (the engine sets
    no other), the second's count could not see the first's uncommitted activities, so
    it wrote the sample again, then found the hourly day the first had committed by
    then, so nothing collided: the sample twice, under two 200s. This row lock, taken
    before anything is read, makes the second wait for the first to commit or roll
    back, and every later statement reads what it committed.

    FOR UPDATE, which conflicts with the FOR KEY SHARE that every insert of a row
    referencing the organisation takes through its foreign key (every table own_data
    counts has one), and with `database.lock_organisation`. FOR NO KEY UPDATE left those
    inserts free: a certificate, period, hourly load or nature site of the organisation's
    own, written after the look and before the commit, went in beside the sample under a
    200, and an hourly load made the seed skip the sample's day. Such an insert now
    waits. One decided by what was read before it would wait with a stale look, so the
    writes that read to decide wait before they read (demo_sample.wait_for_a_load): an
    hourly upload, a CSV or a Green Button file, replaces the hours it finds, and had
    stored the sample's day a second time beside it; a reporting period's id orders it
    after the sample's year, and it had taken the id before; a calculation prices the
    inventory it reads, and had priced none of the sample as the newest run. A new write
    that reads to decide must wait too. Each lands after the sample, as the same write a
    moment later does. SQLite renders no clause: `one_transaction`'s BEGIN IMMEDIATE makes
    every other writer wait at its first write, so there those three still read first.
    """
    db.query(Organisation.id).filter(Organisation.id == organisation_id) \
        .with_for_update().one()


def _load(db: Session, organisation_id: int, activities) -> dict:
    # As POST /calculate/run: each run releases lines resting on a withdrawn PACT figure
    # first, and looks again as it commits.
    from .calc import ReportingPeriodError
    from .pact_withdrawal import compute_current, reproposable
    from .resolver import auto_map_activity
    with _step("the sample activities"):
        _one_load_at_a_time(db, organisation_id)
        # Before anything is written, and after the lock: what is read is what the
        # load before this one committed. A workspace with data of its own, or with its
        # sample year frozen, is refused (services/demo_sample.py).
        refused = sample.refusal(db, organisation_id)
        if refused is not None:
            raise SampleDataNotLoaded(refused[0], refused[1], **refused[2])
        existing = db.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == organisation_id).count()
        seeded = 0
        if existing == 0:
            db.add_all([ActivityRecord(
                organisation_id=organisation_id, date=d, category=cat, subcategory=sub,
                description=desc, quantity=float(qty), unit=unit, geo=geo,
                source_file=sample.SAMPLE_SOURCE_FILE,
                upload_hash=sample.SAMPLE_UPLOAD_HASH, provenance="process")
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

    # Screen-then-compute (`seed_all`): a first pass shows which Scope 3 categories carry
    # lines, the screen is declared against that, and the final run freezes the screen.
    with _step("the first-pass calculation"):
        first_pass = compute_current(db, organisation_id, gwp_set="AR6")
    # Everything the demo used to omit, and why it needs it: the module docstring.
    extras = seed_all(db, organisation_id, run=first_pass)
    # Always (re)compute so a run exists for the reports to read — SCOPED to the demo
    # reporting period, which is what every intensity ratio needs.
    period_id = extras["reporting_period"]["id"]
    with _step("the final calculation"):
        try:
            run = compute_current(db, organisation_id, gwp_set="AR6",
                                  reporting_period_id=period_id)
        except ReportingPeriodError as exc:
            # Frozen since the look above, by a write the lock does not hold off.
            if "frozen" not in str(exc):
                raise
            status, message, context = sample.frozen(db.get(ReportingPeriod, period_id))
            raise SampleDataNotLoaded(status, message, **context) from exc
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

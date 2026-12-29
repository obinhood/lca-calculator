import json
import math
import hashlib
from datetime import date as date_cls, datetime, timezone
from typing import Optional, List, Tuple
from sqlalchemy.orm import Session
from . import boundary_days, remedies, remedy_steps, sectors
from .activity_void import live
from ..models import (
    ActivityRecord, EmissionFactor, CalculationRun, EmissionLineItem, ReportingPeriod,
    MarketInstrument, Scope3CategoryDeclaration, RunScope3Declaration,
    Organisation, RunEntityBoundary, RunResidualMixStatement,
)
from .ghgp import (
    GHGP_STANDARD_VERSION, CATEGORY_MAP_VERSION, CATEGORIES, taxonomy,
    derive_ghgp_category, boundary_verdict, declarations_fingerprint,
    BOUNDARY_POLICY_VERSION, TEMPORAL_BASIS_VERSION,
)
from .boundary import (
    BOUNDARY_VERSION, entity_weight, group_class, consolidation_fingerprint, live_entities,
)
from .residual_mix import (
    RESIDUAL_MIX_VERSION, MARKET_UNKNOWN, YEAR_UNKNOWN, market_key,
    resolve_reference_rate, statement_market,
)
from .units import convert, UnitConversionError, QuantityError
from .gwp import co2e_from_gases, gas_masses_for_factor, gwp
from .dq import line_dq, PEDIGREE_METHOD
from .screening import freeze_onto_run as screening_freeze_onto_run
from .crosswalk import activity_verdict as crosswalk_verdict
from .attribution import line_declarers
from .spend import normalize_spend, SpendNormalizationError
from .frozen import parse_detail
from .finite import guard_run
from .calc_method import SPEND_BASED, method_of
from .energy_carrier import ELECTRICITY, carrier as energy_carrier
from .resolver_rules import run_refusal
from .biogenic import factor_biogenic

# GHG Protocol scope by activity category. Purchased energy carriers (electricity,
# heat, steam, cooling) are Scope 2; on-site fuel combustion and fugitive/process
# emissions are Scope 1; value-chain items are Scope 3. An UNRECOGNISED category is
# not silently assumed — it defaults to Scope 3 but is FLAGGED (scope_source), so
# purchased steam (Scope 2) or a refrigerant leak (Scope 1) can't hide in Scope 3.
SCOPE_RULES = {
    # Scope 2 — purchased/network-supplied energy
    "electricity": "2", "heat": "2", "steam": "2", "cooling": "2",
    "district_heat": "2", "district_heating": "2", "purchased_heat": "2",
    # Purchased electricity by its other names, and the grid the resolver already treats
    # as grid energy: Scope 3 by default left each one's supplier rate free to bind it.
    "grid": "2", "power": "2", "purchased_electricity": "2", "purchased_power": "2",
    # Scope 1 — direct combustion + fugitive/process
    "gas": "1", "natural_gas": "1", "diesel": "1", "petrol": "1", "gasoline": "1",
    "lpg": "1", "fuel_oil": "1", "oil": "1", "coal": "1",
    "refrigerant": "1", "fugitive": "1", "process": "1",
    # Scope 3 — value chain
    "flight": "3", "train": "3", "car": "3", "waste": "3", "spend": "3",
    "business_travel": "3", "commuting": "3", "freight": "3", "water": "3",
    # DESNZ/DEFRA conversion-factor tables by their Level-1 names, as an upload stores
    # them (lowercased), each under the scope DESNZ publishes it in. Without them a file
    # in DESNZ's own vocabulary put its fuels and its electricity in Scope 3 (CC-08).
    "fuels": "1", "bioenergy": "1", "refrigerant & other": "1",
    "passenger vehicles": "1", "delivery vehicles": "1",
    "uk electricity": "2", "uk electricity for evs": "2", "heat and steam": "2",
    "wtt- fuels": "3", "wtt- bioenergy": "3", "wtt- heat and steam": "3",
    "transmission and distribution": "3", "water supply": "3", "water treatment": "3",
    "material use": "3", "waste disposal": "3", "business travel- air": "3",
    "wtt- business travel- air": "3", "business travel- sea": "3",
    "wtt- business travel- sea": "3", "business travel- land": "3",
    "wtt- pass vehs & travel- land": "3", "freighting goods": "3",
    "wtt- delivery vehs & freight": "3", "hotel stay": "3", "homeworking": "3",
    "managed assets- electricity": "3", "managed assets- vehicles": "3",
}


def scope_of(declared: Optional[str], category: Optional[str]) -> Tuple[str, str]:
    """(scope, scope_source) for an activity: the preparer's declaration, else the
    category's rule, else Scope 3 flagged as assumed. The one rule the run and the
    resolver (which must know Scope 2 energy before it binds) both read."""
    cat = (category or "").lower()
    if declared:
        return declared, "explicit"
    if cat in SCOPE_RULES:
        return SCOPE_RULES[cat], "category_rule"
    return "3", "assumed_scope3"

class ReportingPeriodError(ValueError):
    """Invalid reporting period for a calculation (wrong org, frozen, or missing)."""


class FactorValueError(ValueError):
    """The emission factor's OWN value / per-gas mass is missing or non-finite.

    The factor — not the activity quantity — is the bad input, so the row is
    routed to ``data_errors`` (surfaced, excluded) rather than crashing the whole
    run (a NULL value would raise) or letting inf/NaN silently poison the total
    (audit Phase 0). The sanctioned loaders already reject such factors on
    ingest; this guards factors inserted by other paths.
    """


# GHG Protocol Scope 2 Guidance instrument hierarchy (lower rank = higher precedence).
_INSTRUMENT_RANK = {"supplier_specific": 0, "ppa": 0, "rec": 0, "residual_mix": 1}


def utcnow() -> datetime:
    """The clock that stamps records and decides whether a credential has expired.

    One module-level function, so a test can stop it the way this codebase stops its other
    clocks (`monkeypatch.setattr(calc, "utcnow", ...)`): a grant, a conclusion and the
    expiry check then all read the same instant.
    """
    return datetime.now(timezone.utc)


def _utcnow_iso() -> str:
    return utcnow().isoformat()


def _parse_iso_date(value: Optional[str]) -> Optional[date_cls]:
    """Strict ISO-8601 date parse; None for missing/malformed (never guess).

    String comparison of dates is only valid for zero-padded YYYY-MM-DD, which
    nothing upstream guarantees — so all range checks parse first.
    """
    if not value:
        return None
    try:
        return date_cls.fromisoformat(str(value).strip())
    except ValueError:
        return None


def parse_instant(value) -> Optional[datetime]:
    """An ISO-8601 instant as an aware datetime; None if missing or unreadable.

    "Z" is accepted, and a naive stamp is read as UTC, not as local time. The parse half
    of `credential_expired`, so an expiry and the instant it is derived from (an
    engagement's `concluded_at`) are read by the same rule.
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (AttributeError, ValueError, TypeError):
        return None
    if dt.tzinfo is None:                       # a naive stamp is read as UTC, not local
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def credential_expired(expires_at) -> bool:
    """True if this expiry has passed — or cannot be read at all. FAILS CLOSED.

    The one expiry comparison for every credential with a lifetime: API tokens
    (`main._resolve_principal`) and the assuror's engagement token
    (`services.assurance.assuror_access`).

    The value can reach a row from a fixture, a migration or an operator, so it is parsed
    rather than compared as a string: `_parse_iso_date` above records why this codebase
    does not compare ISO strings casually. (Where one helper writes both sides of the
    comparison, a string compare is sound; see the note beside `_token_expired` in
    main.py.)

    An UNPARSEABLE or MISSING expiry counts as expired. A credential whose lifetime
    cannot be determined is the case this platform refuses rather than waves through, and
    the opposite choice would make a malformed timestamp a token that never expires.
    """
    exp = parse_instant(expires_at)
    return exp is None or exp <= utcnow()


# Bumped whenever the fingerprint's INPUTS change, so a run stamped under an older
# scheme is reported as "staleness not assessable" rather than falsely STALE.
FINGERPRINT_VERSION = "v6"   # v6: scope — the PREPARER'S DECLARED scope, now that
                             # POST /activities/scope can write it. It decides which
                             # of SECR's mandatory figures an activity lands in, so
                             # editing it changes the RESULT exactly as category does.
                             # v5: coverage_start/end — a declared consumption window
                             # changes how much of the record falls in the period.
                             # v4: entity_id — re-attributing an activity to a
                             # different entity changes its SHARE and thus the RESULT.


def activities_fingerprint(acts: List[ActivityRecord]) -> str:
    """Stable hash of the activity set (id/factor/quantity/unit/date/category/ghgp_category).

    Changes if any activity is added, removed, re-mapped, or edited — even when the
    activity count is unchanged — so a run computed against this set can be detected
    as stale by content, not just by count. date and category are included because
    both change the RESULT (period attribution and scope classification); ghgp_category
    because it changes the DISCLOSURE (v3).

    `scope` (v6) is here for the same reason as `category`: it OVERRIDES the derived
    classification, so re-declaring or clearing it moves an activity between Scope 1,
    2 and 3 — and therefore in or out of SECR's mandatory figure and any intensity
    ratio built on it. Without it in the hash, a preparer could declare a scope
    through POST /activities/scope and the staleness gate would report the filed run
    as current while the live declaration contradicted it.
    """
    parts = sorted(
        f"{a.id}:{a.factor_id}:{a.quantity}:{a.unit}:{a.date}:{a.category}:{a.ghgp_category}:"
        f"{a.entity_id}:{a.coverage_start}:{a.coverage_end}:{a.scope}" for a in acts)
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return f"{FINGERPRINT_VERSION}:{digest}"


def activities_in_scope(db: Session, organisation_id: int, period: Optional[ReportingPeriod],
                        *, read: tuple = (ActivityRecord,), where: tuple = ()) -> List[ActivityRecord]:
    """The activity set a run covers: the org's activities that are not voided
    (services/activity_void.py), filtered to the reporting period when one is set.

    Rows with a missing/malformed date are KEPT (they become data_errors — they must
    not silently vanish from the run). This is the SINGLE definition of a run's
    activity set: compute_co2e and the staleness check both use it, so a
    period-scoped run can no longer be perpetually 'stale' by comparing a filtered
    fingerprint against the org's unfiltered activity list.

    `read` the columns alone (the days covered_by reads among them) and `where` fewer rows,
    for a caller that a page of the app waits for.
    """
    # Ordered by id so a run is fully DETERMINISTIC — market-instrument allocation
    # consumes a shared instrument pool cumulatively, so an unspecified row order
    # could otherwise change which consumption a REC covers and thus the market total.
    return covered_by(db.query(*read).filter(
        ActivityRecord.organisation_id == organisation_id, live(), *where)
        .order_by(ActivityRecord.id).all(), period)


def covered_by(acts: List[ActivityRecord],
               period: Optional[ReportingPeriod]) -> List[ActivityRecord]:
    """Those of `acts` a run of `period` covers: activities_in_scope's rule for the dates,
    which it alone applied, also asked of rows voided since a run was computed."""
    if period is None:
        return acts
    p_start = _parse_iso_date(period.start_date)
    p_end = _parse_iso_date(period.end_date)
    in_period = []
    for a in acts:
        cs = _parse_iso_date(getattr(a, "coverage_start", None))
        ce = _parse_iso_date(getattr(a, "coverage_end", None))
        if cs is not None and ce is not None and ce >= cs:
            # A declared WINDOW decides membership: a December-to-January invoice belongs
            # to both fiscal years, prorated, rather than wholly to whichever one its
            # single `date` lands in.
            if (p_end and cs > p_end) or (p_start and ce < p_start):
                continue
            in_period.append(a)
            continue
        adate = _parse_iso_date(a.date)
        if adate is None:
            in_period.append(a)      # undatable: kept, becomes a data_error
            continue
        if p_start and adate < p_start:
            continue
        if p_end and adate > p_end:
            continue
        in_period.append(a)
    return in_period


def window_declared(a) -> bool:
    """Whether `a` carries a usable consumption window: the test activities_in_scope and
    coverage_overlap each apply before reading one. Such a window decides the date the
    record is priced at (pricing_date) in every run, and its membership (and any
    proration) in a period-scoped one, so the run rests on it."""
    cs = _parse_iso_date(getattr(a, "coverage_start", None))
    ce = _parse_iso_date(getattr(a, "coverage_end", None))
    return cs is not None and ce is not None and ce >= cs


def coverage_overlap(a, p_start, p_end):
    """(fraction, evidence) for a declared consumption window against the reporting period.

    Returns ``(1.0, None)`` whenever there is no usable window or the run is not
    period-scoped — byte-identical behaviour to before, which is what keeps every existing
    activity and every filed run unchanged.

    The basis is INCLUSIVE CALENDAR DAYS, frozen onto the line. It is deliberately not
    inferred: a record with no declared window is attributed wholly by its `date`, exactly
    as it always was, because the platform cannot know a window it was not told.
    """
    cs = _parse_iso_date(getattr(a, "coverage_start", None))
    ce = _parse_iso_date(getattr(a, "coverage_end", None))
    # Bail only when the WINDOW itself is unusable — never because a PERIOD bound is open.
    # A reporting period may legitimately have one open bound, and activities_in_scope
    # admits a record on the bound that exists; conflating the two facts here counted the
    # record whole in the open-bounded period AND prorated in its neighbour.
    if cs is None or ce is None or ce < cs:
        return 1.0, None
    total_days = (ce - cs).days + 1
    o_start = max(cs, p_start) if p_start else cs
    o_end = min(ce, p_end) if p_end else ce
    overlap_days = max(0, (o_end - o_start).days + 1)
    frac = overlap_days / total_days
    if frac >= 1.0:
        return 1.0, None            # wholly inside the period: nothing to prorate
    return frac, {
        "coverage_start": cs.isoformat(), "coverage_end": ce.isoformat(),
        "coverage_days": total_days, "days_in_period": overlap_days,
        "overlap_start": o_start.isoformat(), "overlap_end": o_end.isoformat(),
        "proration_fraction": frac, "proration_basis": "inclusive_calendar_days",
    }


def pricing_date(a, cov) -> tuple:
    """(date, basis): the date `a`'s consumption is priced at in this run.

    A usable window decides it whenever there is one, as it decides membership: the
    overlap's start for a share prorated into the period (`cov`, from coverage_overlap),
    otherwise the window's start. A bill dated 5 January 2026 for December 2025's power is
    December 2025 consumption, so 2025 prices it: the residual-mix year, the contractual
    instruments it may draw on (Scope 2 Quality Criterion 4: an instrument is issued as
    close as possible to the period of the consumption it is applied to), the spend CPI
    year and the data-quality year. Without a window the record's date prices it.
    """
    if cov is not None:
        return cov["overlap_start"], "consumption_window_overlap_start"
    if window_declared(a):
        return _parse_iso_date(a.coverage_start).isoformat(), "consumption_window_start"
    return a.date, "record_date"


def factor_gases(factor: EmissionFactor) -> dict:
    """Per-gas masses (kg gas per activity unit) for a factor with a gas breakdown.

    Delegates to ``gwp.gas_masses_for_factor``, which is THE assembler: CO2/CH4/N2O
    come from their columns and every other gas — the HFCs, PFCs, SF6 and NF3 that
    complete the Kyoto basket — from the ``factor_gas_masses`` association table.
    Keeping that knowledge in one place is what stops the two stores drifting apart;
    this function stays as the calc-engine-facing name its callers already use.
    """
    return gas_masses_for_factor(factor)


def compute_activity_co2e(quantity: Optional[float], unit: str, factor: EmissionFactor,
                          gwp_set: Optional[str] = None) -> float:
    """kg CO2e for one activity.

    The quantity is converted from the activity's unit into the factor's unit
    BEFORE multiplying. Incompatible units raise ``UnitConversionError`` and a
    None/non-finite/non-numeric quantity raises ``QuantityError`` (a subclass) —
    a wrong-by-orders-of-magnitude number is worse than a rejected row (Gap 1).

    If the factor carries a per-gas breakdown AND ``gwp_set`` is given, the GWP
    set is applied HERE, at calculation time (Gap 2: the AR5/AR6 switch changes
    the number). Otherwise the pre-aggregated ``factor.value`` is used.
    """
    if factor is None:
        raise ValueError("no emission factor supplied")
    qty_in_factor_unit = convert(quantity, unit, factor.unit)
    if gwp_set and getattr(factor, "has_gas_breakdown", False):
        gases = factor_gases(factor)
        for g, mass in gases.items():
            if mass is None or not math.isfinite(mass):
                raise FactorValueError(
                    f"factor {factor.id} has a missing/non-finite {g} mass ({mass!r})")
            # The aggregate `value` column has a non-negative CHECK constraint for exactly
            # this reason; the per-gas path bypassed it, so a negative gas mass turned a
            # source into a sink that netted silently into the GROSS total. Removals have
            # their own separately-reported channel (RemovalRecord) and must go through it.
            if mass < 0:
                raise FactorValueError(
                    f"factor {factor.id} has a NEGATIVE {g} mass ({mass!r}) — a negative "
                    f"factor would net a removal into the gross emissions total. Record "
                    f"removals as RemovalRecord rows, which are reported separately.")
        return qty_in_factor_unit * co2e_from_gases(gases, gwp_set)
    if factor.value is None or not math.isfinite(factor.value):
        raise FactorValueError(
            f"factor {factor.id} has a missing/non-finite value ({factor.value!r})")
    return qty_in_factor_unit * factor.value


class LineExcluded(Exception):
    """An activity a run covers and cannot price: the run's counter it goes to (`bucket`), why
    (`error`; None where it has no factor), and what puts it right (`fix`: another "factor",
    the "row", its "unit", its "day", or the "reference" data it needs)."""

    def __init__(self, bucket: str, error: Optional[str], fix: str):
        super().__init__(error)
        self.bucket, self.error, self.fix = bucket, error, fix


def price_line(db: Session, a, qty: Optional[float], priced_on: Optional[str], gwp_set: str,
               period: Optional[ReportingPeriod]) -> tuple:
    """(kg CO2e before the entity's share, the spend normalisation or None) of the activity
    `a` for its quantity `qty` in the period, priced as of `priced_on`; or LineExcluded.

    THE rule for what a run leaves out: compute_co2e asks it, and so does the remedy of a
    partial run (remedy_steps.left_out), of the activities as they are now."""
    # In a period-scoped run a row with neither a date nor a window cannot be attributed
    # to the period, so it is kept but counted as a data_error (never silently dropped). A
    # window places and prices a row that has no date.
    if period is not None and _parse_iso_date(a.date) is None and not window_declared(a):
        raise LineExcluded("data_errors", "missing/malformed date in a period-scoped run", "day")
    if not a.factor:
        raise LineExcluded("unmapped", None, "factor")
    # Aggregate factors bake a GWP vintage into `value`, so a vintage
    # mismatch is unresolvable at calc time. Per-gas factors are vintage-
    # free: GWP is applied below from the requested set, so no check needed.
    if (not a.factor.has_gas_breakdown and a.factor.gwp_set and gwp_set
            and a.factor.gwp_set.upper() != gwp_set.upper()):
        raise LineExcluded("gwp_mismatch",
                           f"factor GWP set {a.factor.gwp_set} != requested {gwp_set}", "factor")
    if a.quantity is not None and a.quantity < 0:
        raise LineExcluded("data_errors", "negative quantity", "row")
    # Location-based Scope 2 is the grid average, however the line was bound (CC-06),
    # and a factor whose method is unknown prices nothing.
    refused = run_refusal(a, scope_of(a.scope, a.category)[0])
    if refused:
        raise LineExcluded("data_errors", refused, "factor")
    if method_of(a.factor.method_type) != SPEND_BASED:
        try:
            return compute_activity_co2e(qty, a.unit, a.factor, gwp_set=gwp_set), None
        except QuantityError as exc:          # None / non-finite / non-numeric quantity
            raise LineExcluded("data_errors", str(exc), "row")
        except FactorValueError as exc:       # bad factor value / per-gas mass
            raise LineExcluded("data_errors", str(exc), "factor")
        except UnitConversionError as exc:    # incompatible / ambiguous / malformed
            raise LineExcluded("unit_errors", str(exc), "unit")
    # Spend-based EEIO: normalize the amount to the factor's currency and base year
    # (inflation + base-year FX), fail-closed on missing reference data, then apply the
    # per-currency factor.
    try:
        amount = float(qty)
        if not math.isfinite(amount):
            raise ValueError("non-finite amount")
    except (TypeError, ValueError):
        raise LineExcluded("data_errors", "non-numeric/non-finite spend amount", "row")
    day = _parse_iso_date(priced_on)
    try:
        spend = normalize_spend(db, amount, a.unit, day.year if day else None,
                                a.factor.unit, a.factor.base_year)
    except SpendNormalizationError as exc:
        raise LineExcluded("data_errors", str(exc), "factor" if a.factor.base_year is None
                           else "day" if day is None else "reference")
    if a.factor.value is None or not math.isfinite(a.factor.value):
        raise LineExcluded("data_errors",
                           f"factor {a.factor_id} has a missing/non-finite value", "factor")
    return spend["amount_in_factor_currency"] * a.factor.value, spend


class _InstrumentPool:
    """Volume-matched market-instrument allocation for one run (Scope 2 Guidance Ch. 4).

    Instruments are consumed cumulatively across the run's electricity activities
    in hierarchy order; a contractual instrument covers at most its
    ``coverage_kwh`` and the remainder falls through to the next instrument or
    the grid-average (location) rate. Instruments whose GWP vintage differs from
    the run's requested set are never applied (mirrors the aggregate-factor
    vintage check). Dated instruments never match activities with missing or
    malformed dates (unknown date != carte blanche).
    """

    def __init__(self, instruments: List[MarketInstrument], run_gwp_set: str):
        self.instruments = sorted(
            instruments, key=lambda i: (_INSTRUMENT_RANK.get(i.instrument_type, 2), i.id))
        self.remaining = {i.id: i.coverage_kwh for i in self.instruments}  # None = unbounded
        self.run_gwp_set = run_gwp_set
        # Volume honesty (see coverage_statement): the total electricity load the pool
        # was offered, and every instrument that was ELIGIBLE for some of it — eligible,
        # not consumed, because an instrument the pool never reached is still a declared
        # claim over this inventory and is exactly what a duplicate submission looks like.
        self.load_kwh = 0.0
        self.applicable_ids = set()
        # Per instrument, the load it was ELIGIBLE for — the only load its declaration
        # could ever be matched against. Comparing a declaration with the run's TOTAL
        # load hides the common case: a REC dated to one month, declaring the whole
        # year's volume, is within the annual total and over-declares its month many
        # times over.
        self.eligible_kwh = {}
        # Scope 2 lines whose energy carrier nothing identifies, and the contractual
        # instruments eligible for them (note_unidentified).
        self.unidentified = set()
        self.unidentified_eligible = set()
        self.unidentified_residual = set()
        self.skipped_vintage = sorted({
            i.id for i in self.instruments
            if i.gwp_set and run_gwp_set and i.gwp_set != run_gwp_set})

    def _applies(self, inst: MarketInstrument, activity_date: Optional[str],
                 activity_market: Optional[str]) -> bool:
        if inst.gwp_set and self.run_gwp_set and inst.gwp_set != self.run_gwp_set:
            return False
        # Geography / market matching (Scope 2 Guidance Ch. 7 quality criteria): a
        # contractual instrument may only cover consumption on the SAME market. A
        # DECLARED market that differs from the consumption's grid excludes the
        # instrument — this is what stops a US REC covering German load. A NULL
        # market on either side can't be verified, so the instrument still applies
        # but the allocation is flagged market_unverified (see allocate()).
        if (inst.market and activity_market
                and inst.market.strip().upper() != activity_market.strip().upper()):
            return False
        start = _parse_iso_date(inst.start_date)
        end = _parse_iso_date(inst.end_date)
        if start or end:
            adate = _parse_iso_date(activity_date)
            if adate is None:
                return False        # dated instrument never covers an undated activity
            if start and adate < start:
                return False
            if end and adate > end:
                return False
        return True

    def note_unidentified(self, activity_id: int, activity_date: Optional[str],
                          activity_market: Optional[str], residual_mix: bool) -> None:
        """A Scope 2 line no name identifies as electricity (energy_carrier.carrier None).

        It is never offered to the pool, so an instrument that would have covered it was
        absent from the statement below: a certificate for the whole load, held against
        'UK electricity', surfaced nowhere and the market figure repeated the location
        one (CC-05). Recorded by the same eligibility test allocation uses. So is a
        residual mix that would price it as electricity (`residual_mix`, the caller's
        reference-table verdict, or the org's own residual_mix instrument): with no
        instrument held, its market figure was the location one all the same."""
        self.unidentified.add(activity_id)
        eligible = [i for i in self.instruments
                    if self._applies(i, activity_date, activity_market)]
        self.unidentified_eligible.update(
            i.id for i in eligible if i.instrument_type != "residual_mix")
        if residual_mix or any(i.instrument_type == "residual_mix" for i in eligible):
            self.unidentified_residual.add(activity_id)

    def coverage_statement(self) -> dict:
        """Declared contractual volume against the load it was offered.

        Scope 2 Guidance Ch. 4 lets a contractual instrument cover at most the
        consumption it is matched to. Allocation alone cannot notice the converse
        problem: that MORE certificate volume was declared than the organisation
        consumed. Two submissions of one REC, or two RECs each covering the whole load,
        simply queue up and the surplus is never challenged — the market figure falls to
        the first instrument's rate and the second is silently absorbed.

        So the comparison is made once per run and stated. Over-declaration is an
        overstatement of the renewable claim, not an arithmetic detail, and it is
        reported rather than netted away.

        `determinable` is False when a CONTRACTUAL instrument declares no volume at all
        (coverage_kwh NULL = unbounded). An unbounded certificate is a claim over the
        whole inventory with no volume behind it, which is the 100%-renewable shape of
        this very defect, so the question is not answered "no" — it is answered "cannot
        be decided", and `over_declared` is None rather than False. An absent figure is
        never a pass.
        """
        contractual = [i for i in self.instruments
                       if i.instrument_type != "residual_mix"
                       and i.id in self.applicable_ids]
        unbounded = sorted(i.id for i in contractual if i.coverage_kwh is None)
        declared = round(sum(i.coverage_kwh for i in contractual
                             if i.coverage_kwh is not None), 6)
        load = round(self.load_kwh, 6)
        determinable = not unbounded

        # Per instrument, against the load IT could reach. An instrument dated or
        # market-scoped to part of the inventory can sit inside the annual total while
        # claiming many times the consumption it is actually matched to.
        per_instrument = []
        excess_eligible = 0.0
        for i in contractual:
            eligible = round(self.eligible_kwh.get(i.id, 0.0), 6)
            if i.coverage_kwh is None:
                per_instrument.append({"instrument_id": i.id, "declared_kwh": None,
                                       "eligible_load_kwh": eligible,
                                       "over_declared_kwh": None})
                continue
            over_i = round(max(0.0, i.coverage_kwh - eligible), 6)
            excess_eligible += over_i
            per_instrument.append({"instrument_id": i.id,
                                   "declared_kwh": round(i.coverage_kwh, 6),
                                   "eligible_load_kwh": eligible,
                                   "over_declared_kwh": over_i})
        excess_eligible = round(excess_eligible, 6)

        # Either test failing is an over-declaration: the aggregate catches duplicates
        # of one certificate, the per-instrument test catches a declaration aimed at
        # load it can never cover.
        over_total = declared > load
        over = (over_total or excess_eligible > 0) if determinable else None
        return {
            "load_kwh": load,
            "declared_contractual_kwh": declared,
            "contractual_instruments": sorted(i.id for i in contractual),
            "unbounded_contractual_instruments": unbounded,
            "per_instrument": per_instrument,
            "determinable": determinable,
            "over_declared": over,
            "over_declared_kwh": (round(max(declared - load, excess_eligible), 6) if over
                                  else (0.0 if determinable else None)),
            # Instruments eligible ONLY for Scope 2 load whose carrier nothing identified:
            # declared, offered to no electricity, compared with nothing above.
            "unidentified_carrier": {
                "activity_ids": sorted(self.unidentified),
                "instruments_not_applied": sorted(
                    self.unidentified_eligible - self.applicable_ids),
                # ...and those a residual mix would have priced, as electricity.
                "residual_mix_not_applied": sorted(self.unidentified_residual),
            },
            "reason": (
                "a contractual instrument declares no coverage_kwh, so the volume "
                "claimed over this inventory is unbounded and cannot be compared with "
                "the load consumed" if not determinable
                else "declared contractual coverage exceeds the electricity load it was "
                     "offered against — more certificate volume is claimed than was "
                     "consumed" if over_total
                else "a contractual instrument declares more volume than the load it is "
                     "eligible for — its dates or market confine it to less consumption "
                     "than it claims" if over
                else "declared contractual coverage is within the load consumed"),
        }

    def allocate(self, kwh: float, activity_date: Optional[str],
                 activity_market: Optional[str], grid_rate_per_kwh: float,
                 residual: Optional[dict] = None,
                 line_co2e_gross: float = 0.0) -> dict:
        """Cover ``kwh`` from the pool; price whatever is left at the RESIDUAL MIX.

        Scope 2 Guidance: uncovered load takes the residual mix — the grid average with
        the attributes other purchasers already claimed removed — NOT the plain grid
        average, which double counts those attributes and understates the market figure.
        When no residual mix resolves, the previous grid-average arithmetic is kept
        verbatim (fail-open on the number) and the gate reports it (fail-closed on the
        disclosure). A rate is never invented and never raised to meet the grid rate.
        """
        allocations = []
        needed = kwh
        co2e = 0.0
        self.load_kwh += kwh
        # Computed pool-wide, BEFORE the allocation loop, for the same reason
        # skipped_market is: the loop breaks as soon as the load is covered, so an
        # instrument sitting behind a duplicate would never be examined and the
        # over-declaration it represents would be invisible.
        for _inst in self.instruments:
            if self._applies(_inst, activity_date, activity_market):
                self.applicable_ids.add(_inst.id)
                self.eligible_kwh[_inst.id] = self.eligible_kwh.get(_inst.id, 0.0) + kwh
        # Instruments excluded because their DECLARED market differs from this
        # consumption's grid — computed pool-wide (like skipped_vintage) so the audit
        # signal is complete and id-order-independent, not dependent on whether the
        # loop happened to reach the instrument before coverage was exhausted.
        skipped_market = sorted({
            inst.id for inst in self.instruments
            if inst.market and activity_market
            and inst.market.strip().upper() != activity_market.strip().upper()})
        market_unverified_kwh = 0.0  # kWh covered where the market could not be verified
        for inst in self.instruments:
            if needed <= 0:
                break
            if not self._applies(inst, activity_date, activity_market):
                continue
            rem = self.remaining[inst.id]
            take = needed if rem is None else min(rem, needed)
            if take <= 0:
                continue
            co2e += take * inst.kg_co2e_per_kwh
            if rem is not None:
                self.remaining[inst.id] = rem - take
            needed -= take
            unverified = not (inst.market and activity_market)
            if unverified:
                market_unverified_kwh += take
            allocations.append({
                "instrument_id": inst.id,
                "instrument_type": inst.instrument_type,
                "instrument_market": inst.market,
                "market_match": "unverified" if unverified else "matched",
                "kg_co2e_per_kwh": inst.kg_co2e_per_kwh,
                "kwh_covered": take,
                "undated_instrument": not (inst.start_date or inst.end_date),
            })
        # `covered` keeps its established meaning (everything the instrument pool took),
        # so the frozen `kwh_contractual` key is NOT re-scoped — summary.py and issb_s2.py
        # read it off already-filed runs, and re-scoping a frozen key rewrites history.
        covered = kwh - needed
        # An org-supplied residual_mix instrument is NOT a contractual attribute claim —
        # it is that org's own residual rate. Counting it in the contractual figure made
        # summary report 100% contractual coverage for an org holding ZERO contractual
        # instruments, contradicting this run's own frozen statement. `kwh_contractual`
        # keeps its established meaning (every pool leg) because filed runs read it; the
        # rank-0-only figure is a NEW key, so no history is re-scoped.
        rank0 = sum(x["kwh_covered"] for x in allocations
                    if x.get("instrument_type") != "residual_mix")
        kwh_residual = covered - rank0          # org residual legs

        rate = (residual or {}).get("rate")
        if needed > 0 and rate is not None:
            co2e += needed * rate
            kwh_residual += needed
            # Close the per-line ledger: sum(kwh_covered) + kwh_grid_fallback == kwh.
            allocations.append({
                "instrument_id": None,
                "instrument_type": "residual_mix",
                "source": "reference",
                "reference_rate_id": (residual or {}).get("reference_rate_id"),
                "kg_co2e_per_kwh": rate,
                "kwh_covered": needed,
                "market_match": "matched" if activity_market else "unverified",
            })
            needed = 0.0
        elif needed > 0:
            # EXACT PASSTHROUGH when the pool took nothing: kwh * (co2e_gross / kwh) is not
            # bit-identical to co2e_gross in float, and a zero-instrument org's market total
            # must not drift by a ULP purely because it now walks this path.
            co2e += (line_co2e_gross if (not allocations and needed == kwh)
                     else needed * grid_rate_per_kwh)
        basis = ("contractual_instrument" if rank0 >= kwh and allocations
                 else "residual_mix" if kwh_residual > 0 and rank0 <= 0
                 else "partial_contractual_residual_mix" if kwh_residual > 0
                 else "partial_contractual" if allocations
                 else "grid_average_fallback")
        return {"co2e": co2e, "kwh": kwh, "kwh_contractual": covered,
                "kwh_contractual_rank0": rank0,
                "kwh_residual_mix": kwh_residual,
                "kwh_grid_fallback": needed, "method_basis": basis,
                "activity_market": activity_market,
                "kwh_market_unverified": market_unverified_kwh,
                "instruments_skipped_market": skipped_market,
                "allocations": allocations,
                "instruments_skipped_gwp_vintage": self.skipped_vintage}


FINANCED_FINGERPRINT_VERSION = "v2"


def _financed_fingerprint(positions, version: str = FINANCED_FINGERPRINT_VERSION) -> str:
    """Hash of the position attributes that FEED a frozen Cat 15 figure.

    Versioned because the attribute set grew: v2 adds `currency`, which became an input
    to a DISCLOSED figure once the IFRS S2 exposure coverage started converting it (a
    position restated from USD to JPY changes the filed % covered). A run frozen under v1
    is still compared under v1 — bumping the format for every existing filing would read
    as "the positions changed since it was filed" on runs where nothing changed.
    """
    def _row(p):
        row = (f"{p.id}:{p.outstanding_amount}:{p.attribution_denominator}:"
               f"{p.investee_scope1_tco2e}:{p.investee_scope2_tco2e}:"
               f"{p.investee_scope3_tco2e}:{p.as_of_date}")
        return row if version == "v1" else f"{row}:{p.currency}"

    parts = sorted(_row(p) for p in positions)
    return f"fp-{version}:" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


# GHG Protocol Land Sector and Removals Guidance — the removals dimension version.
LSRG_VERSION = "ghgp-lsrg-2022"


def _removals_fingerprint(records) -> str:
    # attribute_retained / credit_registry / credit_serial_if_sold are hashed so a
    # POST-FILING SALE of an already-filed removal (which R4 only reads from FROZEN
    # detail) moves the fingerprint and is caught by the forgery gate (R5).
    parts = sorted(
        f"{r.id}:{r.removal_category}:{r.method}:{r.scope}:{r.record_kind}:"
        f"{r.quantity_tco2e}:{r.entity_id}:{r.reverses_record_id}:{r.as_of_date}:"
        f"{r.attribute_retained}:{r.credit_registry}:{r.credit_serial_if_sold}"
        for r in records)
    return "rm-v1:" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def financed_included_positions(positions, financed_as_of: Optional[str]):
    """The positions that actually feed a run's Cat 15 figure — those dated at/before the
    as_of cutoff, compared as dates; pcaf.portfolio_financed selects with this, so the
    figure and the staleness fingerprint cover one set. A position dated AFTER the cutoff
    is not in the filed figure, so adding/editing it must NOT mark the run stale."""
    if not financed_as_of:
        return list(positions)
    cutoff = _parse_iso_date(financed_as_of)
    if cutoff is None:
        return list(positions)
    out = []
    for p in positions:
        d = _parse_iso_date(p.as_of_date)
        if d is not None and d <= cutoff:
            out.append(p)
    return out


def compute_co2e(db: Session, organisation_id: int, gwp_set: str = "AR6",
                 reporting_period_id: Optional[int] = None,
                 include_financed: Optional[bool] = None,
                 financed_as_of: Optional[str] = None,
                 financed_include_scope3: bool = True,
                 include_removals: Optional[bool] = None,
                 removals_as_of: Optional[str] = None) -> CalculationRun:
    """Create a NEW immutable calculation run for one organisation and return it.

    Prior runs are never mutated or deleted (Gap 5), and the calculation is scoped
    to a single organisation's activities (Gap 6 / multi-tenancy). Every activity
    lands in exactly one bucket — mapped | unmapped | unit_errors | data_errors |
    gwp_mismatch — recorded on the run's frozen coverage snapshot; excluded
    activities are surfaced, never silently dropped (Gap 4).

    If ``reporting_period_id`` is supplied it must belong to this organisation and
    not be frozen; only activities whose (parsed) date falls inside the period are
    computed, and activities with missing/malformed dates become data_errors —
    they cannot be attributed to a period, so they must not silently vanish.
    """
    period = None
    if reporting_period_id is not None:
        period = db.get(ReportingPeriod, reporting_period_id)
        if period is None or period.organisation_id != organisation_id:
            raise ReportingPeriodError("reporting period not found for this organisation")
        if period.frozen:
            raise ReportingPeriodError("reporting period is frozen; cannot create a new run")

    # The run's activity set — the SAME definition the staleness check uses.
    acts = activities_in_scope(db, organisation_id, period)

    # Hoisted once per run (was an N+1 query inside the loop).
    instruments = db.query(MarketInstrument).filter(
        MarketInstrument.organisation_id == organisation_id).all()
    pool = _InstrumentPool(instruments, gwp_set)
    # Residual mix resolved ONCE per distinct (market, year) the run touches, then reused.
    _rm_cache: dict = {}
    _rm_rollup: dict = {}      # (market_key, year_key) -> frozen statement accumulator

    def _residual_for(mkey, yr):
        k = (mkey, yr)
        if k not in _rm_cache:
            _rm_cache[k] = resolve_reference_rate(db, mkey, yr, gwp_set)
        return _rm_cache[k]

    # --- GHG Protocol Ch.3 organisational boundary -----------------------------
    org = db.get(Organisation, organisation_id)
    approach = ((org.consolidation_approach if org else None) or "operational_control").strip()
    cons_reason = org.consolidation_approach_reason if org else None
    entities = live_entities(db, organisation_id).all()
    ent_by_id = {e.id: e for e in entities}       # loaded ONCE — no N+1 in the loop
    total_non_consolidated = 0.0
    per_entity = {}   # entity_key -> {"gross","consolidated","n","weight","basis","resolved"}

    run = CalculationRun(
        organisation_id=organisation_id,
        reporting_period_id=reporting_period_id,
        created_at=_utcnow_iso(),
        gwp_set=gwp_set,
        # Frozen like the GWP vintage and for the same reason: changing it moves
        # every interval on its own, so a later reader must be able to tell which
        # compilation this run's uncertainty came from.
        pedigree_method=PEDIGREE_METHOD,
        status="pending",
        total_activities=len(acts),
        mapped=0, unmapped=0, unit_errors=0, data_errors=0, gwp_mismatch=0,
        total_co2e=0.0,
        activities_fingerprint=activities_fingerprint(acts),
        boundary_version=BOUNDARY_VERSION,
        consolidation_approach=approach,
        consolidation_reason=cons_reason,
        consolidation_fingerprint=consolidation_fingerprint(approach, cons_reason, entities),
    )
    errors = []
    # A line, pool or ratio that is not finite (1e308 L of diesel) refuses the run as it
    # is flushed, before SQLite can bind a NaN as NULL; the except below rolls it back.
    watch = guard_run(db, run)
    try:
        db.add(run)
        db.flush()  # assign run.id for the line-item FK

        line_items = []
        total = 0.0          # location-based total (headline)
        total_market = 0.0   # dual reporting: Scope 2 swapped to market basis
        total_biogenic = 0.0 # ISO 14067: separate pool, never netted into totals
        biogenic_undetermined = 0  # lines whose share of that pool is unknown
        dq_weighted_sum = 0.0  # emissions-weighted data-quality accumulator
        _p_start = _parse_iso_date(period.start_date) if period else None
        _p_end = _parse_iso_date(period.end_date) if period else None
        for a in acts:
            # Temporal straddle: a declared consumption window overlapping the period
            # boundary contributes only its overlapping share. `_qty` replaces a.quantity
            # everywhere below — the emissions figure, the biogenic pool and the Scope 2
            # kWh must all be on the SAME prorated basis or the line contradicts itself.
            _frac, _cov = coverage_overlap(a, _p_start, _p_end)
            # The EFFECTIVE date for period-sensitive pricing: the consumption's own
            # vintage, read from the window whenever there is one (pricing_date) — the
            # residual-mix year, spend base year, DQ year and instrument matching alike.
            _eff_date, _eff_basis = pricing_date(a, _cov)
            _qty = (a.quantity * _frac) if a.quantity is not None else None
            try:
                co2e, spend_steps = price_line(db, a, _qty, _eff_date, gwp_set, period)
            except LineExcluded as exc:
                setattr(run, exc.bucket, getattr(run, exc.bucket) + 1)
                if exc.error:
                    errors.append({"activity_id": a.id, "error": exc.error})
                continue
            per_gas = a.factor.has_gas_breakdown
            _pdate = _parse_iso_date(_eff_date)

            # --- GHG Protocol Ch.3 organisational boundary ------------------------
            # entity_id NULL = the reporting org itself => share 1.0 (every pre-boundary
            # row), so this is a no-op until entities exist.
            _ent = ent_by_id.get(a.entity_id) if a.entity_id is not None else None
            if a.entity_id is not None and _ent is None:
                # Dangling or CROSS-TENANT entity_id (ent_by_id is org-scoped, so another
                # tenant's entity is never resolvable). Fail-OPEN on the number — the
                # emission is real — and fail-CLOSED on the disclosure via the gate.
                # Its own bucket: keying this to "self" would both mis-attribute the
                # emissions and mark the reporting entity itself unresolved.
                _w, _basis, _resolved = 1.0, "unresolved_entity_not_found", False
                _key = f"e:{a.entity_id}"
            else:
                _w, _basis, _resolved = entity_weight(approach, _ent)
                _key = "self" if _ent is None else f"e:{_ent.id}"
            co2e_gross = co2e
            # The WEIGHTED value is what gets stored AND summed, so
            # `sum(location line items) == run.total_co2e` — the invariant an assurer
            # walks — holds by construction. Weighting at the total instead would make
            # every line-summing consumer report gross while the run reported
            # consolidated. The gross -> share -> consolidated walk is not lost: it is
            # frozen in `details` and re-aggregated in run_entity_boundary.
            co2e = co2e_gross * _w
            total_non_consolidated += (co2e_gross - co2e)
            _b = per_entity.setdefault(_key, {
                "gross": 0.0, "consolidated": 0.0, "scope1": 0.0, "scope2": 0.0, "n": 0,
                "off": 0, "weight": _w, "basis": _basis, "resolved": _resolved, "entity": _ent})
            _b["gross"] += co2e_gross
            _b["consolidated"] += co2e
            _b["n"] += 1
            _b["off"] += boundary_days.off_days(
                _ent, boundary_days.consumed(a), _p_start, _p_end) or 0
            if not _resolved:
                _b["resolved"] = False

            dq = line_dq(a.factor, a, a.mapping_basis, _pdate.year if _pdate else None)
            detail = {
                "consolidation": {
                    "entity_key": _key,
                    "entity_id": a.entity_id,
                    "approach": approach,
                    "share_factor": _w,          # UNROUNDED — no rounding rule exists
                    "share_basis": _basis,
                    "resolved": _resolved,
                    "gross_co2e": co2e_gross,
                    "consolidated_co2e": co2e,
                },
                "factor_id": a.factor_id,
                # The factor's IDENTITY, frozen — not just its value. The methodology
                # statement every renderer publishes ("EF sources: DEFRA v2024") used to
                # join the LIVE source/version columns, so re-labelling or re-versioning
                # a factor in place silently rewrote that sentence on runs already filed,
                # and the drift detector — which compared only `value` — could not see it.
                # Frozen here, a filed run keeps the statement it was filed with and any
                # drift in these fields becomes detectable.
                "factor_provenance": {
                    "source": a.factor.source,
                    "version": a.factor.version,
                    "year": a.factor.year,
                    "geography": a.factor.geography,
                },
                "activity_unit": a.unit,
                "factor_unit": a.factor.unit,
                "quantity": _qty,
                "quantity_as_recorded": a.quantity,
                "temporal_proration": _cov,
                "pricing_date": {"date": _eff_date, "basis": _eff_basis},
                "calc_method": "per_gas" if per_gas else "aggregate",
                # GHG Protocol Scope 3 method hierarchy + LCA system boundary —
                # the lineage an assurer needs to check for double counting and
                # to compute the primary-data share.
                "method_type": method_of(a.factor.method_type),
                "lca_boundary": a.factor.lca_boundary,
                # ecoinvent pedigree data-quality score + lognormal uncertainty.
                "data_quality": dq,
                # The declared classification chain's measured contribution, frozen
                # so a later concordance revision cannot move a filed interval.
                "crosswalk": crosswalk_verdict(db, a),
            }
            if spend_steps is not None:
                detail["spend_normalization"] = spend_steps
            if per_gas:
                gases = factor_gases(a.factor)
                detail["gwp_set_applied"] = gwp_set
                detail["gases_kg_per_unit"] = gases
                detail["gwp_values"] = {g: gwp(g, gwp_set) for g in gases}
            else:
                detail["gwp_set"] = a.factor.gwp_set
                detail["factor_value"] = a.factor.value

            # Biogenic CO2 tracked as its own pool (ISO 14067), never in total_co2e.
            #
            # The quantity has to be derived the SAME WAY the fossil figure was, or the
            # two sit on different bases inside one line. For a spend_based factor the
            # fossil figure used normalize_spend — CPI-adjusted to the factor's base year
            # and FX-converted at the base-year rate — while this branch re-derived it
            # with a raw convert() of the recorded spend. Across currencies that is not
            # merely a different number: convert() has no rate for GBP->USD and raises,
            # and the comment claiming it "cannot fail here" was reasoning about the
            # NON-spend path only. It was latent while no loader could store
            # kg_co2_biogenic; the generic loader's column now loads one on any factor.
            #
            # A factor of biogenic origin with NO figure (services/biogenic) leaves the
            # line's share unknown, and with it the pool: never 0.0, which would say the
            # fuel burned released no biogenic CO2. The reason is frozen on the line.
            _bio_per_unit, _bio_reason = factor_biogenic(a.factor)
            if _bio_per_unit is not None:
                if spend_steps is not None:
                    qty_fu = spend_steps["amount_in_factor_currency"]
                else:
                    qty_fu = convert(_qty, a.unit, a.factor.unit)
                # Weighted too, or the ISO 14067 biogenic pool would sit on a different
                # (gross) basis from the consolidated total reported beside it.
                biogenic_gross = qty_fu * _bio_per_unit
                biogenic = biogenic_gross * _w
                detail["biogenic_co2e_gross"] = biogenic_gross
                detail["biogenic_co2e"] = biogenic
                total_biogenic += biogenic
            elif _bio_reason is not None:
                detail["biogenic_co2e_gross"] = None
                detail["biogenic_co2e_reason"] = _bio_reason
                # 0 x an unknown is exactly 0: a line weighted out of the consolidation
                # adds nothing to the consolidated pool, whatever its figure.
                detail["biogenic_co2e"] = 0.0 if _w == 0 else None
                if _w != 0:
                    biogenic_undetermined += 1

            # Scope classification: explicit declaration > category rule > flagged default.
            # An unrecognised category defaults to Scope 3 but records scope_source
            # so the assumption is visible in the frozen lineage and the summary.
            #
            # The DERIVED scope is frozen on the line item (EmissionLineItem.scope +
            # details["scope_source"]) and is NEVER written back to the activity — same
            # doctrine as ghgp_category. The write-back that used to sit here re-entered
            # this branch as "explicit" on the NEXT run over identical data, so the
            # assumed-scope caveat disappeared from the summary (a reader could no longer
            # tell a preparer's declaration from a machine guess), and no later
            # SCOPE_RULES entry could ever reach the activity again.
            scope, scope_source = scope_of(a.scope, a.category)
            detail["scope_source"] = scope_source
            # IFRS S2 ¶29(a)(iv) per-entity Scope 1 / Scope 2 split. Uses the same
            # WEIGHTED (consolidated) co2e that feeds `total` — the location basis, to
            # match the headline `scope2_location_based`. Accumulated once per activity,
            # BEFORE the market-based line is built, so a Scope 2 activity is never
            # double-counted into scope2 here.
            if scope == "1":
                _b["scope1"] += co2e
            elif scope == "2":
                _b["scope2"] += co2e

            # --- GHGP Scope 3 category (frozen; never written back to the activity) ---
            ghgp_cat, ghgp_src, cands = derive_ghgp_category(scope, a.category, a.ghgp_category)
            # The activity's own category is frozen too, so the Scope 3 breakdown never
            # has to join back to the live ActivityRecord (reproduction contract).
            detail["activity_category"] = a.category
            detail["ghgp_category"] = ghgp_cat
            detail["ghgp_category_source"] = ghgp_src
            detail["ghgp_category_candidates"] = cands
            detail["ghgp_standard_version"] = GHGP_STANDARD_VERSION
            detail["ghgp_map_version"] = CATEGORY_MAP_VERSION
            if ghgp_cat is not None:
                t = taxonomy()[ghgp_cat]
                # Deliberate redundancy: the frozen evidence is human-readable without
                # the software, and a later taxonomy edit can be DETECTED (never
                # silently applied to a filed run).
                detail["ghgp_category_name"] = t["name"]
                detail["ghgp_min_boundary"] = t["min_boundary"]
                # Freeze the VERDICT, not the input: factor.lca_boundary is a live
                # catalog field, and correcting it later must not retroactively change
                # what a filed run claimed.
                _met, _basis, _token = boundary_verdict(ghgp_cat, a.factor.lca_boundary)
                detail["ghgp_min_boundary_met"] = _met
                # Which acceptance vocabulary produced that verdict, and the NORMALISED
                # token it was computed on. Freezing the INPUT beside the verdict is what
                # lets an assurer re-derive the verdict from the run's own record instead
                # of joining back to the live (and possibly since-corrected) factor row.
                detail["ghgp_boundary_policy_version"] = BOUNDARY_POLICY_VERSION
                detail["ghgp_boundary_token"] = _token
                detail["ghgp_boundary_verdict_basis"] = _basis
                detail["ghgp_sale_year_lifetime"] = t["sale_year_lifetime"]
            # WHO made each preparer declaration this line rests on, frozen with it and
            # read from the same row as the values above (services/attribution.py). A
            # line resting on none carries no key, so its lineage is unchanged.
            _declared_by = line_declarers(
                a, scope_source=scope_source, ghgp_category_source=ghgp_src,
                window_used=window_declared(a))
            if _declared_by:
                detail["declared_by"] = _declared_by
            line_items.append(EmissionLineItem(
                run_id=run.id, activity_id=a.id, scope=scope, method="location", co2e=co2e,
                details=json.dumps(detail),
            ))
            total += co2e
            dq_weighted_sum += co2e * dq["overall"]
            run.mapped += 1

            # GHG Protocol dual Scope 2: every Scope 2 activity ALSO gets a
            # market-based line item. Market instruments are ELECTRICITY
            # contracts, so they only ever apply to electricity — other Scope 2
            # commodities (heat/steam) fall back to the location figure.
            if scope == "2":
                # THE TRAP: the instrument pool prices contractual kWh at the
                # instrument's UNWEIGHTED rate, so a pre-weighted grid_rate would mix
                # bases and yield a plausible-looking but wrong market line. Run the
                # pool ENTIRELY in gross terms, then weight the result once.
                # Policy: the pool is consumed in GROSS kWh — a REC covers physical
                # MWh, not your equity share of them.
                market_co2e_gross, market_detail = co2e_gross, dict(detail)
                # Biogenic belongs to the (single) location line only; don't let it
                # appear twice across the location+market lineage pair.
                market_detail.pop("biogenic_co2e", None)
                market_detail.pop("biogenic_co2e_gross", None)
                market_detail.pop("biogenic_co2e_reason", None)
                # Electricity by what prices it: the activity's category, or the bound
                # factor's identity (services/energy_carrier.py). The literal category
                # 'electricity' alone left 'UK electricity' and a grid-factor line out.
                _carrier = energy_carrier(a.category, a.factor.category, a.factor.subcategory)
                is_electricity = _carrier == ELECTRICITY
                # NOT `and instruments`: an org holding ZERO contractual instruments is
                # exactly the population whose ENTIRE market figure was the location
                # figure, and the residual mix has to reach them or the fix is dead code
                # for the majority. With no instruments the pool covers nothing and the
                # exact-passthrough in allocate() keeps their number bit-identical.
                if is_electricity:
                    # Resolved BEFORE the conversion attempt: an electricity line whose
                    # unit cannot be converted still TOUCHED this market, and the statement
                    # artifact is complete-by-construction only if it says so.
                    _adate = _parse_iso_date(_eff_date)
                    _mk = market_key(a.geo)
                    _yr = _adate.year if _adate else None
                    _res = _residual_for(_mk, _yr)
                    _k = (_mk or MARKET_UNKNOWN, _yr or YEAR_UNKNOWN)
                    _b = _rm_rollup.setdefault(_k, {
                        "kwh_contractual": 0.0, "kwh_residual": 0.0, "kwh_grid": 0.0,
                        "grid_num": 0.0, "co2e_residual": 0.0, "co2e_grid": 0.0,
                        "gap": 0.0, "res": _res, "instrument_id": None,
                        "org_kwh": 0.0, "ref_kwh": 0.0, "unpriceable_lines": 0,
                        "grid_min": None, "grid_max": None})
                    try:
                        kwh = convert(_qty, a.unit, "kWh")
                        grid_rate = (co2e_gross / kwh) if kwh else 0.0   # GROSS on GROSS
                        # a.geo is the consumption's grid/market — instruments only
                        # cover matching-market load (a US REC can't zero DE consumption).
                        alloc = pool.allocate(kwh, _eff_date, a.geo, grid_rate,
                                              residual=_res, line_co2e_gross=co2e_gross)
                        market_co2e_gross = alloc.pop("co2e")
                        # MERGE, don't replace: a wholesale replace discarded factor_id,
                        # method_type, data_quality, scope_source and every ghgp_* key
                        # from the market line's frozen lineage.
                        market_detail = {**detail, **alloc}
                        market_detail.pop("biogenic_co2e", None)
                        market_detail.pop("biogenic_co2e_gross", None)
                        market_detail.pop("biogenic_co2e_reason", None)
                        # The grid rate is frozen for the FIRST time here: it was derived
                        # and thrown away before, which is exactly why the understatement
                        # a legacy run carries cannot be quantified after the fact.
                        market_detail.update({
                            "residual_mix_version": RESIDUAL_MIX_VERSION,
                            "residual_mix_market_key": _mk,
                            "residual_mix_year_key": _yr,
                            "residual_mix_status": _res["status"],
                            "residual_mix_rate_kg_per_kwh": _res.get("rate"),
                            "residual_mix_reference_rate_id": _res.get("reference_rate_id"),
                            "residual_mix_reference_rate_kg_per_kwh":
                                _res.get("reference_rate_kg_per_kwh"),
                            "residual_mix_gwp_match": _res.get("gwp_match"),
                            "grid_rate_kg_per_kwh": grid_rate,
                            "location_factor_geography": a.factor.geography,
                        })
                        # Every leg is bucketed EXACTLY once. Taking only the first org
                        # residual leg (and excluding all residual-typed legs from the
                        # contractual sum) dropped legs 2..n from every bucket: the frozen
                        # ledger stopped summing to consumption, grid_rate_avg inflated,
                        # and RM-B3 fired a FALSE inversion blocker on a correct run.
                        _line_org_kwh = 0.0
                        for _leg in alloc.get("allocations", []):
                            _lk = _leg.get("kwh_covered", 0.0)
                            if _leg.get("instrument_type") != "residual_mix":
                                _b["kwh_contractual"] += _lk
                            elif _leg.get("instrument_id") is not None:
                                _b["org_kwh"] += _lk
                                _line_org_kwh += _lk
                                _b["co2e_org"] = _b.get("co2e_org", 0.0) + _lk * _leg["kg_co2e_per_kwh"]
                                _b["co2e_residual"] += _lk * _leg["kg_co2e_per_kwh"]
                                _b["instrument_id"] = _leg["instrument_id"]
                                _ref = _res.get("reference_rate_kg_per_kwh")
                                if _ref is not None:
                                    # PROVABLE understatement only, and CONSOLIDATED: the
                                    # disclosed market total is share-weighted, so an
                                    # unweighted gap beside it is the like-for-like error.
                                    _b["gap"] += max(
                                        0.0, _ref - _leg["kg_co2e_per_kwh"]) * _lk * _w
                            else:
                                _b["ref_kwh"] += _lk
                                _b["co2e_residual"] += _lk * _leg["kg_co2e_per_kwh"]
                        _b["kwh_residual"] = _b["org_kwh"] + _b["ref_kwh"]
                        _b["kwh_grid"] += alloc.get("kwh_grid_fallback", 0.0)
                        # Weighted over the UNCOVERED remainder only. Averaging over all
                        # electricity (including contractually covered load on a dirtier
                        # factor) produced a "grid average" the residual mix was compared
                        # against but never drawn from — a false RM-B3 inversion on a
                        # correct run.
                        _unc = (alloc.get("kwh_residual_mix", 0.0) + _line_org_kwh
                                + alloc.get("kwh_grid_fallback", 0.0))
                        _b["grid_num"] += grid_rate * _unc
                        _b["grid_den"] = _b.get("grid_den", 0.0) + _unc
                        # Spread of the location grid rates in this market. When a
                        # contractual instrument covers only PART of the market's load and
                        # the remainder falls back to each line's OWN grid rate, WHICH line
                        # the instrument happened to cover changes the market total — an
                        # arbitrary, undisclosed choice. Frozen so the sensitivity can be
                        # bounded and disclosed rather than silently resolved.
                        if kwh > 0:
                            _b["grid_min"] = (grid_rate if _b.get("grid_min") is None
                                              else min(_b["grid_min"], grid_rate))
                            _b["grid_max"] = (grid_rate if _b.get("grid_max") is None
                                              else max(_b["grid_max"], grid_rate))
                        _b["co2e_grid"] += alloc.get("kwh_grid_fallback", 0.0) * grid_rate
                    except UnitConversionError as exc:
                        market_detail["method_basis"] = "grid_average_fallback"
                        market_detail["fallback_reason"] = str(exc)
                        _b["unpriceable_lines"] += 1
                elif _carrier is None:
                    # Not "not electricity": nothing names this line's carrier. Priced at
                    # the grid average as before, but said so, and any instrument that
                    # would have covered it is reported (pool.note_unidentified).
                    market_detail["method_basis"] = "grid_average_fallback"
                    market_detail["fallback_reason"] = (
                        "scope 2 energy carrier not identified: neither the activity "
                        "category nor the bound factor names electricity, heat, steam, "
                        "cooling or a fuel, so no electricity instrument was applied")
                    # As electricity it would take the residual mix where one is published,
                    # and where its market or year is unknown that cannot be ruled out.
                    _adate = _parse_iso_date(_eff_date)
                    _mk, _yr = market_key(a.geo), (_adate.year if _adate else None)
                    pool.note_unidentified(a.id, _eff_date, a.geo, not (_mk and _yr) or (
                        _residual_for(_mk, _yr).get("rate") is not None))
                else:
                    market_detail["method_basis"] = "grid_average_fallback"
                    market_detail["fallback_reason"] = \
                        "non-electricity scope 2: electricity instruments not applicable"
                # What this line was priced as, None included: the energy figures count as
                # electricity what the run did (services/run_electricity.py).
                market_detail["scope2_carrier"] = _carrier
                market_co2e = market_co2e_gross * _w
                market_detail["consolidation"] = {
                    **detail["consolidation"],
                    "gross_co2e": market_co2e_gross,
                    "consolidated_co2e": market_co2e,
                }
                line_items.append(EmissionLineItem(
                    run_id=run.id, activity_id=a.id, scope=scope, method="market",
                    co2e=market_co2e, details=json.dumps(market_detail),
                ))
                total_market += market_co2e
            else:
                total_market += co2e          # already weighted

        db.add_all(line_items)
        run.total_co2e = total
        run.total_co2e_market = total_market
        run.total_biogenic_co2e = None if biogenic_undetermined else total_biogenic
        # Emissions-weighted data-quality score (1 best .. 5 worst); 0.0 = no data.
        run.data_quality_score = round(dq_weighted_sum / total, 3) if total else 0.0
        run.notes = json.dumps(errors)
        run.scope2_coverage_statement = json.dumps(pool.coverage_statement())
        run.total_co2e_non_consolidated = total_non_consolidated

        # --- Freeze the organisational boundary onto the run ---
        # One row per entity the org holds INCLUDING entities weighted 0.0 and entities
        # with no activities (those rows ARE the "other investees excluded" list the
        # disclosure clauses ask for), plus always exactly one 'self' row. Complete by
        # construction: an assurer sees the whole entity population, not an absence.
        frozen_at_b = _utcnow_iso()
        _rows = [("self", None)] + [(f"e:{e.id}", e) for e in entities]
        part_of_period = {}             # entity id -> its row, for one inside for only part
        for key, e in _rows:
            agg = per_entity.get(key, {})
            if key in per_entity:
                w, basis, resolved = agg["weight"], agg["basis"], agg["resolved"]
            else:
                # Declared but contributed nothing to this run — still freeze its verdict.
                w, basis, resolved = entity_weight(approach, e)
            row = RunEntityBoundary(
                run_id=run.id, entity_key=key, entity_id=(e.id if e else None),
                entity_name=(e.name if e else (org.name if org else "reporting organisation")),
                entity_ref=(e.entity_ref if e else None),
                accounting_category=(e.accounting_category if e else "reporting_org"),
                equity_share_pct=(e.equity_share_pct if e else None),
                equity_share_basis=(e.equity_share_basis if e else None),
                financial_control=(e.financial_control if e else None),
                joint_financial_control=(e.joint_financial_control if e else None),
                operational_control=(e.operational_control if e else None),
                control_rationale=(e.control_rationale if e else None),
                in_consolidated_accounting_group=(
                    e.in_consolidated_accounting_group if e else True),
                effective_from=(e.effective_from if e else None),
                effective_to=(e.effective_to if e else None),
                approach=approach, share_factor=w, share_basis=basis, resolved=resolved,
                group_class=group_class(e),
                gross_co2e=agg.get("gross", 0.0),
                consolidated_co2e=agg.get("consolidated", 0.0),
                scope1_consolidated_co2e=agg.get("scope1", 0.0),
                scope2_consolidated_co2e=agg.get("scope2", 0.0),
                line_count=agg.get("n", 0),
                boundary_version=BOUNDARY_VERSION, frozen_at=frozen_at_b,
                # WHO asserted these facts, frozen with them (services/attribution.py).
                declared_actor=(e.declared_actor if e else None),
                declared_actor_user_id=(e.declared_actor_user_id if e else None),
                declared_at=((e.declared_at or e.created_at) if e else None),
            )
            if e is not None and boundary_days.cut_short(e, _p_start, _p_end):
                row.off_days_count = agg.get("off", 0)
                part_of_period[e.id] = row
            db.add(row)
        # Activities pointing at an entity that does not exist for this org get their
        # own frozen row too — otherwise the run would carry emissions attributed to a
        # bucket the boundary statement never mentions.
        _covered = {k for k, _ in _rows}
        for key, agg in per_entity.items():
            if key in _covered:
                continue
            db.add(RunEntityBoundary(
                run_id=run.id, entity_key=key, entity_id=None,
                entity_name=f"unknown entity ({key})", accounting_category="unknown",
                approach=approach, share_factor=agg["weight"], share_basis=agg["basis"],
                resolved=False, group_class="unclassified",
                gross_co2e=agg["gross"], consolidated_co2e=agg["consolidated"],
                scope1_consolidated_co2e=agg.get("scope1", 0.0),
                scope2_consolidated_co2e=agg.get("scope2", 0.0),
                line_count=agg["n"],
                boundary_version=BOUNDARY_VERSION, frozen_at=frozen_at_b,
            ))

        # --- Freeze the Scope 2 residual-mix statement onto the run ---
        # ONE ROW PER (market, year) the run's electricity touched, INCLUDING markets fully
        # covered by contractual instruments (status 'fully_contractual', zeros). Complete
        # by construction, the same doctrine as RunEntityBoundary and RunScope3Declaration:
        # an assurer sees the whole market population rather than having to notice an absence.
        _rm_frozen_at = _utcnow_iso()
        for (_mk, _yk), _b in sorted(_rm_rollup.items()):
            _res = _b["res"]
            _kwh_res, _kwh_grid = _b["kwh_residual"], _b["kwh_grid"]
            _kwh_all = _b["kwh_contractual"] + _kwh_res + _kwh_grid
            _rate = (_b["co2e_residual"] / _kwh_res) if _kwh_res > 0 else None
            # Status names the bucket's DOMINANT outcome, but a bucket can be MIXED
            # (part priced at residual, part still at grid). The gate therefore keys its
            # grid-priced rules on kwh_priced_at_grid, never on status equality — keying
            # them on status made every rule unreachable for a market that had any org
            # residual leg at all, however much load still fell through to the grid.
            if _b.get("unpriceable_lines"):
                # An electricity line whose unit will not convert to kWh contributes no
                # quantity, so a zeroed bucket would otherwise read as a clean
                # 'fully_contractual' market — a FALSE completeness claim about load that
                # was in fact priced at the location grid average.
                _status, _rate = "unpriceable", None
            elif _kwh_res <= 0 and _kwh_grid <= 0:
                _status, _rate = "fully_contractual", None
            elif _kwh_grid > 0 and _kwh_res <= 0:
                # Nothing was priced at a residual: name WHY, so the right rule fires.
                _rate = None
                if _mk == MARKET_UNKNOWN:
                    _status = "market_unknown"
                elif _yk == YEAR_UNKNOWN:
                    _status = "year_unknown"
                elif _res["status"] == "not_published":
                    _status = "not_published"
                else:
                    _status = "unresolved_no_reference_data"
            elif _b["org_kwh"] >= _b["ref_kwh"]:
                _status = "org_instrument"
            else:
                _status = "reference_rate"
            db.add(RunResidualMixStatement(
                run_id=run.id, market_key=statement_market(_mk), year_key=_yk, status=_status,
                rate_kg_co2e_per_kwh=_rate,
                reference_rate_id=_res.get("reference_rate_id"),
                reference_rate_kg_co2e_per_kwh=_res.get("reference_rate_kg_per_kwh"),
                instrument_id=_b["instrument_id"],
                gwp_match=_res.get("gwp_match"), gas_basis=_res.get("gas_basis"),
                publisher=_res.get("publisher"), publication=_res.get("publication"),
                kwh_contractual=_b["kwh_contractual"],
                kwh_priced_at_residual=_kwh_res, kwh_priced_at_grid=_kwh_grid,
                grid_rate_avg_kg_per_kwh=((_b["grid_num"] / _b["grid_den"])
                                          if _b.get("grid_den") else None),
                grid_rate_min_kg_per_kwh=_b.get("grid_min"),
                grid_rate_max_kg_per_kwh=_b.get("grid_max"),
                co2e_at_residual_kg=_b["co2e_residual"], co2e_at_grid_kg=_b["co2e_grid"],
                gap_consolidated_co2e_kg=_b["gap"],
                org_rate_kg_co2e_per_kwh=((_b.get("co2e_org", 0.0) / _b["org_kwh"])
                                          if _b["org_kwh"] > 0 else None),
                gwp_vintage_mismatch=bool(_res.get("gwp_vintage_mismatch")),
                unpriceable_lines=_b.get("unpriceable_lines", 0),
                residual_mix_version=RESIDUAL_MIX_VERSION, frozen_at=_rm_frozen_at,
            ))
        run.scope2_residual_mix_version = RESIDUAL_MIX_VERSION

        # --- Freeze the Scope 3 completeness statement onto the run ---
        # EXACTLY 15 rows, ALWAYS. A category the org never screened is frozen as
        # 'undeclared' — a first-class status, not an absent row — so the run's
        # exclusion statement is complete by construction: an assurer sees fifteen
        # statements rather than an absence they have to notice.
        live_decls = []
        if reporting_period_id is not None:
            live_decls = db.query(Scope3CategoryDeclaration).filter(
                Scope3CategoryDeclaration.organisation_id == organisation_id,
                Scope3CategoryDeclaration.reporting_period_id == reporting_period_id).all()
        by_cat = {d.category: d for d in live_decls}
        frozen_at = _utcnow_iso()
        for c in CATEGORIES:
            d = by_cat.get(c)
            db.add(RunScope3Declaration(
                run_id=run.id, category=c,
                status=d.status if d else "undeclared",
                declaration_id=d.id if d else None,
                justification=d.justification if d else None,
                screening_estimate_tco2e=d.screening_estimate_tco2e if d else None,
                screening_method=d.screening_method if d else None,
                materiality_threshold_pct=d.materiality_threshold_pct if d else None,
                criteria=d.criteria if d else None,
                minimum_boundary_met=d.minimum_boundary_met if d else None,
                temporal_basis=d.temporal_basis if d else None,
                basis_units_sold=d.basis_units_sold if d else None,
                basis_lifetime_years=d.basis_lifetime_years if d else None,
                basis_per_unit_annual_co2e_kg=(
                    d.basis_per_unit_annual_co2e_kg if d else None),
                method_description=d.method_description if d else None,
                calculation_tools=d.calculation_tools if d else None,
                primary_data_pct=d.primary_data_pct if d else None,
                gross_exposure_total=d.gross_exposure_total if d else None,
                gross_exposure_currency=d.gross_exposure_currency if d else None,
                screened_at=d.screened_at if d else None,
                ghgp_standard_version=GHGP_STANDARD_VERSION,
                frozen_at=frozen_at,
                # WHO made the screen, frozen with it: the live row is upserted in place,
                # so a later re-declaration must not rewrite who stood behind this one.
                declared_actor=d.declared_actor if d else None,
                declared_actor_user_id=d.declared_actor_user_id if d else None,
            ))
        run.ghgp_standard_version = GHGP_STANDARD_VERSION
        run.ghgp_map_version = CATEGORY_MAP_VERSION
        # Frozen, not looked up later: a profile edit must not retroactively change what
        # a past run's screening was challenged against. Only a recognised sector is
        # frozen — an unrecognised string would read as a prior that silently never fired.
        _org = db.get(Organisation, run.organisation_id)
        _sector = getattr(_org, "sector", None)
        run.organisation_sector = _sector if sectors.is_valid(_sector) else None
        # Stated at run level too: a run with zero Scope 3 lines must still say which
        # acceptance vocabulary it was computed under.
        run.ghgp_boundary_policy_version = BOUNDARY_POLICY_VERSION
        # Stamps this run as computed UNDER the temporal-basis requirement. Runs frozen
        # before this keep NULL and are only warned, never blocked (the anti-cliff rule).
        run.scope3_temporal_basis_version = TEMPORAL_BASIS_VERSION
        # Detects the screen being EDITED after the run that filed it.
        run.scope3_declaration_fingerprint = declarations_fingerprint(live_decls)

        # --- Scope 3 Category 15 = PCAF financed emissions, frozen onto the run ---
        # Cat 15 IS gross Scope 3, so it must be an attribute of the immutable run
        # (the assurance unit), not of a render-time request. total_co2e and the
        # pedigree data-quality score are NEVER touched — positions are a live
        # ledger on a different (PCAF) data-quality scale; the DISCLOSED total in the
        # renderers is what adds financed emissions.
        from .pcaf import portfolio_financed
        from ..models import FinancedPosition, RunFinancedLine
        all_positions = db.query(FinancedPosition).filter(
            FinancedPosition.organisation_id == organisation_id).all()
        if include_financed is None:
            include_financed = len(all_positions) > 0
        if include_financed:
            from .dates import stored_day     # a kept legacy period end, as its day
            period_end = stored_day(period.end_date) if period is not None else None
            as_of = financed_as_of or period_end
            pf = portfolio_financed(db, organisation_id,
                                    include_scope3=financed_include_scope3, as_of=as_of)
            if pf.get("as_of_filtered_empty"):
                # The as_of cutoff excluded EVERY position although the org holds some.
                # Do NOT freeze a false zero: leave financed_co2e None (not evaluated)
                # so the gate blocks the filing, and record the as_of so the message is
                # accurate ("as_of excluded every position") rather than "never tried".
                run.financed_co2e = None
                run.financed_as_of = as_of
                run.financed_include_scope3 = financed_include_scope3
                run.financed_fingerprint = None
            else:
                by_id = {p.id: p for p in all_positions}
                # Positions are held in their own currencies; IFRS S2 B58-B63's "% of
                # gross exposure covered" measures them against ONE declared gross
                # exposure. The conversion is frozen HERE, at the run's own as_of year,
                # because the renderer may not join the live fx_rates table (a corrected
                # rate must not move a filed run's disclosed percentage). Where no rate
                # is loaded, the refusal reason is frozen instead — never a guessed rate.
                from .pcaf import freeze_exposure_conversion
                _decl15 = by_cat.get(15)
                _exp_ccy = getattr(_decl15, "gross_exposure_currency", None)
                _exp_date = _parse_iso_date(as_of or "")
                _exp_year = _exp_date.year if _exp_date else None
                for ln in pf["lines"]:
                    p = by_id.get(ln["position_id"])
                    _exp_fx = freeze_exposure_conversion(
                        db, p.currency if p else None,
                        p.outstanding_amount if p else None, _exp_ccy, _exp_year)
                    # Freeze the FULL attribution lineage: an assurer must be able to
                    # walk outstanding / denominator x investee emissions = financed,
                    # and the exposure is needed for IFRS S2 B58-B63's % covered.
                    db.add(RunFinancedLine(
                        run_id=run.id, position_id=ln["position_id"], ghgp_category=15,
                        co2e=ln["financed_total_tco2e"] * 1000.0,   # tCO2e -> kg (explicit)
                        details=json.dumps({
                            **ln,
                            "outstanding_amount": p.outstanding_amount if p else None,
                            "attribution_denominator": p.attribution_denominator if p else None,
                            "currency": p.currency if p else None,
                            "investee_scope1_tco2e": p.investee_scope1_tco2e if p else None,
                            "investee_scope2_tco2e": p.investee_scope2_tco2e if p else None,
                            "investee_scope3_tco2e": p.investee_scope3_tco2e if p else None,
                            "position_as_of_date": p.as_of_date if p else None,
                            "unit_note": "kg (PCAF tCO2e x1000)",
                            "pcaf_standard": "PCAF Part A Financed Emissions (Dec 2022)",
                            **_exp_fx})))
                run.financed_co2e = pf["financed_emissions_tco2e"]["total"] * 1000.0
                run.financed_as_of = as_of
                run.financed_include_scope3 = financed_include_scope3
                # Fingerprint only the positions that FED the figure (the as_of-included
                # set), so a position dated AFTER the cutoff — not in this figure — can be
                # added/edited without false-flagging a correctly-filed run as stale.
                included = [p for p in all_positions
                            if p.id in {ln["position_id"] for ln in pf["lines"]}]
                run.financed_fingerprint = _financed_fingerprint(included)

        # --- Inventory REMOVALS (GHG Protocol Land Sector & Removals) ---
        # A fourth frozen pool on the financed template, but arithmetic INVERTED:
        # removals SUBTRACT into a render-time net, never touching total_co2e. Removals
        # occur WITHIN the boundary, so each is weighted by the SAME entity share the
        # emissions use (else net = consolidated emissions - gross removals mixes bases).
        from ..models import RemovalRecord, RunRemovalLine
        # A VOIDED record was entered by mistake (POST /removals/{id}/void): in no run.
        rq = db.query(RemovalRecord).filter(
            RemovalRecord.organisation_id == organisation_id,
            RemovalRecord.voided_at.is_(None))
        if reporting_period_id is not None:
            rq = rq.filter(RemovalRecord.reporting_period_id == reporting_period_id)
        rem = rq.order_by(RemovalRecord.id).all()
        if include_removals is None:
            include_removals = len(rem) > 0
        if include_removals:
            run.removals_lsrg_version = LSRG_VERSION      # the dimension WAS evaluated
            from .dates import stored_day     # a kept legacy period end, as its day
            from .removals import counted_by_as_of      # by day, as the gate's R5 reads it
            rem_as_of = removals_as_of or (stored_day(period.end_date) if period is not None
                                           else None)
            included_rem = counted_by_as_of(rem, rem_as_of)[0]
            if rem and not included_rem:
                # FALSE-ZERO GUARD: an as_of that excludes every record must NOT freeze
                # a fabricated clean zero. Leave None so the gate blocks (R2).
                run.total_removals_co2e = None
                run.removals_reversed_co2e = None
                run.removals_as_of = rem_as_of
                run.removals_fingerprint = None
            else:
                gross_rem = 0.0
                reversed_rem = 0.0
                for r in included_rem:
                    _rent = ent_by_id.get(r.entity_id) if r.entity_id is not None else None
                    if r.entity_id is not None and _rent is None:
                        _rw, _rbasis, _rres = 1.0, "unresolved_entity_not_found", False
                    else:
                        _rw, _rbasis, _rres = entity_weight(approach, _rent)
                    gross_kg = r.quantity_tco2e * 1000.0
                    cons_kg = gross_kg * _rw
                    if r.entity_id in part_of_period:       # of a day it states, or of none
                        part_of_period[r.entity_id].off_days_count += boundary_days.off_days(
                            _rent, (_parse_iso_date(r.as_of_date),) * 2, _p_start, _p_end)
                    permanence_class = "high" if r.removal_category == "technological" else "low"
                    db.add(RunRemovalLine(
                        run_id=run.id, removal_record_id=r.id,
                        removal_category=r.removal_category, scope=r.scope,
                        record_kind=r.record_kind, co2e=cons_kg,
                        details=json.dumps({
                            "consolidation": {"entity_id": r.entity_id, "approach": approach,
                                              "share_factor": _rw, "share_basis": _rbasis,
                                              "resolved": _rres, "gross_co2e": gross_kg,
                                              "consolidated_co2e": cons_kg},
                            "method": r.method,
                            "quantification_method": r.quantification_method,
                            "storage_medium": r.storage_medium,
                            "expected_durability_years": r.expected_durability_years,
                            "monitoring_method": r.monitoring_method,
                            "monitoring_period_years": r.monitoring_period_years,
                            "reversal_accounting": r.reversal_accounting,
                            "attribute_retained": r.attribute_retained,
                            "credit_registry": r.credit_registry,
                            "credit_serial_if_sold": r.credit_serial_if_sold,
                            "reverses_record_id": r.reverses_record_id,
                            "uncertainty_pct": r.uncertainty_pct, "buffer_pct": r.buffer_pct,
                            "vintage_year": r.vintage_year, "as_of_date": r.as_of_date,
                            "gwp_set": gwp_set, "permanence_class": permanence_class,
                            "unit_note": "kg (tCO2e x1000); positive removal quantity",
                            "lsrg_note": "GHG Protocol Land Sector & Removals: reported "
                                         "separately, never netted into gross total_co2e"})))
                    if r.record_kind == "reversal":
                        reversed_rem += cons_kg
                    else:
                        gross_rem += cons_kg
                run.total_removals_co2e = gross_rem
                run.removals_reversed_co2e = reversed_rem
                run.removals_as_of = rem_as_of
                run.removals_fingerprint = _removals_fingerprint(included_rem)

        # --- Freeze the screening state onto the run ---
        # ADVISORY, never a refusal: the run is always produced. The engine's own
        # contract (above) is that every activity lands in a visible bucket and
        # nothing is silently dropped, so a gate that refused to produce a run at
        # all would be the first mechanism here to leave NO evidence artifact
        # behind. Blockers are reported at DISCLOSURE time by
        # screening.completeness(), where the reader sees the figure and the reason
        # to doubt it together.
        screening_freeze_onto_run(db, run, organisation_id, _utcnow_iso())

        # --- Freeze WHO MADE EACH JUDGEMENT this run rests on ---
        # After every other freeze, because it reads them: the Scope 3 and entity
        # deciders come from the frozen rows written above, the activity declarations'
        # deciders from this run's own lines. Measured now and never again, so nothing done after
        # the run can rewrite what its evidence pack says, or move its content_hash.
        from .attribution import freeze_statement as _freeze_attribution
        db.flush()
        run.attribution_statement = json.dumps(
            _freeze_attribution(db, run, _utcnow_iso()), sort_keys=True, default=str)

        # A run that EXCLUDED activities must not call itself "complete". Every
        # exclusion already lands in a visible bucket with a reason (the contract
        # above), but the status is what a caller, an export and a reader check
        # first, and "complete" over a partial figure invites exactly the wrong
        # conclusion. The case that forced this: a customer loads the real DESNZ
        # file (AR5 aggregates) and runs with the platform default (AR6); every line
        # is excluded on vintage, and the run reported total_co2e 0.0 as "complete".
        # A zero called complete is worse than a refusal, because nothing prompts
        # the reader to look at the coverage snapshot.
        run.status = ("complete" if not (run.unmapped or run.unit_errors
                                         or run.data_errors or run.gwp_mismatch)
                      else "complete_with_exclusions")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        watch.stop()

    db.refresh(run)
    return run


# --- The scope-declaration gate -----------------------------------------------
#
# SCOPE_RULES (top of this file) classifies an UNRECOGNISED activity category as
# Scope 3 and records scope_source="assumed_scope3" on the line. That flag was
# surfaced as a caveat and nothing more, so a run in which EVERY category fell
# outside the ~28-key dictionary rendered Scope 1 = 0.0, Scope 2 = 0.0 and an
# intensity ratio of 0.0 — and the UK SECR renderer published all three as
# disclosure_ready with no blockers, beside a caveat naming the very activities
# that had been assumed out of them.
#
# A figure that is zero because the preparer declared no Scope 1 activity is a
# DIFFERENT FACT from one that is zero because the engine guessed Scope 3 for
# everything, and a renderer that cannot tell them apart must not certify either.
# This gate is what tells them apart, from FROZEN state only.
#
# Deliberately not conditioned on "and the Scope 1/2 figures are zero". Every
# assumed line is an activity assumed OUT of a mandatory Scope 1 + 2 figure on a
# machine guess, so one recognised gas line beside ninety-nine assumed ones would
# make that condition pass while ninety-nine activities stayed missing from the
# mandatory total. The gate is about the ASSUMPTION, not about the figure's
# arithmetic happening to land on zero.
SCOPE_GATE_VERSION = "scope-gate-v1"


def scope_declaration_completeness(db: Session, run, *, select: Optional[str] = "run_id"
                                   ) -> dict:
    """Blockers for a disclosure whose scope split rests on an ASSUMED scope, each with the
    call that clears it. `select` is the request parameter the run was chosen through.

    Read ONLY from what the run froze (``EmissionLineItem.details["scope_source"]``
    and ``["activity_category"]``) — never from the live ActivityRecord, whose
    category a preparer can edit after filing.

    The discharge is cheap and, unlike before, actually available: declare the
    scope with ``POST /activities/scope``, then compute the run again.
    """
    return remedies.served(scope_gate(db, run, select=select))


def scope_gate(db: Session, run, *, select: Optional[str] = "run_id") -> dict:
    """`scope_declaration_completeness`, its texts beside their calls."""
    def again(key):
        return lambda: remedy_steps.scope_again(db, run, key, select=select)
    assumed: dict = {}
    unassessable = 0
    for (details,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id == run.id,
            EmissionLineItem.method == "location").all():
        d = parse_detail(details)
        # `in`, not a truth test. A line frozen before scope_source existed carries
        # NO key, and reading that absence as "not assumed" is exactly the
        # fail-open this gate exists to close — it is reported as unassessable
        # instead, which is a refusal, not a pass.
        if "scope_source" not in d:
            unassessable += 1
            continue
        if d.get("scope_source") != "assumed_scope3":
            continue
        # The frozen category, for the same reason. A NULL frozen category is
        # reported under "?" rather than being dropped: it was still assumed.
        _cat = d["activity_category"] if "activity_category" in d else None
        _key = _cat if _cat is not None else "?"
        assumed[_key] = assumed.get(_key, 0) + 1

    blockers = remedies.GateTexts()
    if unassessable:
        blockers.refuse(
            "unrecorded", f"{unassessable} line(s) predate the scope_source freeze — whether their "
            f"scope was DECLARED by the preparer or ASSUMED by the engine is not "
            f"assessable from this run, and a mandatory Scope 1 / Scope 2 figure "
            f"cannot be certified over it", again("unrecorded"))
    if assumed:
        blockers.refuse(
            "assumed", f"scope was ASSUMED (not declared) for {sum(assumed.values())} activity "
            f"line(s) in categories {dict(sorted(assumed.items()))} — each is an "
            f"UNRECOGNISED category defaulted to Scope 3, so it is assumed OUT of the "
            f"mandatory Scope 1 + 2 figure and out of any intensity ratio built on it. "
            f"Purchased steam (Scope 2) and a refrigerant leak (Scope 1) are assumed "
            f"out the same way, and a zero Scope 1 / Scope 2 derived this way is a "
            f"GUESS, not a declaration that no such activity occurred", again("assumed"))
    return {
        "assessable": not unassessable,
        "blockers": blockers,
        "warnings": remedies.GateTexts(),
        "assumed_scope3_by_category": assumed,
        "lines_unassessable": unassessable,
        "version": SCOPE_GATE_VERSION,
    }

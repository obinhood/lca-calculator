"""Deterministic emission-factor resolution with an explicit review gate.

Only an EXACT match (category + subcategory-as-given + geography) may bind a
factor automatically. Coarser fallbacks (category+geo, category-only, fuzzy
subcategory suggestions) are returned as SUGGESTIONS with a basis + confidence
so a human can approve or override them (Gap 6) — a plausible-but-wrong factor
silently bound is an audit finding waiting to happen.

Selection is deterministic and vintage-aware: factors that have been superseded
(their id appears in the ``supersedes_id`` of another row of the same owner) are never
proposed, nor is a PACT factor whose supplier has superseded its footprint
(``pact_factor.usable_factor_clause``). The vintage of the activity's own year comes
first, then the newest year, then the newest id — never insertion order. Categories match
without regard to case. A tenant's PACT footprint is never bound automatically, and Scope 2
energy is never priced from a contractual factor (``resolver_rules``).
"""
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session
from rapidfuzz import process, fuzz
from typing import Optional, Tuple
from ..models import EmissionFactor, ActivityRecord, FactorGasMass, factor_visible_to
from .pact_factor import usable_factor_clause
from .calc_method import METHODS, SPEND_BASED, method_of, method_sql
from .resolver_rules import (activity_year as _activity_year, is_currency, known_method,
                             not_contractual, not_superseded, pact_only,
                             supplier_footprints, vintage_order)
from .units import are_compatible

# GHG Protocol Scope 3 calculation-method hierarchy (lower = preferred).
METHOD_RANK = {method: rank for rank, method in enumerate(METHODS)}

# Only proposals at or above this confidence bind without human review.
AUTO_BIND_THRESHOLD = 0.95

# Categories whose emission factor is LOCATION-SPECIFIC: a "Global" factor is NOT
# geography-agnostic for these (grid electricity/heat/steam vary enormously by
# region), so a Global match for a specific geography is a SUGGESTION requiring
# review, never a silent auto-bind. Combustion fuels (diesel, petrol, gas, flight)
# are chemistry-driven and location-agnostic, so their Global factors still bind.
GEO_SENSITIVE_CATEGORIES = {
    "electricity", "heat", "steam", "cooling", "district_heat", "district_heating",
    "purchased_heat", "grid", "electricity_generation",
}

CONFIDENCE = {
    "exact": 1.0,
    # An exact identity in another vintage: the activity's own year is not live in the
    # catalogue, so the newest binds, as documented, and the mapping says so (CC-04).
    "year_fallback": 0.95,
    # Same category+subcategory, but the factor is published with Global
    # geography (e.g. DEFRA flight factors): geography-agnostic by design,
    # so it binds automatically — unlike true geography fallbacks below.
    "exact_global": 0.95,
    "global_year_fallback": 0.95,
    # The tenant's own supplier footprint, on a row naming that supplier: offered for
    # review, never bound by a match (pact-numbers-02).
    "supplier_footprint": 0.9,
    "category_geo": 0.8,
    "fuzzy_subcategory": 0.75,
    "vintage_fallback": 0.7,
    "category_only": 0.6,
}


def _has_gas_breakdown_clause():
    """SQL for ``EmissionFactor.has_gas_breakdown`` — "this factor is vintage-free".

    The ORM property cannot be used in a WHERE clause, so the same rule is expressed
    here in SQL. It must stay in step with ``models.EmissionFactor.has_gas_breakdown``:
    any of the three mass columns set, OR at least one ``factor_gas_masses`` row (which
    is the only representation an SF6 or refrigerant factor has — it has no column-backed
    mass at all, so a columns-only test would call it aggregate-only and vintage-check a
    factor that has no vintage). tests/test_factors_gwp.py pins the two against each
    other over a matrix of factors so they cannot drift apart silently.
    """
    return or_(EmissionFactor.kg_co2.isnot(None),
               EmissionFactor.kg_ch4.isnot(None),
               EmissionFactor.kg_n2o.isnot(None),
               EmissionFactor.id.in_(select(FactorGasMass.factor_id)))


def scope2_energy(category: Optional[str], declared_scope: Optional[str] = None) -> bool:
    """Whether the activity is Scope 2 energy, priced location-based from the grid: the
    classification the run will make (calc.scope_of), and nothing else.

    A guess of its own, from a category naming electricity, took supplier data off Scope 3
    lines the run then priced as Scope 3 ('electric_car', DESNZ's 'managed assets-
    electricity'). A line that is Scope 3 at upload and declared Scope 2 later, bound to a
    contractual factor meanwhile, is refused by the run (resolver_rules.location_refusal)."""
    from .calc import scope_of
    return scope_of(declared_scope, category)[0] == "2"


def _base_query(db: Session, gwp_set: Optional[str], year: Optional[int],
                org_id: Optional[int] = None, *, activity_year: Optional[int] = None,
                contractual: bool = True, footprints: bool = False,
                only: Optional[int] = None):
    """Candidate factors: never superseded, visible to this tenant, deterministically ordered.

    `org_id` is the tenant the proposal is for. It gates visibility through
    models.factor_visible_to(), so another tenant's PACT supplier factor can never be
    auto-bound into this tenant's inventory — which would leak the supplier's figure
    through the resulting line item even though the factor row itself was never served.
    None sees platform reference data only.

    Order: preferred calculation method first (GHG Protocol Scope 3 hierarchy —
    supplier-specific beats average-data beats spend-based, however the method is cased),
    then the vintage of `activity_year` (the year the activity was consumed in, when
    known), then newest year, then newest id (resolver_rules.vintage_order). Never
    insertion order. `year` is a filter; `activity_year` only a preference, so a missing
    vintage falls back to the newest (CC-04 part B).

    A factor whose stored method is none of the four has no rank and is not a candidate
    (resolver_rules.known_method): it was ranked, and so bound, as average data.

    `contractual=False` leaves out supplier-specific and hybrid factors: Scope 2 energy
    is priced location-based from the grid (resolver_rules.not_contractual).
    `footprints` selects the tenant's PACT factors instead of every other factor: the
    tier ladder never offers one (resolver_rules.pact_only).

    A PACT supplier factor is a candidate only while its footprint is held and Active.
    Supersession of a PACT footprint never sets `supersedes_id` — the supplier's
    correction is a new footprint, not a catalogue row — so the first filter alone let an
    upload auto-bind, at basis exact, a figure its supplier had withdrawn.

    `only` is one factor to judge alone, superseded since or not (`proposed_state`).
    """
    method_rank = case(METHOD_RANK, value=method_sql())
    q = db.query(EmissionFactor)\
        .filter(not_superseded(org_id) if only is None else EmissionFactor.id == only)\
        .filter(usable_factor_clause())\
        .filter(factor_visible_to(org_id))\
        .filter(pact_only(footprints))\
        .filter(known_method())\
        .order_by(method_rank.asc(), *vintage_order(activity_year))
    if not contractual:
        q = q.filter(not_contractual())
    if gwp_set:
        # A factor's `gwp_set` describes the vintage baked into its AGGREGATE `value`.
        # A factor carrying per-gas masses is VINTAGE-FREE — the GWP set is applied to
        # those masses at calculation time — so for it the stamp describes a column the
        # calculation will not read, and filtering on it would reject a factor that
        # serves the requested set perfectly. That is not academic: the real DESNZ file
        # is published on AR5, so under the platform's AR6 default this filter rejected
        # every DEFRA factor, the vintage fallback below demoted each one under the
        # auto-bind threshold, and an entire inventory went to the review queue.
        q = q.filter(or_(EmissionFactor.gwp_set == gwp_set,
                         _has_gas_breakdown_clause()))
    if year:
        q = q.filter(EmissionFactor.year == year)
    return q


def resolve_factor(db: Session, category: str, subcategory: str, geo: str,
                   gwp_set: str = "AR6", year: Optional[int] = None,
                   org_id: Optional[int] = None,
                   unit: Optional[str] = None) -> Optional[EmissionFactor]:
    """Legacy helper: best factor by precedence, no basis information."""
    hit = propose_mapping(db, category, subcategory, None, geo, gwp_set=gwp_set, year=year,
                          org_id=org_id, unit=unit)
    return hit[0] if hit else None


def _norm_text(s: Optional[str]) -> str:
    """Case/punctuation-insensitive form for fuzzy matching ('Short-Haul Economy'
    and 'short_haul_economy' must compare equal)."""
    import re
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def suggest_subcategory(db: Session, category: str, text: str,
                        org_id: Optional[int] = None, candidates=None) -> Optional[str]:
    # Scoped too: the subcategory vocabulary is derived from factor rows, and an
    # unscoped DISTINCT would spell another tenant's supplier and product names
    # back to this one even though no factor value is returned. `candidates` is the
    # proposal's own candidate query: a subcategory only rows it excludes would carry
    # wins the fuzzy match and then finds no factor.
    base = (candidates.order_by(None) if candidates is not None
            else db.query(EmissionFactor).filter(factor_visible_to(org_id)))
    subs = [r[0] for r in base.with_entities(EmissionFactor.subcategory)
            .filter(func.lower(EmissionFactor.category) == func.lower(category))
            .distinct().all()]
    subs = [s for s in subs if s]
    if not subs:
        return None
    normalised = {_norm_text(s): s for s in subs}
    match = process.extractOne(_norm_text(text), list(normalised.keys()), scorer=fuzz.WRatio)
    if match and match[1] >= 75:
        return normalised[match[0]]
    return None


# How many candidates to examine when looking for a dimensionally usable one.
# A real catalogue publishes a handful of unit-of-measure siblings per fuel
# (DESNZ gives natural gas in kWh and in cubic metres), so this is small by
# nature; the cap only stops a pathological catalogue turning one proposal into
# a table scan.
_UNIT_SCAN_LIMIT = 50


def _first_usable(q, unit: Optional[str]):
    """The first candidate, in the query's deterministic order, whose unit the
    activity's quantity can actually be converted into.

    THE UNIT IS PART OF WHETHER A FACTOR MATCHES, and leaving it out was not a
    missing refinement — it silently produced wrong bindings. One (category,
    subcategory, geography, vintage) identity routinely holds several rows that
    differ ONLY in unit: `loaders/base.py` keeps unit in the supersession key, so
    UOM siblings all stay live, and `loaders/defra.py` emits one row per UOM. The
    pick among them was `EmissionFactor.id.desc()` — publication order in the
    source file. Reproduced before this change: a kWh gas bill against a DESNZ
    catalogue bound the cubic-metre factor at basis 'exact', confidence 1.0,
    status 'auto'; the run then reported total_co2e 0.0, status 'complete'.

    `unit=None` means the caller stated no constraint and the order alone decides
    — the behaviour `propose_mapping` had for every caller before. An activity
    with no unit passes "" instead, which is compatible with nothing, so it
    cannot auto-bind: an unknown unit is not a licence to guess.

    Spend in one currency against a spend-based factor quoted in another is usable
    too, when nothing in the activity's own currency is (CC-09). The engine prices it
    through the spend's CPI and the factor's base-year FX rate (spend.normalize_spend),
    and refuses the line with its reason when either is missing. Everywhere else a
    currency still converts only to itself.
    """
    if unit is None:
        return q.first()
    rows = q.limit(_UNIT_SCAN_LIMIT).all()
    for ef in rows:
        if are_compatible(unit, ef.unit or ""):
            return ef
    if is_currency(unit):
        for ef in rows:
            if method_of(ef.method_type) == SPEND_BASED and is_currency(ef.unit):
                return ef
    return None


def _propose(db: Session, category: str, subcategory: Optional[str],
             description: Optional[str], geo: str, gwp_set: Optional[str],
             year: Optional[int],
             org_id: Optional[int] = None,
             unit: Optional[str] = None, *, activity_year: Optional[int] = None,
             scope2: bool = False,
             only: Optional[int] = None) -> Optional[Tuple[EmissionFactor, str, float]]:
    q = _base_query(db, gwp_set, year, org_id, activity_year=activity_year,
                    contractual=not scope2, only=only)
    # The upload lowercases a category and a catalogue keeps its publisher's spelling
    # ('Fuels', 'UK electricity'), so categories compare without regard to case (CC-08).
    same_category = func.lower(EmissionFactor.category) == func.lower(category or "")

    def other_year(ef):
        # Known activity year, and the factor is not of it: the newest bound instead.
        return activity_year is not None and ef.year != activity_year

    # 1. Exact: category + subcategory-as-given (possibly empty) + geo.
    ef = _first_usable(q.filter(
        same_category,
        EmissionFactor.subcategory == (subcategory or ""),
        EmissionFactor.geography == (geo or "Global")), unit)
    if ef:
        if other_year(ef):
            return ef, "year_fallback", CONFIDENCE["year_fallback"]
        return ef, "exact", CONFIDENCE["exact"]

    # 1b. Exact category+subcategory against a Global-geography factor.
    if (geo or "Global") != "Global":
        ef = _first_usable(q.filter(
            same_category,
            EmissionFactor.subcategory == (subcategory or ""),
            EmissionFactor.geography == "Global"), unit)
        if ef:
            # A Global factor is only geography-agnostic for location-insensitive
            # categories (combustion fuels). For grid electricity/heat it must NOT
            # auto-bind (a Global grid factor on a low-carbon grid overstates
            # Scope 2 ~25x): route to review with category_geo-level confidence. That
            # holds for Scope 2 energy under any name ('uk electricity'), and for the
            # geo-sensitive categories whatever scope the run gives them.
            if scope2 or (category or "").lower() in GEO_SENSITIVE_CATEGORIES:
                return ef, "global_geo_sensitive", CONFIDENCE["category_geo"]
            if other_year(ef):
                return ef, "global_year_fallback", CONFIDENCE["global_year_fallback"]
            return ef, "exact_global", CONFIDENCE["exact_global"]

    # 1c. The tenant's own supplier footprint, on a row that names its supplier: a
    #     suggestion for review, never a binding (pact-numbers-02). After the exact
    #     tiers, so holding a footprint never takes an exact reference factor off a line;
    #     before the coarse ones, which would offer an average in its place. Not for
    #     Scope 2 energy, which a contractual factor never prices.
    if org_id is not None and (subcategory or "").strip() and not scope2:
        fq = supplier_footprints(
            _base_query(db, gwp_set, year, org_id, activity_year=activity_year,
                        footprints=True, only=only), org_id, category or "", subcategory)
        for geog in ((geo or "Global"), None):
            ef = _first_usable(fq if geog is None
                               else fq.filter(EmissionFactor.geography == geog), unit)
            if ef:
                return ef, "supplier_footprint", CONFIDENCE["supplier_footprint"]

    # 2. Fuzzy subcategory (suggestion only). Uses the GIVEN subcategory text when
    #    present (catches typos/case like "Short-Haul Economy"), else free-text
    #    description — a mistyped subcategory must not fall through to a
    #    subcategory-blind pick.
    fuzz_text = (subcategory or "").strip() or (description or "")
    if fuzz_text:
        sub = suggest_subcategory(db, category, fuzz_text, org_id, candidates=q)
        if sub:
            for geog in ((geo or "Global"), "Global"):
                ef = _first_usable(q.filter(
                    same_category,
                    EmissionFactor.subcategory == sub,
                    EmissionFactor.geography == geog), unit)
                if ef:
                    return ef, "fuzzy_subcategory", CONFIDENCE["fuzzy_subcategory"]

    # 3. Category + geo, any subcategory (coarse: review required).
    ef = _first_usable(q.filter(
        same_category,
        EmissionFactor.geography == (geo or "Global")), unit)
    if ef:
        return ef, "category_geo", CONFIDENCE["category_geo"]

    # 4. Category only (coarsest: review required).
    ef = _first_usable(q.filter(same_category), unit)
    if ef:
        return ef, "category_only", CONFIDENCE["category_only"]
    return None


def propose_mapping(db: Session, category: str, subcategory: Optional[str],
                    description: Optional[str], geo: str, gwp_set: str = "AR6",
                    year: Optional[int] = None,
                    org_id: Optional[int] = None,
                    unit: Optional[str] = None, *, activity_year: Optional[int] = None,
                    scope2: Optional[bool] = None,
                    only: Optional[int] = None) -> Optional[Tuple[EmissionFactor, str, float]]:
    """Best factor proposal as (factor, basis, confidence); None if nothing fits.

    `org_id` scopes the candidate set to what this tenant may see (models.
    factor_visible_to). Omitting it proposes from platform reference data only.
    `activity_year` prefers that vintage; `scope2` says the activity is Scope 2 energy
    (`scope2_energy`), and defaults to what its category alone says. `only` is the one
    factor to consider (`proposed_state`).
    """
    if scope2 is None:
        scope2 = scope2_energy(category)
    kw = {"activity_year": activity_year, "scope2": scope2, "only": only}
    hit = _propose(db, category, subcategory, description, geo, gwp_set, year, org_id, unit,
                   **kw)
    if hit:
        return hit
    # Vintage fallback: nothing under the requested GWP set — propose from any
    # vintage but ALWAYS route to review (the calc engine's vintage check still
    # guards aggregate factors at run time, so this cannot silently mix sets).
    hit = _propose(db, category, subcategory, description, geo, None, year, org_id, unit,
                   **kw)
    if hit:
        factor, basis, _ = hit
        return factor, f"{basis}+vintage_fallback", CONFIDENCE["vintage_fallback"]
    return None


def proposed_state(db: Session, activity: ActivityRecord, gwp_set: str = "AR6",
                   only: Optional[int] = None) -> Tuple[dict, str]:
    """What the mapping policy makes of `activity` as it is now, without writing anything:
    (the mapping columns as the policy leaves them, the journal action naming the outcome).

    Exact matches bind ("auto"); anything coarser only fills ``suggested_factor_id`` and
    waits in the review queue ("needs_review"); with nothing that fits, the status is
    "unmapped" and the rest is left as it was.

    A line released from a binding this policy made (pact_withdrawal.WITHDRAWN_AUTO_BASIS)
    is the policy's to bind again, and only that: anything less leaves it as released, in
    the review queue under the reason it is there. "unmapped" took it out of the queue, and
    a suggestion replaced that reason with an industry average, both before the supplier's
    correction could be materialised and bound.

    With `only`, what it makes of the activity were that factor the whole catalogue: whether
    the factor may bind by itself, which a better or a newer one beside it does not decide
    (mapping_decision asks it of the factor a line holds).
    """
    from .mapping_pass import MAPPING_COLUMNS
    from .pact_withdrawal import WITHDRAWN_AUTO_BASIS
    new = {c: getattr(activity, c) for c in MAPPING_COLUMNS}
    released = activity.mapping_basis == WITHDRAWN_AUTO_BASIS
    # The activity carries its own tenant, so auto-binding is scoped without the
    # caller having to remember: an activity can only ever bind a factor its own
    # organisation may see.
    # The activity carries its own unit, so an automatic binding is unit-checked
    # without the caller having to remember. "" rather than None when the activity
    # has no unit: nothing is compatible with an unknown unit, so it routes to a
    # human instead of binding on publication order.
    # Its own year picks the vintage, and its own scope decides whether a contractual
    # factor may price it.
    hit = propose_mapping(db, activity.category, activity.subcategory,
                          activity.description, activity.geo, gwp_set=gwp_set,
                          org_id=activity.organisation_id,
                          unit=(activity.unit or ""),
                          activity_year=_activity_year(activity),
                          scope2=scope2_energy(activity.category, activity.scope), only=only)
    if hit is not None and hit[2] >= AUTO_BIND_THRESHOLD:
        factor, basis, confidence = hit
        new.update(factor_id=factor.id, suggested_factor_id=None, mapping_status="auto",
                   mapping_basis=basis, mapping_confidence=confidence)
        return new, "auto_mapped"
    if released:
        return new, None                # as released: nothing to write, nothing to journal
    if hit is None:
        new["mapping_status"] = "unmapped"
        return new, "unmapped"
    factor, basis, confidence = hit
    new.update(suggested_factor_id=factor.id, mapping_status="needs_review",
               mapping_basis=basis, mapping_confidence=confidence)
    return new, "suggested"


def auto_map_activity(db: Session, activity: ActivityRecord,
                      gwp_set: str = "AR6") -> Optional[str]:
    """Apply the mapping policy (`proposed_state`) to one activity. Returns the status it
    leaves the activity in, or None when the activity was not this call's to decide: its
    row changed after it was read, or the factor proposed was withdrawn meanwhile
    (services/mapping_pass.settle). The activity is then expired, not written.

    Safe to re-run on ``needs_review`` activities: the suggestion is refreshed,
    and upgrades to auto-bind if the catalog has since gained an exact match.

    EVERY OUTCOME IS JOURNALLED. mapping_audit declares auto_mapped, suggested and
    unmapped among its actions, but only the human paths (approve, override, PACT bind)
    ever wrote an event — so an inventory bound entirely by this function produced a
    journal with ZERO entries, while the evidence pack reported the override-log gap as
    "CLOSED" over it. An automatic binding is still a binding decision, and it is the one
    an assuror is most likely to want to see.

    Only CHANGES are journalled. A pass re-proposes every unmapped activity on each
    upload, and an append-only log that repeats itself on every no-op re-run stops being
    readable. Uncommitted.

    ONE ACTIVITY. The application maps through `mapping_pass.map_pending`, which proposes
    for every row before it writes any. This writes as it goes, so a loop over it would
    hold SQLite's write lock from its first write to the commit.
    """
    from .mapping_pass import read_state, settle
    db.flush()                  # the row as stored is what the write compares against
    aid, read = activity.id, read_state(activity)
    return settle(db, [(activity, read, *proposed_state(db, activity, gwp_set))])[aid]

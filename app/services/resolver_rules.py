"""Which factors the resolver may offer an activity, and in which order.

The tier ladder lives in resolver.py. These are the rules it applies to every candidate,
each one a way an upload used to bind the wrong factor:

* a supersession is an owner's statement about its own rows (JT-3);
* a tenant's PACT footprint prices what its buyer binds, never what a match finds
  (pact-numbers-02);
* Scope 2 energy is priced from the grid, never from a contractual factor (CC-06). The
  run applies the same rule (`location_refusal`) to a line bound any other way;
* a factor whose stored method is none of the four is never offered, and the run refuses a
  line bound to one (`method_refusal`);
* the activity's own year picks the vintage (CC-04);
* a spend factor serves spend in any currency the engine can convert (CC-09).
"""
from datetime import date
from typing import Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import aliased

from ..models import EmissionFactor, ProductFootprint
from .calc_method import CONTRACTUAL_METHODS, METHODS, is_contractual, method_of, method_sql
from .pact_factor import PACT_FACTOR_SOURCE
from .units import _CURRENCIES


def location_refusal(activity, scope: str, factor=None) -> Optional[str]:
    """Why the run cannot price `activity` location-based, or None when it can.

    The resolver never offers a contractual factor to Scope 2 energy, but a line reaches a
    factor other ways: an override, an approved suggestion, a PACT bind, or a binding made
    while the line was Scope 3 and declared Scope 2 later. Each priced the LOCATION figure
    from a supplier's rate (CC-06). The line is refused with the remedy instead: no other
    factor is picked for it, since binding is the preparer's decision.

    The requests that leave a line so say it at once (mapping_decision.binding_warnings).
    `factor` is the one being bound there, before `activity.factor` is read again.
    """
    f = activity.factor if factor is None else factor
    if scope != "2" or f is None or not is_contractual(f.method_type):
        return None
    return (f"location-based Scope 2 is the grid average, and factor {f.id} states a "
            f"{f.method_type.strip()} rate (one supplier's or one contract's), so it cannot "
            f"price this line. Bind a grid-average factor "
            f"(POST /mappings/{activity.id}/override?factor_id=), and give the supplier's rate "
            "to the market-based figure as an instrument (POST /market_instruments?"
            "instrument_type=supplier_specific). Then recompute.")


def method_refusal(activity, factor=None) -> Optional[str]:
    """Why the run cannot price `activity` at all: the stored method of its factor is none
    the engine knows. None when it can.

    A load refuses such a method, but a row stored before keeps its text (calc_method), and
    was priced as average data: 1,000 USD of 2025 spend on an 'Economic' factor of 0.5
    kg/USD in 2020 money read 500 kg with no price alignment, where spend_based names the
    index that is missing. Refused in any unit: the method also decides the line's data
    quality and whether it counts as primary data.
    """
    f = activity.factor if factor is None else factor
    if f is None or method_of(f.method_type) in METHODS:
        return None
    return (f"factor {f.id} states its calculation method as {f.method_type.strip()!r}, which "
            f"is none of {', '.join(METHODS)}, so how it prices a quantity is unknown. Bind a "
            f"factor that states one of them "
            f"(POST /mappings/{activity.id}/override?factor_id=). Then recompute.")


def run_refusal(activity, scope: str, factor=None) -> Optional[str]:
    """Why the run leaves `activity` out for the factor it is bound to, or None: the one
    question asked by the run, and by each request that leaves a line bound."""
    return method_refusal(activity, factor) or location_refusal(activity, scope, factor)


def run_may_refuse():
    """SQL: the factors `run_refusal` can say something of."""
    return or_(method_sql().in_(CONTRACTUAL_METHODS), method_sql().notin_(METHODS))


def known_method():
    """SQL: a factor whose stored method is one the engine knows (`method_refusal`).

    Not offered as a suggestion either: approved, it would bind a line the run refuses."""
    return method_sql().in_(METHODS)


def not_superseded(org_id: Optional[int]):
    """SQL: the candidate is not superseded by another row of its OWN owner.

    A supersession is a publisher's statement that its newer row replaces its older one:
    a platform load about platform rows, a tenant about its own. Read globally, one
    foreign `supersedes_id` hid its target from every tenant. A platform row named PACT,
    recorded as superseding a tenant's received footprint, hid that footprint from the
    tenant that holds it (JT-3), and a tenant's row naming a platform factor would hide the
    platform factor from everyone. Scoping to the rows the caller can see is not enough:
    platform rows are visible to every tenant, so the first case survives it.
    """
    later = aliased(EmissionFactor)

    def superseded_by(same_owner):
        return select(later.supersedes_id).where(later.supersedes_id.isnot(None), same_owner)

    platform = and_(EmissionFactor.organisation_id.is_(None),
                    EmissionFactor.id.notin_(superseded_by(later.organisation_id.is_(None))))
    if org_id is None:
        return platform
    own = and_(EmissionFactor.organisation_id == org_id,
               EmissionFactor.id.notin_(superseded_by(later.organisation_id == org_id)))
    return or_(platform, own)


def pact_only(yes: bool):
    """SQL: PACT supplier factors only (`yes`), or none of them.

    A tenant's footprint prices only the activities its buyer binds (POST
    /pact/factors/{id}/bind) or approves, as bind_activities documents. The tier ladder
    never offers one: ranked supplier-specific first, it put one supplier's figure on every
    purchase sharing a buyer-side key. `supplier_footprints` below is the one place an
    upload meets a footprint, as a suggestion.
    """
    if yes:
        return EmissionFactor.source == PACT_FACTOR_SOURCE
    return or_(EmissionFactor.source.is_(None), EmissionFactor.source != PACT_FACTOR_SOURCE)


def not_contractual():
    """SQL: a factor that states a grid's or a population's rate, not a contract's.

    Location-based Scope 2 is the grid average (models.MarketInstrument: "grid-average
    fallback (= the location factor)"). The Scope 3 method hierarchy ranks supplier data
    first, and applied to grid electricity it priced the LOCATION figure from a utility's
    tariff. A supplier's rate reaches Scope 2 as what it is: a market instrument.
    """
    return method_sql().notin_(CONTRACTUAL_METHODS)


def vintage_order(activity_year: Optional[int]) -> list:
    """ORDER BY terms after the method: the vintage of the activity's own year first,
    then the newest year, then the newest id.

    With no activity year there is no vintage to prefer, and the preference is left out:
    applied as `year = NULL`, it ranked a factor with no year ahead of every dated one. A
    factor with no year is not the newest either, on any dialect (PostgreSQL sorts NULL
    first in a descending order, SQLite last)."""
    own = [] if activity_year is None else [
        case((EmissionFactor.year == activity_year, 0), else_=1)]
    return [*own, EmissionFactor.year.desc().nulls_last(), EmissionFactor.id.desc()]


def supplier_footprints(q, org_id: int, category: str, subcategory: str):
    """The caller's own footprints whose key names the supplier the activity names.

    The match key is the factor's category and subcategory, compared without regard to
    case, and the subcategory must BE the supplier: the company name on the footprint the
    factor was minted from. materialise defaults it to that name, and the buyer may
    replace it ('PP'). A factor keyed that way no longer says whose product it is, so an
    upload never meets it: binding it is the buyer's call.
    """
    pf = ProductFootprint
    names_supplier = select(pf.id).where(
        pf.organisation_id == EmissionFactor.organisation_id,
        func.lower(pf.pf_id) == func.lower(EmissionFactor.version),
        func.trim(func.coalesce(pf.company_name, "")) != "",
        func.lower(func.trim(pf.company_name))
        == func.lower(func.trim(EmissionFactor.subcategory)),
    ).correlate(EmissionFactor).exists()
    return q.filter(EmissionFactor.organisation_id == org_id,
                    func.lower(EmissionFactor.category) == func.lower(category),
                    func.lower(func.trim(EmissionFactor.subcategory))
                    == func.lower(func.trim(subcategory)),
                    names_supplier)


def activity_year(activity) -> Optional[int]:
    """The year the activity's consumption falls in, or None when nothing dates it.

    A declared consumption window decides it: the calendar year holding most of the
    window's days (a tie goes to the earlier year), so a January bill for December's heat
    is a December activity. Otherwise the year of its date.
    """
    from .calc import _parse_iso_date
    start = _parse_iso_date(getattr(activity, "coverage_start", None))
    end = _parse_iso_date(getattr(activity, "coverage_end", None))
    if start is not None and end is not None and end >= start:
        days = {y: (min(end, date(y, 12, 31)) - max(start, date(y, 1, 1))).days + 1
                for y in range(start.year, end.year + 1)}
        return max(sorted(days), key=lambda y: days[y])
    when = _parse_iso_date(getattr(activity, "date", None))
    return when.year if when else None


def is_currency(unit: Optional[str]) -> bool:
    return (unit or "").strip().upper() in _CURRENCIES

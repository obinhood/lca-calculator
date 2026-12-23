"""Which factors the resolver may offer an activity, and in which order.

The tier ladder lives in resolver.py. These are the rules it applies to every candidate,
each one a way an upload used to bind the wrong factor:

* a supersession is an owner's statement about its own rows (JT-3);
* a tenant's PACT footprint prices what its buyer binds, never what a match finds
  (pact-numbers-02);
* Scope 2 energy is priced from the grid, never from a contractual factor (CC-06);
* the activity's own year picks the vintage (CC-04);
* a spend factor serves spend in any currency the engine can convert (CC-09).
"""
from datetime import date
from typing import Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import aliased

from ..models import EmissionFactor, ProductFootprint
from .pact_factor import PACT_FACTOR_SOURCE
from .units import _CURRENCIES

# Methods that state one supplier's or one contract's rate rather than the grid's.
CONTRACTUAL_METHODS = ("supplier_specific", "hybrid")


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
    return or_(EmissionFactor.method_type.is_(None),
               EmissionFactor.method_type.notin_(CONTRACTUAL_METHODS))


def year_first(activity_year: Optional[int]):
    """ORDER BY term: the vintage of the activity's own year before any other."""
    return case((EmissionFactor.year == activity_year, 0), else_=1)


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

"""What a run priced as electricity, and what of it renewable certificates covered.

The engine prices a Scope 2 line as electricity by the name of the activity OR of the bound
factor (services/energy_carrier.py). The energy figures compared the category with the
literal 'electricity'. So 9,000 kWh recorded as 'uk electricity' took certificates in the
run and was missing from the energy total: ESRS E1-5 divided 8 MWh of certificates by the
1 MWh recorded as 'electricity' and published a renewable share of 800%.

The answer is read from the run's FROZEN market lines, never from the live activity or
factor. A line states it when it carries

* `scope2_carrier`, the engine's own verdict, frozen since this module existed; or
* `allocations`, which the engine writes on a line only after pricing it as electricity:
  the category 'electricity' since July 2026 (before 22 July, only where the organisation
  held an instrument), any electricity by name or factor since 23 December 2026.

A line with neither was not priced as electricity by its run, or its unit did not convert,
or it was not identified: the lineage does not say which. Its category is then the only
evidence, and it can say the line is some other carrier, never that it is in the total.
"""
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun, EmissionLineItem
from .energy_carrier import ELECTRICITY, OTHER, carrier
from .finite import apart, share_pct
from .frozen import parse_detail

# The contractual instruments that carry a renewable attribute claim.
RENEWABLE_INSTRUMENTS = ("rec", "ppa")


@dataclass(frozen=True)
class Scope2Line:
    """One Scope 2 line as its run froze it."""
    stated: bool                # the run says what the line carries
    carrier: Optional[str]      # what it says; None: it could not identify the carrier
    renewable_kwh: float        # GROSS kWh its REC/PPA allocations cover

    @property
    def is_electricity(self) -> bool:
        return self.stated and self.carrier == ELECTRICITY


def _read(detail: dict) -> Scope2Line:
    legs = detail.get("allocations")
    if "scope2_carrier" in detail:
        stated, what = True, detail["scope2_carrier"]
    else:
        stated = isinstance(legs, list)
        what = ELECTRICITY if stated else None
    return Scope2Line(stated, what, sum(
        leg.get("kwh_covered", 0.0) or 0.0 for leg in legs or []
        if leg.get("instrument_type") in RENEWABLE_INSTRUMENTS))


def scope2_lines(db: Session, run: CalculationRun) -> dict:
    """{activity_id: Scope2Line} for the run's Scope 2 lines, the only ones it prices on
    the market basis. A Scope 3 line that names electricity (`electricity_td` losses) has
    no market line, so it is never the organisation's own consumption here."""
    return {aid: _read(parse_detail(details)) for aid, details in db.query(
        EmissionLineItem.activity_id, EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run.id, EmissionLineItem.method == "market")}


@dataclass
class ElectricityRead:
    """What one energy total holds of the run's electricity. `_energy_kwh` fills it line by
    line, with the share it weights each line by, so the certificates' numerator and the
    electricity they are divided by cover the same lines on the same basis."""
    db: Session
    run: CalculationRun
    renewable_gross_kwh: float = 0.0
    renewable_kwh: float = 0.0          # on the total's own basis
    lines_without_share: int = 0
    # Own-operations lines that are or may be electricity and are NOT in the total, by
    # activity id, each under the reason it is not.
    unrecorded: dict = field(default_factory=dict)      # Scope 2; the run does not say
    unidentified: dict = field(default_factory=dict)    # Scope 2; the run could not tell
    unconverted: dict = field(default_factory=dict)     # electricity, in no energy unit
    scope1: dict = field(default_factory=dict)          # named electricity, in Scope 1

    def line(self, activity_id: int, category: Optional[str], scope: Optional[str],
             market: Optional[Scope2Line], share: Optional[float],
             counted_as: Optional[str] = None, converted: bool = True) -> None:
        """One line of the total: the carrier it is counted as (None: it is not in the
        total), and whether its unit converted."""
        if market is not None and market.renewable_kwh:
            # A run frozen before the boundary dimension has no share. 1.0 is what the
            # total assumes for the same row.
            self.lines_without_share += share is None
            self.renewable_gross_kwh += market.renewable_kwh
            self.renewable_kwh += market.renewable_kwh * (1.0 if share is None else share)
        if scope not in ("1", "2") or (counted_as == ELECTRICITY and converted):
            return
        named, says = category or "(no category)", carrier(category)
        if counted_as == ELECTRICITY:
            self.unconverted[activity_id] = named
        elif scope == "1":
            if says == ELECTRICITY:
                self.scope1[activity_id] = named
        elif market is not None and market.stated:
            if market.carrier != OTHER:
                self.unidentified[activity_id] = named
        elif says != OTHER:
            # The category is the only evidence: bought energy is not electricity only
            # where its name says so.
            self.unrecorded[activity_id] = named

    def unrecorded_reason(self) -> Optional[str]:
        """Why an older run's total leaves out Scope 2 lines a run now may count, or None."""
        if not self.unrecorded:
            return None
        return f"{self._not_recorded()}. {self._again()}"

    def _not_recorded(self) -> str:
        return (f"this run does not record whether {_named(self.unrecorded)} is electricity, "
                f"so it is not in the total; a run now records what each Scope 2 line carries, "
                f"and counts electricity under any name")

    def _again(self, first: Optional[str] = None) -> str:
        """The computation that restates the total. No run on file does while a step is left
        to take, nor one that does not say what its own lines carry."""
        from .run_integrity import recompute_remedy
        return recompute_remedy(
            self.db, self.run, select="run_id", first=first,
            clears=lambda r: first is None and all(
                ln.stated for ln in scope2_lines(self.db, r).values()))

    def share_pct(self, electricity_kwh: float) -> tuple:
        """(share, None), or (None, why it is not stated). Never above 100: a share needs
        every line that is or may be electricity in the total it divides by."""
        from . import remedies, remedy_steps, scope2_steps
        why = [self._not_recorded()] if self.unrecorded else []
        if self.unidentified:
            why.append(f"nothing identifies the energy {_named(self.unidentified)} carries")
        if self.unconverted:
            why.append(f"{_named(self.unconverted)} is electricity recorded in a unit this "
                       f"build cannot convert to kWh")
        if self.scope1:
            why.append(f"{_named(self.scope1)} names electricity and is in Scope 1, where "
                       f"no run prices it as electricity")
        if why:
            again = self._again(remedies.steps(
                scope2_steps.name_the_carrier(self.db, self.run, self.unidentified),
                scope2_steps.in_kwh(self.db, self.run, self.unconverted),
                remedy_steps.bought(self.db, self.run, self.scope1)))
            return None, ("the electricity total leaves out lines that are or may be "
                          "electricity, so a share of it is not the renewable share of the "
                          f"electricity consumed: {'; '.join(why)}. {again}")
        if electricity_kwh <= 0:
            return None, "no electricity consumption is in the total, so it has no share"
        pct = share_pct(self.renewable_kwh, electricity_kwh)
        if pct > 100.0:
            covered, total = apart(self.renewable_kwh, electricity_kwh, 3)
            return None, (f"the run's certificates cover {covered} kWh of an "
                          f"electricity total of {total} kWh, so the two do "
                          f"not describe the same consumption. {self._again()}")
        return pct, None


def _named(lines: dict) -> str:
    names = sorted(set(lines.values()))
    shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    return f"{shown} ({len(lines)} line{'s' if len(lines) != 1 else ''})"

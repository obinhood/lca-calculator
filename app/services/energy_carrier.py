"""Which energy a Scope 2 line carries, read from the names that price it.

Market instruments (certificates, PPAs, supplier tariffs) are electricity contracts, so the
market-based method applies them to electricity alone (GHG Protocol Scope 2 Guidance). The
engine recognised electricity by one literal activity category, 'electricity'. DESNZ's own
'UK electricity', a 'purchased_electricity' line, a 'grid' line and a line bound to a grid
electricity factor all fell through to the location figure: no certificate reached them,
no residual mix priced them, and nothing said so.

There is no energy-carrier column to declare (adding one is a migration), so the carrier
is read from two places:

* the activity's category, as the preparer wrote it; and
* the bound factor's category and subcategory: the catalogue's identity for the figure
  that prices the line's location-based emissions. If a grid electricity factor prices
  the location figure, the line IS electricity for the market figure too. Reading the
  activity's free text alone would price one consumption as two different commodities in
  the two halves of the dual report.

A line neither name identifies has carrier None, which is not "not electricity". The
market basis still prices it at the grid average, as before, but its lineage says the
carrier is unknown, and an instrument that would have covered it is reported
(services/instruments.py) rather than silently left over.
"""
import re
from typing import Optional

ELECTRICITY = "electricity"
OTHER = "other"     # heat, steam, cooling or a fuel: electricity instruments do not apply

_ELECTRIC = frozenset({"electricity", "electric"})
# The other Scope 2 carriers, and the fuels a preparer may have declared Scope 2.
_NOT_ELECTRIC = frozenset({
    "heat", "heating", "steam", "cooling", "chilled",
    "gas", "diesel", "petrol", "gasoline", "lpg", "oil", "coal", "fuel", "fuels",
    "kerosene", "biomass", "biogas", "bioenergy", "propane", "butane",
})


def _words(text: Optional[str]) -> set:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def names_electricity(*names: Optional[str]) -> bool:
    """True when a name says electricity: the word 'electricity' (or 'electric'), or the
    whole name 'grid', a category the resolver already treats as grid energy."""
    return any(w & _ELECTRIC or w == {"grid"} for w in map(_words, names))


def carrier(*names: Optional[str]) -> Optional[str]:
    """ELECTRICITY when any name says electricity; OTHER when none does and one names
    heat, steam, cooling or a fuel; None when the names identify no carrier at all."""
    if names_electricity(*names):
        return ELECTRICITY
    if any(_words(n) & _NOT_ELECTRIC for n in names):
        return OTHER
    return None

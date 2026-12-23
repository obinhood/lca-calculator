"""Which energy a Scope 2 line carries, read from the names that price it.

Market instruments (certificates, PPAs, supplier tariffs) are electricity contracts, so the
market-based method applies them to electricity alone (GHG Protocol Scope 2 Guidance). The
engine recognised electricity by one literal activity category, 'electricity'. DESNZ's own
'UK electricity', a 'purchased_electricity' line, a 'grid' line and a line bound to a grid
electricity factor all fell through to the location figure: no certificate reached them,
no residual mix priced them, and nothing said so.

There is no energy-carrier column to declare (adding one is a migration), so the carrier
is read from two places:

* the activity's category, as the preparer wrote it ('power', 'grid power' and
  'UK electricity' are electricity; `_says` gives the vocabulary); and
* the bound factor's category and subcategory: the catalogue's identity for the figure
  that prices the line's location-based emissions. If a grid electricity factor prices
  the location figure, the line IS electricity for the market figure too. Reading the
  activity's free text alone would price one consumption as two different commodities in
  the two halves of the dual report.

A line neither name identifies has carrier None, which is not "not electricity". The
market basis still prices it at the grid average, as before, but its lineage says the
carrier is unknown, and an instrument or a residual mix that would have priced it as
electricity is reported (services/instruments.py) rather than silently left over.
"""
import re
from typing import Optional

ELECTRICITY = "electricity"
OTHER = "other"     # heat, steam, cooling or a fuel: electricity instruments do not apply

_ELECTRIC = frozenset({"electricity", "electric", "electrical"})
# The other Scope 2 carriers, and the fuels a preparer may have declared Scope 2.
_NOT_ELECTRIC = frozenset({
    "heat", "heating", "steam", "cooling", "chilled",
    "gas", "diesel", "petrol", "gasoline", "lpg", "oil", "coal", "fuel", "fuels",
    "kerosene", "biomass", "biogas", "bioenergy", "propane", "butane",
})


def _words(text: Optional[str]) -> set:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _says(name: Optional[str]) -> Optional[str]:
    """What one name says the carrier is.

    'electricity', 'electric' and 'electrical' always mean electricity ('electric
    heating' is electricity bought to heat with). 'power' means electricity unless the
    name also names another carrier: 'combined heat and power' says what a plant made,
    not what was bought, so it says nothing. 'grid' is a network word: alone, or with no
    other carrier, it is the electricity grid; 'heat grid' is a heat network."""
    w = _words(name)
    if w & _ELECTRIC:
        return ELECTRICITY
    other = bool(w & _NOT_ELECTRIC)
    if "power" in w:
        return None if other else ELECTRICITY
    if other:
        return OTHER
    return ELECTRICITY if "grid" in w else None


def carrier(*names: Optional[str]) -> Optional[str]:
    """ELECTRICITY when any name says electricity; OTHER when none does and one names
    heat, steam, cooling or a fuel; None when the names identify no carrier at all.

    An electricity name wins over another name's carrier: when a grid electricity factor
    prices a line's location figure, the line is electricity for the market figure too."""
    said = [_says(n) for n in names]
    if ELECTRICITY in said:
        return ELECTRICITY
    return OTHER if OTHER in said else None

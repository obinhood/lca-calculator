"""Whether an activity line carries energy, decided by what the activity IS.

An energy figure (SECR energy use, ESOS total consumption, ESRS E1-5, GRI 302-1, the
EcoVadis energy KPI) is complete only if every line that carries energy is in it, so the
renderers need to know which lines do. That used to be read off the UNIT alone: anything
weighed in kg or t, or measured in L or m3, was a fuel whose energy the total omitted. A
3 kg refrigerant top-up and a skip of landfilled waste were each reported as an omitted
energy carrier, the energy figure beside them as incomplete, and ESOS was never ready for
an organisation that had either.

The CATEGORY decides, where this build knows it (SCOPE_RULES in services/calc.py):

  * a fuel, or purchased heat, steam or cooling, carries energy in whatever unit it is
    recorded (LPG in litres, coal in tonnes, heat bought by the GBP);
  * a refrigerant, fugitive or process emission, waste, water or spend carries none, in
    whatever unit (a kilogram of refrigerant is not a kilogram of fuel);
  * a journey (flight, train, car, travel, commuting, freight) carries energy when it is
    recorded as the fuel itself, an energy or volume quantity; a distance or a weight of
    cargo is not an energy quantity.

A category this build does not know is judged by its unit only where the unit settles it:
a kWh, MJ or therm IS energy; a GBP, km or item count is not. A kilogram, tonne, litre or
cubic metre of something unnamed may be a fuel or may not, and neither answer is known —
so it is reported as undetermined, never as an omitted fuel and never as nothing.

A Scope 1/2 category added to SCOPE_RULES later is a fuel or heat by default, so its
energy is flagged as missing until it is converted or listed below as carrying none.
"""
from typing import Optional

from .calc import SCOPE_RULES
from .energy_carrier import ELECTRICITY
from .units import NET_CV_SUFFIX

# The carriers the kWh figure (reports/secr._energy_kwh) converts and totals, the one
# definition its callers list by. A line is electricity here when its run priced it as
# electricity (services/run_electricity.py) or its category is the literal name.
COUNTED_CARRIERS = (ELECTRICITY, "gas", "diesel")

# A quantity in one of these IS energy, whatever the activity.
ENERGY_UNITS = frozenset({
    "kwh", "mwh", "gwh", "wh", "gj", "mj", "kj", "therm", "therms", "btu", "mmbtu"})
# A volume of a substance: a fuel only if the activity is one.
VOLUME_UNITS = frozenset({
    "l", "litre", "litres", "liter", "liters", "gal", "gallon", "gallons",
    "m3", "m^3", "scf", "ccf", "mcf"})
# A mass of a substance: likewise.
MASS_UNITS = frozenset({"kg", "t", "tonne", "tonnes", "ton", "tons"})

# SCOPE_RULES categories whose emissions are not from consuming energy.
NON_ENERGY_CATEGORIES = frozenset({
    "refrigerant", "fugitive", "process", "waste", "water", "spend"})
FUEL_AND_HEAT_CATEGORIES = frozenset(
    c for c, s in SCOPE_RULES.items() if s in ("1", "2")) - NON_ENERGY_CATEGORIES
TRANSPORT_CATEGORIES = frozenset(
    c for c, s in SCOPE_RULES.items() if s == "3") - NON_ENERGY_CATEGORIES


def unit_token(unit) -> str:
    """The unit as these sets spell it: case- and space-insensitive (kWh, kwh, k Wh), on
    either calorific-value basis (a net-CV unit, "kWh_net_CV", carries it as a suffix)."""
    return (unit or "").strip().lower().replace(" ", "").removesuffix(NET_CV_SUFFIX.lower())


def carries_energy(category, unit) -> Optional[bool]:
    """True when the line carries energy, False when it carries none, None when this
    build cannot tell (an unknown category recorded as a mass or volume)."""
    cat, u = (category or "").strip().lower(), unit_token(unit)
    if cat in FUEL_AND_HEAT_CATEGORIES:
        return True
    if cat in NON_ENERGY_CATEGORIES:
        return False
    if u in ENERGY_UNITS:
        return True
    if cat in TRANSPORT_CATEGORIES:
        return u in VOLUME_UNITS
    if u in VOLUME_UNITS or u in MASS_UNITS:
        return None
    return False

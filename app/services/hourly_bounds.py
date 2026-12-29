"""The bounds every hourly input meets when it is written, so the hourly report never
reads a figure it cannot use.

The report sums kWh and multiplies kWh by kg CO2e/kWh. A finite input can still take
either out of the floats: two load rows of 1.5e308 kWh in one hour sum to inf, and the
report answered 500, for every period those rows fell in, until they were deleted. Each
ceiling below is a physical limit with a wide margin, so no real figure is refused, and
no sum or product of stored figures can overflow.

MAX_STATION_KW. No production device, and no metering point, delivers more than the
largest power station there is: Three Gorges, 22,500 MW installed (32 x 700 MW and
2 x 50 MW units, China Three Gorges Corporation). A certificate is issued for one
device's production (EnergyTag Granular Certificate Scheme Standard), so its kWh is at
most this power over its window. A load row is one hour of one metering point, or of an
organisation's whole load in a region when it names none, and the largest corporate
buyers of electricity use a few GWh in an hour: so at most this power for one hour.

MAX_KG_CO2E_PER_KWH. Burning carbon gives 3.664 kg CO2 (44.01 / 12.011) and 32.8 MJ,
9.1 kWh, of heat per kg: 0.40 kg CO2 per kWh of heat, and fuels with hydrogen in them
give less. The most carbon-intensive generation in IPCC AR5 WGIII Annex III (Table
A.III.2, life-cycle) is coal, at 740 to 910 g CO2eq/kWh. 10 kg/kWh would take a plant
turning under 4% of its fuel's heat into electricity: ten times any grid average,
residual mix or device.

MAX_CERTIFICATE_WINDOW_HOURS. EnergyTag certificates are issued per hour of production,
and the report spreads a longer window evenly over its hours, "a tolerance for imperfect
inputs rather than the expected case" (hourly_scope2.py). A day's window keeps that
tolerance. A monthly or annual certificate (a GO, REGO, REC or I-REC) is a market
instrument, for the annual market-based Scope 2.
"""
import math
from typing import Optional

from .finite import apart

MAX_STATION_KW = 22_500_000.0
MAX_LOAD_KWH_PER_HOUR = MAX_STATION_KW * 1.0
MAX_KG_CO2E_PER_KWH = 10.0
MAX_CERTIFICATE_WINDOW_HOURS = 24

ANNUAL_CERTIFICATE_REMEDY = (
    "register a monthly or annual certificate as a market instrument instead: POST "
    "/market_instruments with instrument_type=rec, start_date, end_date, coverage_kwh and "
    "kg_co2e_per_kwh, which the annual market-based Scope 2 uses")


def intensity_refusal(name: str, value: Optional[float]) -> Optional[str]:
    """Why `value` cannot be stored as a kg CO2e/kWh figure, or None when it can (or is
    absent: whether an absent one is allowed is the caller's rule)."""
    if value is None:
        return None
    if not math.isfinite(value) or value < 0:
        return f"{name} must be finite and >= 0"
    if value > MAX_KG_CO2E_PER_KWH:
        return (f"{name} must be at most {MAX_KG_CO2E_PER_KWH:g} kg CO2e/kWh: "
                f"{apart(value, MAX_KG_CO2E_PER_KWH, 6, 'g')[0]} is more than any generation "
                f"emits (coal, the most carbon-intensive, is under 1)")
    return None


def certificate_kwh_ceiling(window_hours: float) -> float:
    """The most a certificate over `window_hours` can carry: the largest station's
    output over its window."""
    return MAX_STATION_KW * window_hours


def load_kwh_refusal(kwh: float) -> Optional[str]:
    """Why one stored hour of load cannot hold `kwh` (already finite and >= 0), or None."""
    if kwh > MAX_LOAD_KWH_PER_HOUR:
        return (f"kwh must be at most {MAX_LOAD_KWH_PER_HOUR:,.0f} in one hour, the "
                f"output of the largest power station there is")
    return None

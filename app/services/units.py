"""Fail-closed unit conversion for the calculation engine.

An activity quantity MUST be converted into the emission factor's unit *before*
multiplication. We never assume units already match and never silently coerce
incompatible dimensions — an unconvertible pair raises ``UnitConversionError`` so
the row is routed to review instead of producing a silently-wrong number (Gap 1).

Fail-closed also means rejecting inputs pint would *accept but mis-handle*:
  * non-finite / non-numeric quantities (``inf``/``NaN``/``None``/"abc") which would
    poison downstream aggregates;
  * ambiguous units whose pint default is a trap — e.g. bare ``ton`` resolves to the
    US short ton (907 kg), not the metric tonne (1000 kg), a silent ~9% error;
  * unit strings carrying stray punctuation (``"kWh!"``) that pint's tokenizer would
    quietly swallow.

Dimensional conversions (kWh<->MWh, km<->mile, L<->m3, kg<->tonne) are handled by
pint. Bridges that require a physical constant (gas volume -> energy via calorific
value, fuel volume -> mass via density) are intentionally NOT auto-applied: they
are incommensurable to pint and are therefore rejected here until an explicit,
audited bridge is supplied (Phase 2).
"""
from __future__ import annotations

import math
import re
from typing import Optional

import pint


class UnitConversionError(ValueError):
    """Raised when a quantity cannot be safely converted to a target unit."""


class QuantityError(UnitConversionError):
    """Raised when the quantity itself is invalid (None, non-numeric, non-finite).

    Subclasses ``UnitConversionError`` so existing ``except UnitConversionError``
    handlers still catch it, while callers that want to distinguish a missing/bad
    quantity from a unit mismatch can catch this first.
    """


def _build_registry() -> pint.UnitRegistry:
    ureg = pint.UnitRegistry()
    # Transport activity units are absent from pint's default registry.
    ureg.define("passenger = [passenger]")
    ureg.define("pkm = passenger * kilometer = passenger_kilometer")
    ureg.define("tkm = metric_ton * kilometer = tonne_kilometer")
    # Energy on a NET calorific-value basis (NET_CV_SUFFIX below): a dimension of its own,
    # so "MWh_net_CV" and "GJ_net_CV" convert to "kWh_net_CV" by their prefixes, and never
    # to a plain (gross) energy unit.
    ureg.define("joule_net_CV = [energy_net_CV] = J_net_CV")
    ureg.define("watt_hour_net_CV = 3600 * joule_net_CV = Wh_net_CV")
    return ureg


_UREG = _build_registry()

# Common spellings normalised to pint-parseable tokens. NB: bare "ton"/"tons" are
# deliberately NOT aliased — they are rejected as ambiguous (see _AMBIGUOUS).
_ALIASES = {
    "kwh": "kWh", "mwh": "MWh", "gwh": "GWh", "wh": "Wh",
    "l": "L", "litre": "L", "liter": "L", "litres": "L", "liters": "L",
    "m3": "m**3", "m^3": "m**3",
    "mi": "mile", "miles": "mile",
    "tonne": "metric_ton", "tonnes": "metric_ton", "t": "metric_ton", "te": "metric_ton",
}

# Units whose pint default silently disagrees with GHG-accounting convention.
_AMBIGUOUS = {"ton", "tons", "gal", "gallon", "gallons", "mt"}

# Currency codes (ISO 4217 subset) for spend-based EEIO factors. Currencies must
# NEVER reach pint's dimensional analysis: mis-cased codes collide with real pint
# units ("Gbp" = gigapoint, "myr" = milliyear, "php" = picohorsepower) and would
# produce a silently WRONG number instead of a rejection. Currency handling is
# identity-or-reject: same code (case-insensitive) converts 1:1; anything else
# needs an audited FX rate and fails closed.
_CURRENCIES = {
    "GBP", "EUR", "USD", "CHF", "JPY", "CNY", "AUD", "CAD", "SEK", "NOK", "DKK",
    "PLN", "CZK", "HUF", "INR", "BRL", "MXN", "ZAR", "SGD", "HKD", "NZD", "KRW",
    "TRY", "MYR", "PHP", "THB", "IDR", "AED", "SAR", "ILS",
}

# A well-formed unit token: letters, digits, and operator/separator characters only.
_ALLOWED_UNIT_RE = re.compile(r"^[A-Za-z0-9_./*^+\- ]+$")


def _normalise(unit: str) -> str:
    u = (unit or "").strip()
    return _ALIASES.get(u.lower(), u)


# An energy unit on a NET calorific-value basis carries it in its token: the DESNZ loader
# stores a "kWh (Net CV)" factor as "kWh_net_CV". A plain energy unit is GROSS, as UK bills
# and the Government's gross-CV factors are. The two differ by the fuel's own gross:net
# ratio, a physical bridge this module never applies, so they never convert into each other.
NET_CV_SUFFIX = "_net_CV"


def _calorific_basis_gap(from_unit: str, to_unit: str) -> Optional[str]:
    """Why two energy units on different calorific-value bases do not convert, or None.

    The way out it gives for the quantity is a spelling on the other basis that convert()
    takes to ``to_unit``, checked here: the quantity's own unit on that basis, or else the
    target unit itself, with the plain unit to convert the quantity to first ("therm" has
    no net-CV spelling). A '<unit>_net_CV' template held for kWh alone.
    """
    units = [(u or "").strip() for u in (from_unit, to_unit)]
    net = [u.endswith(NET_CV_SUFFIX) for u in units]
    if net[0] == net[1]:
        return None
    plain = [_normalise(u[:-len(NET_CV_SUFFIX)] if n else u) for u, n in zip(units, net)]
    try:
        if not all(_UREG.Quantity(1.0, u).check("[energy]") for u in plain):
            return None
    except Exception:  # noqa: BLE001 - an unknown unit: the generic refusal says so
        return None
    respelt = plain[0] + (NET_CV_SUFFIX if net[1] else "")
    how = (f"record it in {respelt!r}" if are_compatible(respelt, units[1])
           else f"record it, converted to {plain[1]}, in {units[1]!r}")
    return (f"cannot convert {from_unit!r} -> {to_unit!r}: one is on a NET calorific-value "
            f"basis ({NET_CV_SUFFIX}) and the other on a GROSS one (a plain energy unit, as "
            f"UK bills and the Government's gross-CV factors are). They differ by the fuel's "
            f"own gross:net ratio (about 10% for natural gas), which no unit conversion "
            f"supplies: bind the fuel's factor on the quantity's basis, or, if the quantity "
            f"is in fact on a {'NET' if net[1] else 'GROSS'} basis, {how}")


def convert(quantity: Optional[float], from_unit: str, to_unit: str) -> float:
    """Return ``quantity`` expressed in ``to_unit``. Fail-closed on any incompatibility."""
    # 1. The quantity must be a finite number — reject None / "abc" / inf / NaN.
    try:
        q = float(quantity)
    except (TypeError, ValueError):
        raise QuantityError(f"non-numeric quantity: {quantity!r}")
    if not math.isfinite(q):
        raise QuantityError(f"non-finite quantity: {quantity!r}")

    # 2. The units must be present, unambiguous, and well-formed.
    raw_from, raw_to = (from_unit or "").strip(), (to_unit or "").strip()
    if not raw_from or not raw_to:
        raise UnitConversionError(f"missing unit: from={from_unit!r} to={to_unit!r}")

    # 2a. Currency short-circuit (identity-or-reject; never pint).
    cur_from, cur_to = raw_from.upper() in _CURRENCIES, raw_to.upper() in _CURRENCIES
    if cur_from or cur_to:
        if cur_from and cur_to and raw_from.upper() == raw_to.upper():
            return q
        raise UnitConversionError(
            f"cannot convert {from_unit!r} -> {to_unit!r}: currency conversion "
            f"requires an audited FX rate (and currencies never mix with physical units)")
    for raw in (raw_from, raw_to):
        if raw.lower() in _AMBIGUOUS:
            raise UnitConversionError(
                f"ambiguous unit {raw!r}; use an explicit unit (e.g. 'tonne', 'kg', 'L')"
            )
    fu, tu = _normalise(raw_from), _normalise(raw_to)
    for raw, norm in ((raw_from, fu), (raw_to, tu)):
        if not _ALLOWED_UNIT_RE.match(norm):
            raise UnitConversionError(f"unit contains invalid characters: {raw!r}")

    # 3. Convert (fast path for identical units — q is already validated as finite).
    if fu == tu:
        return q
    try:
        return float(_UREG.Quantity(q, fu).to(tu).magnitude)
    except Exception as exc:  # DimensionalityError, UndefinedUnitError, TokenError, etc.
        raise UnitConversionError(
            _calorific_basis_gap(from_unit, to_unit)
            or f"cannot convert {from_unit!r} -> {to_unit!r}: {exc.__class__.__name__}"
        ) from exc


def are_compatible(from_unit: str, to_unit: str) -> bool:
    """True if a value in ``from_unit`` can be safely converted to ``to_unit``."""
    try:
        convert(1.0, from_unit, to_unit)
        return True
    except UnitConversionError:
        return False

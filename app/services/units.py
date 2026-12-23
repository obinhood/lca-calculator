"""Fail-closed unit conversion for the calculation engine.

An activity quantity MUST be converted into the emission factor's unit *before*
multiplication. We never assume units already match and never silently coerce
incompatible dimensions — an unconvertible pair raises ``UnitConversionError`` so
the row is routed to review instead of producing a silently-wrong number (Gap 1).

Fail-closed also means rejecting inputs pint would *accept but mis-handle*:
  * non-finite / non-numeric quantities (``inf``/``NaN``/``None``/"abc") which would
    poison downstream aggregates;
  * ambiguous units whose pint default is a trap — e.g. bare ``ton`` resolves to the
    US short ton (907 kg), not the metric tonne (1000 kg), a silent ~9% error. Judged on
    the unit pint RESOLVES a name to, so a plural, a prefix or another alias of the same
    unit ("tons", "kiloton", "short_ton") is judged like the spelling a list names;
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
from dataclasses import dataclass
from functools import lru_cache
from typing import FrozenSet, Optional, Tuple

import pint
from pint.util import ParserHelper


class UnitConversionError(ValueError):
    """Raised when a quantity cannot be safely converted to a target unit."""


class QuantityError(UnitConversionError):
    """Raised when the quantity itself is invalid (None, non-numeric, non-finite).

    Subclasses ``UnitConversionError`` so existing ``except UnitConversionError``
    handlers still catch it, while callers that want to distinguish a missing/bad
    quantity from a unit mismatch can catch this first.
    """


def _build_registry() -> pint.UnitRegistry:
    # Every definition below is deliberate, the one redefinition included, so pint is not
    # asked to log a warning about it in every process that imports this module.
    ureg = pint.UnitRegistry(on_redefinition="ignore")
    # Transport activity units are absent from pint's default registry.
    ureg.define("passenger = [passenger]")
    ureg.define("pkm = passenger * kilometer = passenger_kilometer")
    ureg.define("tkm = metric_ton * kilometer = tonne_kilometer")
    # Energy on a NET calorific-value basis (NET_CV_SUFFIX below): a dimension of its own,
    # so "MWh_net_CV" and "GJ_net_CV" convert to "kWh_net_CV" by their prefixes, and never
    # to a plain (gross) energy unit.
    ureg.define("joule_net_CV = [energy_net_CV] = J_net_CV")
    ureg.define("watt_hour_net_CV = 3600 * joule_net_CV = Wh_net_CV")
    # pint defines the bit as dimensionless, so a data quantity had no dimension of its
    # own: an hour converted to "Mbit*s" (a PACT declared unit, megabit second) as 0.0036
    # of one, silently. Information is a base dimension here, and the cache of the units
    # pint derived from the old bit (byte, B, baud, bps) is rebuilt, so that 1 GB*s is
    # 8000 Mbit*s and neither an hour nor an area-time converts to a data quantity
    # (tests/test_pact_footprint_as_specified.py). pint 0.24.4, as pinned.
    ureg.define("bit = [information]")
    ureg._build_cache()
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


@dataclass(frozen=True)
class _Trap:
    """A unit whose pint default is not what its spelling commonly means."""
    reading: str                                # what pint reads it as
    meant: str                                  # what the spelling commonly means instead
    same: Tuple[str, ...]                       # spellings, one per meaning, that say which
                                                # unit is meant: written for the same quantity
    convert: Tuple[str, ...]                    # unambiguous units to convert the quantity to
    explicit: FrozenSet[str] = frozenset()      # pint's aliases of it that say which unit
    prefixes: Optional[FrozenSet[str]] = None   # the prefixes that make it one; None: any


# UNITS WHOSE PINT DEFAULT IS A TRAP, keyed by pint's canonical name. pint reads every
# spelling of each the same way, so each is judged on the unit pint resolves a name to:
# "gals", "kgal", "liquid_gallon" and "US_liquid_gallon" all reach "gallon". An exact
# string list refused "gal" and priced "gals" at the US gallon; 100 gals of UK diesel was
# 1,012.98 kg where the imperial gallon gives 1,216.53. Only an explicit alias, with no
# prefix, says which unit is meant; an explicit US_*/imperial_* unit of its own
# ("imperial_gallon", "US_hundredweight") is a different unit and no trap.
_L, _ML, _KG = ("L",), ("mL",), ("kg",)
_TRAPS = {
    # pint's US customary liquid measures, each with an imperial namesake
    "gallon": _Trap("the US liquid gallon (3.785 L)",
                    "a UK gallon is the imperial gallon (4.546 L)",
                    ("US_liquid_gallon", "imperial_gallon"), _L, frozenset({"US_liquid_gallon"})),
    "quart": _Trap("the US liquid quart (0.946 L)", "a UK quart is the imperial quart (1.137 L)",
                   ("US_liquid_quart", "imperial_quart"), _L, frozenset({"US_liquid_quart"})),
    "pint": _Trap("the US pint (0.473 L)", "a UK pint is the imperial pint (0.568 L)",
                  ("US_pint", "imperial_pint"), _L, frozenset({"US_pint"})),
    "cup": _Trap("the US cup (0.237 L)", "a UK cup is the imperial cup (0.284 L)",
                 ("US_liquid_cup", "imperial_cup"), _L, frozenset({"US_liquid_cup"})),
    "gill": _Trap("the US gill (0.118 L)", "a UK gill is the imperial gill (0.142 L)",
                  ("US_liquid_gill", "imperial_gill"), _L, frozenset({"US_liquid_gill"})),
    "fluid_ounce": _Trap("the US fluid ounce (29.57 mL)",
                         "a UK fluid ounce is the imperial fluid ounce (28.41 mL)",
                         ("US_fluid_ounce", "imperial_fluid_ounce"), _ML,
                         frozenset({"US_fluid_ounce", "US_liquid_ounce"})),
    "fluid_dram": _Trap("the US fluid dram (3.697 mL)",
                        "a UK fluid drachm is the imperial fluid drachm (3.552 mL)",
                        ("US_fluid_dram", "imperial_fluid_drachm"), _ML,
                        frozenset({"US_fluid_dram", "US_liquid_dram"})),
    "minim": _Trap("the US minim (0.0616 mL)", "a UK minim is the imperial minim (0.0592 mL)",
                   ("imperial_minim",), _ML),
    # ... and its US dry measures, likewise
    "bushel": _Trap("the US bushel (35.24 L)", "a UK bushel is the imperial bushel (36.37 L)",
                    ("imperial_bushel",), _L),
    "peck": _Trap("the US peck (8.810 L)", "a UK peck is the imperial peck (9.092 L)",
                  ("imperial_peck",), _L),
    "barrel": _Trap("the 31.5 US gallon barrel (119.2 L)",
                    "a barrel of oil or fuel is 42 US gallons (159.0 L)",
                    ("oil_barrel", "imperial_barrel"), _L),
    "ton": _Trap("the US short ton (907.2 kg)", "a ton is commonly the metric tonne (1,000 kg)",
                 ("tonne", "short_ton", "long_ton"), _KG, frozenset({"short_ton"})),
    "hundredweight": _Trap("the US hundredweight (100 lb, 45.36 kg)",
                           "a UK hundredweight is 112 lb (50.80 kg)",
                           ("US_hundredweight", "UK_hundredweight"), _KG,
                           frozenset({"short_hundredweight"})),
    "meter": _Trap("the metre", "'nm' is commonly written for the nautical mile (1.852 km)",
                   ("nmi", "nautical_mile"), ("km",), prefixes=frozenset({"nano"})),
}
_PREFIXES = {p.name: p.converter.scale for p in _UREG._prefixes.values()}
# kBtu is 1,000 Btu in every usage; M is a thousand to the US energy industry and a
# million to SI, so a Btu with any other prefix is refused, and no spelling of the same
# quantity is offered for it: which a quantity in MBtu is depends on who wrote it.
_BTU = _Trap("the Btu", "the US energy industry writes M for a thousand (MBtu = 1,000 Btu) "
             "and MM for a million", (), ("Btu", "kBtu", "therm", "kWh", "GJ"),
             prefixes=frozenset(_PREFIXES) - {"", "kilo"})
for _base in ("british_thermal_unit", "international_british_thermal_unit",
              "thermochemical_british_thermal_unit"):
    _TRAPS[_base] = _BTU
# Every canonical name a trap resolves to, prefixed or not: (prefix, base).
_TRAP_NAMES = {prefix + base: (prefix, base) for base, trap in _TRAPS.items()
               for prefix in _PREFIXES if trap.prefixes is None or prefix in trap.prefixes}

# Spellings refused in ANY case, whatever pint makes of them: pint reads "TONS" and
# "Gallon" as nothing at all, and each case of "mt" as a different unit.
_METRIC_TON = "commonly written for the metric ton (1,000 kg)"
_CASED_MT = f"it differs only in case from 'mt' and 'MT', each {_METRIC_TON}"
_MT = {
    "mt": _Trap("the millitonne (1 kg)", f"'mt' is {_METRIC_TON}", ("tonne", "t"), _KG),
    "MT": _Trap("the megatesla, a unit of magnetic flux density", f"'MT' is {_METRIC_TON}",
                ("tonne", "t"), _KG),
    "mT": _Trap("the millitesla, a unit of magnetic flux density", _CASED_MT,
                ("tonne", "t"), _KG),
    "Mt": _Trap("the megatonne (1,000,000 t), its SI symbol", _CASED_MT,
                ("megatonne", "tonne"), _KG),
}
_AMBIGUOUS = {"ton": _TRAPS["ton"], "tons": _TRAPS["ton"], "gal": _TRAPS["gallon"],
              "gallon": _TRAPS["gallon"], "gallons": _TRAPS["gallon"]}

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


def _either(spellings) -> str:
    *rest, last = (repr(s) for s in spellings)
    return f"{', '.join(rest)} or {last}" if rest else last


def _refusal(raw: str, name: str, trap: _Trap, prefix: str = "") -> str:
    """The refusal: what pint reads, what is meant, and how to write it instead, every
    spelling one convert() accepts. A spelling offered for the same quantity gives what
    the trap's spelling means: a prefix pint reads in a trap ("kgal") is not carried
    onto it, so the quantity is multiplied out of the prefix first. Printed unprefixed,
    'imperial_gallon' for 5 kgal priced 5 gallons where 5,000 were meant, and a prefixed
    'Moil_barrel' would be a million barrels where the oil industry's Mbbl is a thousand.
    """
    scale = _PREFIXES.get(prefix, 1.0)
    times = f"{scale:,.0f}" if scale >= 1 else f"{scale:g}"
    multiply_out = bool(prefix) and trap.prefixes is None and bool(trap.same)
    letter = {"mega": "M", "milli": "m"}.get(prefix) if multiply_out else None
    thousand = f", though US oil, gas and energy usage writes {letter} for a thousand" \
        if letter else ""
    prefixed = f" with the {prefix} prefix (x {times}{thousand})" if prefix else ""
    convert_to = _either(trap.convert)
    if multiply_out:
        remedy = (f"Multiply the quantity out of its prefix and write it in "
                  f"{_either(trap.same)}, or convert it to {convert_to}.")
    elif trap.same:
        remedy = (f"Write {_either(trap.same)} for the same quantity, or convert it to "
                  f"{convert_to}.")
    else:
        remedy = f"Convert the quantity to {convert_to} instead."
    return (f"ambiguous unit {raw!r}: pint reads {name!r} as {trap.reading}{prefixed}, but "
            f"{trap.meant}. {remedy}")


@lru_cache(maxsize=4096)
def _trap_reason(unit: str) -> Optional[str]:
    """Why ``unit`` is refused as a trap, judged name by name on what pint's own parser
    resolves each name of the expression to (its canonical unit and prefix), or None.

    A name pint cannot resolve has no pint default, so it is no trap: convert() refuses
    it, or matches it only to itself, as it always has ("piece").
    """
    raw = unit.strip()
    text = _normalise(raw)
    for process in _UREG.preprocessors:
        text = process(text)
    try:
        names = ParserHelper.from_string(text.strip(), _UREG.non_int_type)
    except Exception:
        return None
    for name in names:
        try:
            resolved = _TRAP_NAMES.get(_UREG.get_name(name))
        except Exception:
            continue
        if resolved is None:
            continue
        prefix, base = resolved
        trap = _TRAPS[base]
        stem = name[:-1] if name.endswith("s") else name   # pint's plural suffix
        if not prefix and (name in trap.explicit or stem in trap.explicit):
            continue
        return _refusal(raw, name, trap, prefix)
    return None


def convert(quantity: Optional[float], from_unit: str, to_unit: str) -> float:
    """Return ``quantity`` expressed in ``to_unit``. Fail-closed on any incompatibility."""
    return _convert(quantity, from_unit, to_unit, refuse_traps=True)


def convert_frozen(quantity: Optional[float], from_unit: str, to_unit: str) -> float:
    """``convert`` for a line a run has already computed and frozen, re-read by a renderer.

    A run computed before a spelling was judged on the unit pint resolves it to ("kgal",
    "bbl", "kiloton", "nm", "MBtu") froze lines in it at pint's reading. Re-converting
    such a line's frozen quantity the same way keeps the figure filed from it (SECR's
    energy use) as it was. A new run never freezes a line in such a unit, because
    convert() refuses it first, so for a new run's lines this IS convert(). Everything
    else convert() refuses, this refuses too. Never for a new computation.
    """
    return _convert(quantity, from_unit, to_unit, refuse_traps=False)


def _convert(quantity, from_unit, to_unit, refuse_traps: bool) -> float:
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
        if raw in _MT:                    # each case of 'mt' is its own unit to pint
            raise UnitConversionError(_refusal(raw, raw, _MT[raw]))
        if raw.lower() in _AMBIGUOUS:
            raise UnitConversionError(_refusal(raw, raw.lower(), _AMBIGUOUS[raw.lower()]))
    fu, tu = _normalise(raw_from), _normalise(raw_to)
    for raw, norm in ((raw_from, fu), (raw_to, tu)):
        if not _ALLOWED_UNIT_RE.match(norm):
            raise UnitConversionError(f"unit contains invalid characters: {raw!r}")
    # 2b. Every other spelling of a trap, judged on what pint resolves it to — before the
    #     fast path, so a trap is refused against itself as "gal" -> "gal" always was.
    for raw in (raw_from, raw_to) if refuse_traps else ():
        reason = _trap_reason(raw)
        if reason:
            raise UnitConversionError(reason)

    # 3. Convert (fast path for identical units — q is already validated as finite).
    if fu == tu:
        return q
    try:
        result = float(_UREG.Quantity(q, fu).to(tu).magnitude)
    except Exception as exc:  # DimensionalityError, UndefinedUnitError, TokenError, etc.
        raise UnitConversionError(
            _calorific_basis_gap(from_unit, to_unit)
            or f"cannot convert {from_unit!r} -> {to_unit!r}: {exc.__class__.__name__}"
        ) from exc
    # A finite quantity can still overflow: 1e308 MWh is 1e311 kWh, which no double
    # holds. Returned, the infinity reached the run and failed it for the whole tenant.
    if not math.isfinite(result):
        raise QuantityError(f"{quantity!r} {from_unit!r} in {to_unit!r} is not a finite "
                            f"number: the converted quantity overflows")
    return result


def are_compatible(from_unit: str, to_unit: str) -> bool:
    """True if a value in ``from_unit`` can be safely converted to ``to_unit``."""
    try:
        convert(1.0, from_unit, to_unit)
        return True
    except UnitConversionError:
        return False

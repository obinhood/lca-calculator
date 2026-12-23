"""What a received PACT footprint's numbers become as a factor (Tech Specs v3.0.3, 4.7.2).

THE FIGURE. pcfExcludingBiogenicUptake is not a gross figure. Section 4.7.2 lists what it
INCLUDES: all fossil emissions, all land-sector emissions, "All biogenic emissions
(biogenic CH4, biogenic CO2)" and "Land management removals and technological removals",
the two removal fields each typed <= 0. Taken whole, it netted a supplier's removals into
the buyer's gross total, and put the land-management biogenic CO2 the document breaks out
into a total the engine keeps free of biogenic CO2 (ISO 14067: calc.py's separate pool,
read from `kg_co2_biogenic`). So, per declared unit:

    value           = (pcfExcludingBiogenicUptake - landManagementBiogenicCO2Removals
                       - technologicalCO2Removals - landManagementBiogenicCO2Emissions)
                      / declaredUnitAmount
    kg_co2_biogenic = landManagementBiogenicCO2Emissions / declaredUnitAmount

A removal is ADDED BACK: never netted, and never booked, because a supplier's removals are
not the buyer's. No RemovalRecord is made from one; the materialise answer names it. A
component the document leaves out is read as 0: it declares no such component.
landManagementBiogenicCO2Emissions is the one biogenic CO2 component 4.7.2 breaks out, so
biogenic CO2 a document does not break out stays inside its figure.

THE GATE IS NOT ONLY THE SIGN. A figure netting a removal it does not declare stays
positive (fossil 10 netted by -4 is 6), and a check for a negative value passed it as a
factor of 6. The figure includes all fossil emissions, so what the factor carries, with the
CCS capture added back for the comparison where ccsTechnologicalCO2CaptureIncluded says it
is netted in, is at least fossilGhgEmissions, to within the rounding of the published
figures: half a unit in the last decimal place of each figure compared (41.2 is within 0.05
of its unrounded value), read from its decimal places however it is spelt (1E+1 is 10, to
the unit), never a percentage. Further below, something negative is netted in that the
document does not declare, and nothing is materialised. AT the bound is not below it: a
document rounded half to even reaches it exactly (fossil 15.5 and removals -2.5, -2.5,
published as 16, -2, -2 and 10), so the bound itself is not refused.

THE YEAR is the year of the last instant INSIDE the reference period: referencePeriodEnd is
"The end (exclusive)", so a period ending 2025-01-01T00:00:00Z is calendar 2024, read on the
document's own wall clock, as its author wrote its calendar. `int(end[:4])` dated every
calendar-year footprint a year late, one temporal pedigree tier too good.

THE GWP SET. ipccCharacterizationFactors is a SET: "include the set of all characterization
factors used". Two vintages declare a blended figure that no one set describes, so it is
refused in whatever order they are listed; so is one vintage the engine does not support.
The first supported entry used to label it, AR5 or AR6 by list order alone.
"""
import calendar
import math
import re
from decimal import Decimal, InvalidOperation, localcontext
from typing import Optional

from .gwp import SUPPORTED_GWP_SETS
from .pact import parse_decimal

REMOVALS = ("landManagementBiogenicCO2Removals", "technologicalCO2Removals")      # <= 0
BIOGENIC_CO2 = "landManagementBiogenicCO2Emissions"                                # >= 0
CCS_CAPTURE = "ccsTechnologicalCO2Capture"                                         # <= 0
_SIGNED = ((REMOVALS[0], "<= 0"), (REMOVALS[1], "<= 0"), (BIOGENIC_CO2, ">= 0"),
           (CCS_CAPTURE, "<= 0"))

RULE = ("Tech Specs v3.0.3 section 4.7.2: declared removals added back, land-management "
        "biogenic CO2 carried apart")
NOTE = ("The declared removals are added back, not netted, and are not booked as this "
        "organisation's removals (no RemovalRecord is made): a supplier's removals are not "
        "the buyer's. landManagementBiogenicCO2Emissions is carried as biogenic CO2, beside "
        "the total and never in it; it is the one biogenic CO2 component section 4.7.2 "
        "breaks out, so biogenic CO2 a document does not break out stays in its figure. A "
        "component the document leaves out is read as 0.")


def _decimal(raw) -> Optional[Decimal]:
    """A PACT decimal as an exact Decimal, or None: a string, or a JSON number as
    `pact.parse_decimal` tolerates one on read. None too for one too large for the factor
    to hold: '1e999' parses, and is infinity once stored as a float."""
    as_float = parse_decimal(raw)
    if as_float is None or not math.isfinite(as_float):
        return None
    try:
        d = Decimal(raw.strip() if isinstance(raw, str) else repr(raw))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _too_large(raw) -> bool:
    """A decimal that parses, but is infinity once held as a double: '1e999'."""
    as_float = parse_decimal(raw)
    return as_float is not None and not math.isfinite(as_float)


TOO_LARGE = "is too large for a factor to hold: it is not finite as a double"


def _written(raw) -> str:
    return raw.strip() if isinstance(raw, str) else repr(raw)


def _text(d: Decimal) -> str:
    """Plain decimal text, trailing zeros dropped: 4.20 -> 4.2, 1E+1 -> 10."""
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _rounding(d: Decimal) -> Decimal:
    """Half a unit in the last decimal place a figure was written to, the most rounding to
    it moved it: 41.2 -> 0.05, 10 -> 0.5. 1E+1 is the decimal 10, so -> 0.5 as well: an
    exponent is a spelling, and read as a precision it let '1E+3' hide 500 of netting."""
    return Decimal("0.5").scaleb(min(d.as_tuple().exponent, 0))


def factor_figures(pcf: dict) -> dict:
    """The factor a footprint's `pcf` object makes, per declared unit:
    ``{value, kg_co2_biogenic, derivation, problems}``; the figures are None, and
    `problems` says why, when there is none to make."""
    problems = []
    amount, total = (_decimal(pcf.get(k)) for k in ("declaredUnitAmount",
                                                    "pcfExcludingBiogenicUptake"))
    if amount is None or amount <= 0:
        raw = pcf.get("declaredUnitAmount")
        problems.append(f"declaredUnitAmount {raw!r} "
                        f"{TOO_LARGE if _too_large(raw) else 'is not a positive decimal'}, "
                        f"so no per-unit figure could be derived")
    if total is None:
        problems.append("no per-unit figure could be derived from the footprint: "
                        "pcfExcludingBiogenicUptake "
                        + (TOO_LARGE if _too_large(pcf.get("pcfExcludingBiogenicUptake"))
                           else "is not a decimal"))
    parts = {}
    for field, sign in _SIGNED:
        raw = pcf.get(field)
        if raw is None:
            continue
        d = _decimal(raw)
        if d is None:
            problems.append(f"{field} {raw!r} "
                            f"{TOO_LARGE if _too_large(raw) else 'is not a decimal'}, so "
                            f"the components of the footprint's figure cannot be read")
        elif (d > 0) if sign == "<= 0" else (d < 0):
            problems.append(f"{field} is {_written(raw)}, and section 4.7.2 types it "
                            f"{sign}: read with that sign, the gross figure would be off "
                            f"by twice it, so the footprint's figure cannot be read")
        else:
            parts[field] = (d, _written(raw))
    if problems:
        return {"value": None, "kg_co2_biogenic": None, "derivation": None,
                "problems": problems}

    removals = [(f, *parts[f]) for f in REMOVALS if f in parts]
    biogenic = parts.get(BIOGENIC_CO2)
    with localcontext() as ctx:
        ctx.prec = 34
        carried = total - sum((d for _, d, _ in removals), Decimal(0)) \
            - (biogenic[0] if biogenic else Decimal(0))
        value = carried / amount
        per_unit_bio = biogenic[0] / amount if biogenic else None
        excluded = -sum((d for _, d, _ in removals), Decimal(0)) / amount

    # Each figure read on its own is finite, but a quotient may not be: 1e308 over 0.5. A
    # footprint stored before the import refused one is read here from its document.
    for name, d in (("the per-unit figure", value), ("the per-unit biogenic CO2", per_unit_bio),
                    ("the removals excluded per unit", excluded)):
        if d is not None and not math.isfinite(float(d)):
            problems.append(f"{name}, {d:.3E}, {TOO_LARGE}, and a factor of infinity would "
                            f"make every total it entered infinite")

    if carried < 0:
        problems.append(
            f"the per-unit figure is negative ({_text(value)}) even with the declared "
            f"removals added back: a negative factor would net a removal into the gross "
            f"total. Removals are reported separately, never netted, and a supplier's are "
            f"not the buyer's")
    fossil = _decimal(pcf.get("fossilGhgEmissions"))
    if fossil is None:
        problems.append(
            f"fossilGhgEmissions {pcf.get('fossilGhgEmissions')!r} is not a decimal, so "
            f"nothing shows that the figure nets no removal it does not declare")
    else:
        # CCS capture is fossil CO2 never emitted, not a removal: it stays netted in the
        # value. Added back for this comparison only where the document says it is netted.
        ccs = (parts.get(CCS_CAPTURE)
               if pcf.get("ccsTechnologicalCO2CaptureIncluded") is True else None)
        compared = carried - (ccs[0] if ccs else 0)
        terms = [total, fossil] + [d for _, d, _ in removals] \
            + [p[0] for p in (biogenic, ccs) if p]
        tolerance = sum(_rounding(t) for t in terms)
        if compared + tolerance < fossil:
            problems.append(
                f"the footprint's figure, {_text(compared)} with its declared removals "
                f"added back and biogenic CO2 moved out, is below its fossilGhgEmissions "
                f"{_written(pcf.get('fossilGhgEmissions'))} by more than rounding the "
                f"published figures allows ({_text(tolerance)}: half a unit in the last "
                f"decimal place of each). pcfExcludingBiogenicUptake "
                f"includes all fossil emissions (section 4.7.2), so something negative is "
                f"netted into it that the document does not declare, and a factor made from "
                f"it would net a removal into the gross total")

    numerator = _written(pcf["pcfExcludingBiogenicUptake"])
    numerator += "".join(f" - ({raw})" for _, _, raw in removals)
    if biogenic:
        numerator += f" - {biogenic[1]}"
    unit_amount = _written(pcf["declaredUnitAmount"])
    if removals or biogenic:
        numerator = f"({numerator})"
    derivation = {
        "rule": RULE,
        "declared_unit_amount": unit_amount,
        "pcfExcludingBiogenicUptake": _written(pcf["pcfExcludingBiogenicUptake"]),
        "removals_added_back": {f: raw for f, _, raw in removals},
        "biogenic_co2_moved_out": {BIOGENIC_CO2: biogenic[1]} if biogenic else {},
        "value_arithmetic": f"{numerator} / {unit_amount} = {_text(value)}",
        "kg_co2_biogenic_arithmetic": (
            f"{biogenic[1]} / {unit_amount} = {_text(per_unit_bio)}" if biogenic else None),
        "removals_excluded_per_unit": float(excluded),
        "note": NOTE,
    }
    return {"value": None if problems else float(value),
            "kg_co2_biogenic": (None if problems or per_unit_bio is None
                                else float(per_unit_bio)),
            "derivation": None if problems else derivation, "problems": problems}


# A reference-period bound as written: a date, or a date-time, with or without its zone.
_WALL_CLOCK = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
                         r"(?:[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?"
                         r"(?:[Zz]|[+-][0-9]{2}(?::?[0-9]{2})?)?)?")


def vintage_year(reference_period_end) -> Optional[int]:
    """The year of the last instant inside a reference period that ends, exclusively, at
    `reference_period_end`: the year before when the end is the first instant of a year on
    its own wall clock, else its own year. None when it is not a date."""
    match = (_WALL_CLOCK.fullmatch(reference_period_end.strip())
             if isinstance(reference_period_end, str) else None)
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction = match.groups()
    year, month, day = int(year), int(month), int(day)
    clock = [int(v) for v in (hour, minute, second) if v is not None]
    if not (1 <= month <= 12 and 1 <= day <= calendar.monthrange(2000 + year % 400, month)[1]
            and (not clock or (clock[0] <= 23 and clock[1] <= 59 and clock[2] <= 59))):
        return None
    first_instant = ((month, day) == (1, 1) and not any(clock)
                     and not (fraction or "").strip("0"))
    return year - 1 if first_instant else year


def gwp_vintage(listed) -> tuple:
    """(gwp_set, None) for the one IPCC vintage a footprint was characterised with, or
    (None, why) for a set naming none, a blend of several, or one the engine does not
    support. Compared as a set, whatever the order and letter case."""
    names = ({v.strip().upper() for v in listed}
             if isinstance(listed, list) and listed
             and all(isinstance(v, str) and v.strip() for v in listed) else set())
    if len(names) > 1:
        return None, (
            f"the footprint's ipccCharacterizationFactors {listed!r} name {len(names)} IPCC "
            f"vintages ({', '.join(sorted(names))}): a blend. Section 4.7.2 lists every "
            f"set the figure was characterised with, so its CO2e mixes GWP sets, in "
            f"whatever order they are listed, and a factor carries one GWP set: labelled "
            f"with either, the run's GWP-mismatch guard would admit the blended figure "
            f"into a total of that vintage")
    if len(names) == 1 and next(iter(names)) in SUPPORTED_GWP_SETS:
        return next(iter(names)), None
    return None, (
        f"the footprint's ipccCharacterizationFactors ({listed!r}) is not a GWP set this "
        f"engine supports {list(SUPPORTED_GWP_SETS)}. The run's GWP-mismatch guard compares "
        f"vintages, and an unrecognised one would slip past it — mixing AR5 and AR6 inside "
        f"a single total")

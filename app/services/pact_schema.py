"""What type each PACT v3 property is, and the checks that it is (Tech Specs v3.0.3, s. 4).

`pact.validate` checks that each SHALL property is present. This module checks that each
property PRESENT, required or not, is what section 4 types it as. Presence was all that
was checked (`in (None, "", [], {})`), so a list or an object where the specification
types a string passed: companyName ["Acme GmbH"], productDescription {"en": ...},
geographyCountry ["DE"], validityPeriodEnd [a date]. /pact/validate answered valid, and the
import, which shares the validator, failed binding the value to a text column: a 500 from
a validator whose contract is "fail-closed on structure". A number where a string belongs
(companyName 42, geographyCountry 33) was stored and served. An object the specification
defines (verification, an extension, an emission factor source, a product rule) is checked
as it defines it: each property it requires is there, and each one present is its type.

QUANTITIES are decimal strings: "Non-integer numbers in the data model MUST be represented
as decimal strings" (section 4.3.1), the exponent form among them (its own example is
"1.2345e+6"). A decimal string can say what a double cannot hold, and '1e309', '-2e308'
and '1.8e308' were parsed to infinity and stored: the import answered 500 after its commit,
and every later list, read and materialisation of the tenant's footprints answered 500 too.
`check_quantities` refuses them (and `pact.validate` the per-unit figure that overflows
when divided, '3' over a declaredUnitAmount of '1e-308'), as parse_document already refused
a JSON number that overflows.

A JSON NUMBER where a quantity belongs is accepted in a footprint the organisation
RECEIVES, with a warning: real senders emit them, and the buyer keeps what was sent. In one
it PUBLISHES it is refused, naming each field: a published footprint is what /3 serves the
organisation's partners, and serving a number there does not conform. One stored before
that refusal is served by `wire_quantities` as the exact decimal string of the number
stored, never in exponent form and never with float noise: 1e-07 is served "0.0000001".
"""
import math
import re
from decimal import Decimal
from typing import Optional

_DECIMAL_RE = re.compile(r"^-?(?:\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?$")

# Section 4.7.2: every CarbonFootprint property typed `decimal`.
CF_DECIMALS = (
    "declaredUnitAmount", "productMassPerDeclaredUnit",
    "pcfExcludingBiogenicUptake", "pcfIncludingBiogenicUptake",
    "fossilCarbonContent", "biogenicCarbonContent", "recycledCarbonContent",
    "fossilGhgEmissions", "landUseChangeGhgEmissions", "landCarbonLeakage",
    "landManagementFossilGhgEmissions", "landManagementBiogenicCO2Emissions",
    "landManagementBiogenicCO2Removals", "biogenicCO2Uptake", "biogenicNonCO2Emissions",
    "landAreaOccupation", "aircraftGhgEmissions", "packagingGhgEmissions",
    "packagingBiogenicCarbonContent", "outboundLogisticsGhgEmissions",
    "ccsTechnologicalCO2Capture", "technologicalCO2Removals", "ccuCarbonContent",
    "exemptedEmissionsPercent", "primaryDataShare",
)
# Section 4.11.1: the ratings of `dqi`, decimals in [1, 5] (range: pact._validate_dqi).
DQI_DECIMALS = ("technologicalDQR", "geographicalDQR", "temporalDQR")

REGIONS = (                                                  # geographyRegionOrSubregion
    "Africa", "Americas", "Asia", "Europe", "Oceania", "Australia and New Zealand",
    "Central Asia", "Eastern Asia", "Eastern Europe", "Latin America and the Caribbean",
    "Melanesia", "Micronesia", "Northern Africa", "Northern America", "Northern Europe",
    "Polynesia", "South-eastern Asia", "Southern Asia", "Southern Europe",
    "Sub-Saharan Africa", "Western Asia", "Western Europe",
)
_COUNTRY = re.compile(r"[A-Z]{2}")                           # ISO 3166-1 alpha-2
_SUBDIVISION = re.compile(r"[A-Z]{2}-[A-Z0-9]{1,3}")         # ISO 3166-2


def parse_decimal(raw) -> Optional[float]:
    """A PACT decimal string to float, or None if it is not one.

    The spec types every quantity as a STRING. A JSON number is tolerated on read
    (real-world senders emit them) but flagged, because emitting one is a spec
    violation on our side and would fail a conformance test. One beyond a double is
    what float() overflows it to, infinity, which `check_quantities` refuses: float() of
    a JSON integer that large raised, and validation answered 500.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            return float(raw)
        except OverflowError:
            return math.inf if raw > 0 else -math.inf
    if not isinstance(raw, str) or not _DECIMAL_RE.match(raw.strip()):
        return None
    try:
        return float(raw.strip())
    except ValueError:
        return None


def _is_decimal_string(raw) -> bool:
    return isinstance(raw, str) and bool(_DECIMAL_RE.match(raw.strip()))


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _nonempty_str_list(v) -> bool:
    return isinstance(v, list) and len(v) > 0 and all(
        isinstance(x, str) and x.strip() for x in v)


def _iso_datetime(v) -> bool:
    """A permissive ISO-8601 instant check — enough to reject prose, not a parser."""
    if not isinstance(v, str) or len(v) < 10:
        return False
    head = v[:10]
    return (head[4:5] == "-" and head[7:8] == "-"
            and head.replace("-", "").isdigit())


def decimal_text(value) -> Optional[str]:
    """A JSON number as the decimal string it is: the shortest digits that read back as the
    same double (`repr`), written out without an exponent. None for what is no finite
    number (a boolean, infinity, not a number at all)."""
    if not _is_number(value):
        return None
    if isinstance(value, int):
        return str(value)
    return format(Decimal(repr(value)), "f") if math.isfinite(value) else None


def wire_quantities(doc: dict) -> dict:
    """`doc` with each quantity stored as a JSON number rewritten as its decimal string, as
    /3 serves a footprint (section 4.3.1). A string is left byte-identical."""
    cf = doc.get("pcf")
    for obj, names in ((cf, CF_DECIMALS),
                       (cf.get("dqi") if isinstance(cf, dict) else None, DQI_DECIMALS)):
        if isinstance(obj, dict):
            for name in names:
                text = decimal_text(obj.get(name))
                if text is not None:
                    obj[name] = text
    return doc


# --- types ----------------------------------------------------------------------------

def _kind(v) -> str:
    """What JSON calls a value, or the value itself when it is a string."""
    if isinstance(v, str):
        return repr(v) if len(v) <= 40 else "a string that is not one"
    if isinstance(v, bool):
        return "a boolean"
    return ("a number" if _is_number(v) else "an array" if isinstance(v, list)
            else "an object" if isinstance(v, dict) else "null")


def _enum(values):
    return (lambda v: isinstance(v, str) and v in values), f"one of {list(values)}"


_STR = (lambda v: isinstance(v, str)), "a string"
_DATE_TIME = _iso_datetime, "a date-time, such as 2027-01-01T00:00:00Z"
_BOOL = (lambda v: isinstance(v, bool)), "true or false"
_OBJECT = (lambda v: isinstance(v, dict)), "an object"
_STRINGS = ((lambda v: isinstance(v, list) and all(isinstance(x, str) and x.strip()
                                                   for x in v)),
            "an array of non-empty strings")

PF_TYPES = {                                                         # section 4.6.1
    "companyName": _STR, "productDescription": _STR, "productNameCompany": _STR,
    "comment": _STR, "validityPeriodStart": _DATE_TIME, "validityPeriodEnd": _DATE_TIME,
    "productClassifications": _STRINGS,
}
CF_TYPES = {                                                         # section 4.7.2
    "geographyCountry": ((lambda v: isinstance(v, str) and bool(_COUNTRY.fullmatch(v))),
                         "an ISO 3166-1 alpha-2 country code, such as DE"),
    "geographyCountrySubdivision": (
        (lambda v: isinstance(v, str) and bool(_SUBDIVISION.fullmatch(v))),
        "an ISO 3166-2 subdivision code, such as FR-IDF"),
    "geographyRegionOrSubregion": _enum(REGIONS),
    "boundaryProcessesDescription": _STR, "ccsTechnologicalCO2CaptureIncluded": _BOOL,
    "technologicalCO2CaptureOrigin": _STR, "ccuCalculationApproach": _enum(("Cut-off",
                                                                            "Credit")),
    "ccuCreditCertification": _STR, "exemptedEmissionsDescription": _STR,
    "allocationRulesDescription": _STR, "verification": _OBJECT,
}
VERIFICATION_TYPES = {                                               # section 4.12.1
    "coverage": _enum(("PCF calculation model", "PCF program", "product level")),
    "providerName": _STR, "completedAt": _DATE_TIME, "standardName": _STR,
    "comments": _STR,
}
# Arrays of objects: (types, the properties each object requires).
EXTENSION = ({"specVersion": _STR, "dataSchema": _STR, "documentation": _STR,
              "data": _OBJECT}, ("specVersion", "dataSchema", "data"))      # 4.8.1
EF_SOURCE = ({"name": _STR, "version": _STR}, ("name", "version"))          # 4.10.1
RULE = ({"operator": _enum(("PEF", "EPD International", "Other")),          # 4.9.1
         "ruleNames": _STRINGS, "otherOperatorName": _STR}, ("operator", "ruleNames"))
# Absent when empty: the presence checks read "" as absent for these (pact.validate).
_EMPTY_IS_ABSENT = ("geographyCountry", "geographyCountrySubdivision",
                    "geographyRegionOrSubregion")


def _error(errors: list, field: str, message: str) -> None:
    errors.append({"field": field, "severity": "error", "message": message})


def _check(errors, where, obj, types, required=(), skip=()) -> None:
    for name, (ok, expected) in types.items():
        v = obj.get(name)
        if name in skip or (name in _EMPTY_IS_ABSENT and v == ""):
            continue
        if v is None:
            if name in required:
                _error(errors, f"{where}{name}", f"{name} is required: {expected}")
        elif not ok(v):
            _error(errors, f"{where}{name}", f"{name} must be {expected}; got {_kind(v)}")


def _check_array(errors, field, value, shape) -> None:
    if value is None:
        return
    if not isinstance(value, list):
        _error(errors, field, f"{field.split('.')[-1]} must be an array of objects; got "
                              f"{_kind(value)}")
        return
    types, required = shape
    for i, item in enumerate(value):
        if isinstance(item, dict):
            _check(errors, f"{field}[{i}].", item, types, required)
        else:
            _error(errors, f"{field}[{i}]", f"each entry must be an object; got "
                                            f"{_kind(item)}")


def check_types(doc: dict, errors: list) -> None:
    """Each ProductFootprint and CarbonFootprint property present is of its type. A
    required one the presence check already refused as empty is not reported again."""
    refused = [f for f in ("companyName", "productDescription", "productNameCompany")
               if doc.get(f) in ("", [], {})]
    _check(errors, "", doc, PF_TYPES, skip=refused)
    _check_array(errors, "extensions", doc.get("extensions"), EXTENSION)
    cf = doc.get("pcf")
    if not isinstance(cf, dict):
        return
    _check(errors, "pcf.", cf, CF_TYPES)
    if isinstance(cf.get("verification"), dict):
        _check(errors, "pcf.verification.", cf["verification"], VERIFICATION_TYPES)
    _check_array(errors, "pcf.secondaryEmissionFactorSources",
                 cf.get("secondaryEmissionFactorSources"), EF_SOURCE)
    _check_array(errors, "pcf.productOrSectorSpecificRules",
                 cf.get("productOrSectorSpecificRules"), RULE)


def check_quantities(cf: dict, errors: list, warnings: list, *, published: bool) -> None:
    """Every quantity present is a decimal string a double holds. A JSON number is a
    warning in a received footprint and an error in a published one."""
    numbers = []
    for f in CF_DECIMALS:
        raw = cf.get(f)
        if raw is None:
            continue
        value = parse_decimal(raw)
        if value is None:
            _error(errors, f"pcf.{f}", f"{f} must be a decimal string")
            continue
        if not _is_decimal_string(raw):
            numbers.append(f)
        if not math.isfinite(value):
            _error(errors, f"pcf.{f}",
                   f"{f} ({_kind(raw) if isinstance(raw, str) else 'a number'}) is beyond "
                   f"what a double holds (a magnitude over about 1.8e308): the figure "
                   f"stored from it could never be served again")
    dqi = cf.get("dqi")
    if isinstance(dqi, dict):
        numbers += [f"dqi.{k}" for k in DQI_DECIMALS if _is_number(dqi.get(k))]
    for f in numbers:
        name = f.split(".")[-1]
        if published:
            _error(errors, f"pcf.{f}",
                   f"{name} is a JSON number. A footprint this organisation publishes is "
                   f"served to its partners as it is stored, and the specification types "
                   f"every quantity as a decimal STRING (section 4.3.1): send it as one, "
                   f'"0.5" rather than 0.5')
        else:
            warnings.append({
                "field": f"pcf.{f}", "severity": "warning",
                "message": f"{name} is a JSON number; the spec types every quantity as a "
                           f"decimal STRING. Accepted on read, but emitting it this way "
                           f"would fail conformance."})

"""When a PACT footprint is valid, and how the three date filters ask (Tech Specs v3.0.3).

THE RULES, in the specification's words. ListFootprints (section 5.6.3) and a
RequestCreatedEvent's data (5.8.1) define the filters alike:

    validOn      "start validity period <= validOn <= end validity period"
    validAfter   "a validity period start > validAfter"
    validBefore  "a validity period end < validBefore"

each typed `string <date-time>`: RFC 3339 section 5.6, whose date-time names its zone. And
section 7.3: the validity period runs from validityPeriodStart (including) to
validityPeriodEnd (excluding), and "If no validity period is specified, the
ProductFootprint is valid for 3 years starting with referencePeriodEnd."

WHAT THIS REPLACED. `pact_host._lte` compared the first 19 characters of two strings, so no
zone was ever read: 2027-01-01T01:00:00+02:00, which is 23:00 UTC the day before, was
compared as 01:00. It was not strict, so a footprint whose validity starts AT validAfter
matched it. And a footprint with no validity period was judged by its REFERENCE period, the
time its data covers, which is before it is valid at all: it matched days of its reference
year and none of the three years it is valid for.

INSTANTS, NOT TEXT. A bound and a filter are each read as an instant (`Instant`: whole UTC
seconds, then the digits of the fraction of the next one) and compared exactly, at whatever
precision either was written.

A FILTER is what the specification types it as, an RFC 3339 date-time (`t` and `z` may be
lower case, 5.6's note); anything else is refused with 400 by both paths. A time with no
zone names no one instant, so it is refused as well. A STORED bound is evidence already held,
read whenever its text determines an instant: an offset written +hhmm or +hh determines one
just as +hh:mm does. A bound that does not (no zone, a date alone, not a date) is
UNDETERMINED. A footprint matches a date filter only when its validity is shown to satisfy
it, so it matches no filter that needs a bound it cannot determine (validOn needs both,
validAfter the start, validBefore the end); with no date filter it is served as always.
Unknown is not a yes: handed to a partner who asked for the footprints valid today, it
would be used as one.

ONE BOUND GIVEN ALONE. Section 7.3 says what applies when neither is given, and bounds what
may be given (a start no earlier than referencePeriodEnd, an end no later than three years
after it). The bound left out is taken from that same default: the edge of the window it
must lie in.
"""
import calendar
import re
from types import SimpleNamespace
from typing import NamedTuple, Optional

# A RequestCreatedEvent data field / ListFootprints parameter -> the `matches` argument.
DATE_FILTERS = (("validOn", "valid_on"), ("validAfter", "valid_after"),
                ("validBefore", "valid_before"))
DEFAULT_VALIDITY_YEARS = 3                                   # section 7.3

_DATE_TIME = (r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})"
              r"(?:\.([0-9]+))?")
# RFC 3339 section 5.6: Z, or +hh:mm / -hh:mm. ASCII digits only ([0-9], not \d).
_FILTER = re.compile(_DATE_TIME + r"(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))")
# A stored bound: also +hhmm and +hh, ISO 8601's other ways of writing the same offset.
_STORED = re.compile(_DATE_TIME + r"(?:([Zz])|([+-])([0-9]{2})(?::?([0-9]{2}))?)")


class Instant(NamedTuple):
    """A point in time, ordered as one. `seconds`: whole seconds since 1970-01-01T00:00:00Z
    on the proleptic Gregorian calendar; `fraction`: the digits of the fraction of the next
    second with trailing zeros stripped, which compare as strings as they do as numbers."""
    seconds: int
    fraction: str


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Days from 1970-01-01 to the date, for ANY year: three years after a reference period
    ending in 9999 is a date `datetime` cannot hold (H. Hinnant's days_from_civil)."""
    year -= month <= 2
    era = year // 400
    yoe = year - era * 400
    doy = (153 * (month - 3 if month > 2 else month + 9) + 2) // 5 + day - 1
    return era * 146097 + yoe * 365 + yoe // 4 - yoe // 100 + doy - 719468


def _real(year: int, month: int, day: int, hour: int = 0, minute: int = 0,
          second: int = 0) -> bool:
    """A day the month has, at a time the day has: hour 24 and second 60 are refused."""
    return (1 <= month <= 12 and 1 <= day <= calendar.monthrange(2000 + year % 400, month)[1]
            and hour <= 23 and minute <= 59 and second <= 59)


def _fields(value, pattern) -> Optional[tuple]:
    """(year, month, day, hour, minute, second, fraction digits, offset minutes) of a
    date-time `pattern` matches whole, or None. A day the month does not have, hour 24 and
    second 60 are refused, as they were."""
    match = pattern.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    year, month, day, hour, minute, second, frac, zulu, sign, off_h, off_m = match.groups()
    year, month, day, hour, minute, second = (
        int(v) for v in (year, month, day, hour, minute, second))
    if not _real(year, month, day, hour, minute, second):
        return None
    offset = 0
    if not zulu:
        off_h, off_m = int(off_h), int(off_m or 0)
        if off_h > 23 or off_m > 59:
            return None
        offset = (off_h * 60 + off_m) * (-1 if sign == "-" else 1)
    return year, month, day, hour, minute, second, (frac or "").rstrip("0"), offset


def _instant(fields: tuple) -> Instant:
    year, month, day, hour, minute, second, frac, offset = fields
    return Instant(_days_from_civil(year, month, day) * 86400 + hour * 3600 + minute * 60
                   + second - offset * 60, frac)


def _years_later(fields: tuple, years: int) -> tuple:
    """The same wall-clock time `years` later; 29 February becomes the 28th in a common
    year, so the default period never runs past the three years section 7.3 allows."""
    year, month, day = fields[0] + years, fields[1], fields[2]
    if (month, day) == (2, 29) and not calendar.isleap(year):
        day = 28
    return (year, month, day) + fields[3:]


def filter_instant(label: str, value) -> Optional[Instant]:
    """A date filter as an instant: None when absent (None), ValueError naming `label` when
    it is not an RFC 3339 date-time."""
    if value is None:
        return None
    fields = _fields(value, _FILTER)
    if fields is None:
        raise ValueError(f"{label} must be a date-time with its zone (RFC 3339, as PACT types "
                         f"it), such as 2027-01-01T00:00:00Z or 2027-01-01T02:00:00+02:00")
    return _instant(fields)


def query_date_filters(params) -> dict:
    """`valid_on`, `valid_after` and `valid_before` from a ListFootprints query, or ValueError
    naming the parameter. Each is ONE date-time, so one given twice is refused: `q.get` kept
    the last and never read the other. An EMPTY value (`?validOn=`, or `?validOn`) is not
    an absent one: it asks for a date filter and names no instant, so it is refused, as
    the event path refuses "". Dropped, it answered every footprint. Left out, a date
    filter is no filter."""
    out = {}
    for key, kw in DATE_FILTERS:
        given = params.getlist(key)
        if len(given) > 1:
            raise ValueError(f"{key} is one date-time, and it was given {len(given)} times")
        value = given[0] if given else None
        try:
            out[kw] = filter_instant(key, value)
        except ValueError as exc:
            if " " in value and _fields(value.replace(" ", "+"), _FILTER):
                raise ValueError(f"{exc}. A '+' in a query string arrives as a space unless "
                                 f"it is sent as %2B") from None
            raise
    return out


def validity_period(row) -> tuple:
    """(start, end) of a footprint's validity period as instants (section 7.3), each None
    when it is undetermined: see the module docstring."""
    ref_end = _fields(row.reference_period_end, _STORED)

    def bound(stored, default: Optional[tuple]) -> Optional[Instant]:
        fields = default if stored is None else _fields(stored, _STORED)
        return None if fields is None else _instant(fields)
    return (bound(row.validity_period_start, ref_end),
            bound(row.validity_period_end,
                  ref_end and _years_later(ref_end, DEFAULT_VALIDITY_YEARS)))


def valid_for(row, *, valid_on: Optional[Instant] = None,
              valid_after: Optional[Instant] = None,
              valid_before: Optional[Instant] = None) -> bool:
    """Whether a footprint passes the date filters given, compared as section 5.6.3 defines
    them. True when none is given; False whenever a bound a filter needs is undetermined."""
    given = (valid_on, valid_after, valid_before)
    if any(v is not None and not isinstance(v, Instant) for v in given):
        raise TypeError("a date filter is compared as an instant: read it with filter_instant")
    if all(v is None for v in given):
        return True
    start, end = validity_period(row)
    if valid_on is not None and not (start is not None and end is not None
                                     and start <= valid_on <= end):
        return False
    if valid_after is not None and not (start is not None and start > valid_after):
        return False
    return valid_before is None or (end is not None and end < valid_before)


# A DOCUMENT'S date-time property, as the import accepts one: a stored bound's grammar with
# its zone optional, or a date alone. A time with no zone and a date alone name no instant,
# so a validity bound written either way is UNDETERMINED (above), but each is a real date.
# Anything else (month 13, 30 February, hour 24, prose after a date) is no date-time at all.
# The validator once looked at the first ten characters only, so it passed what this module
# could not read: one rule now, for the validator and the filters both.
_NO_ZONE = re.compile(_DATE_TIME)
_DATE_ALONE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")


def is_date_time(value) -> bool:
    """Whether a PACT document's date-time property is one, by this module's grammar and
    calendar: a real date, alone or at a real time of day, with or without its zone."""
    if _fields(value, _STORED) is not None:
        return True
    match = isinstance(value, str) and (_NO_ZONE.fullmatch(value)
                                         or _DATE_ALONE.fullmatch(value))
    return bool(match) and _real(*(int(g) for g in match.groups()[:6]))


def stored_instant(value) -> Optional[Instant]:
    """The instant a stored date-time names, or None when it names none (see above)."""
    fields = _fields(value, _STORED)
    return None if fields is None else _instant(fields)


def undetermined_bound_warnings(doc: dict) -> list:
    """A warning for each date-time a published footprint's validity period is read from
    that names no instant: /3 then matches the footprint against no date filter needing
    that bound (`valid_for`). Read as `validity_period` reads the row the import stores,
    since the row holds these properties verbatim. One that is no date-time at all is the
    validator's error, not a warning here."""
    cf = doc.get("pcf") if isinstance(doc.get("pcf"), dict) else {}
    start, end = validity_period(SimpleNamespace(
        validity_period_start=doc.get("validityPeriodStart"),
        validity_period_end=doc.get("validityPeriodEnd"),
        reference_period_end=cf.get("referencePeriodEnd")))
    decided = {}                         # (field, value) -> the bounds it leaves undetermined
    for bound, which, own in ((start, "start", "validityPeriodStart"),
                              (end, "end", "validityPeriodEnd")):
        field, value = ((own, doc[own]) if doc.get(own) is not None
                        else ("pcf.referencePeriodEnd", cf.get("referencePeriodEnd")))
        if bound is None and is_date_time(value):
            decided.setdefault((field, value), []).append(which)
    filters = {"start": "validAfter", "end": "validBefore"}
    return [{"field": field, "severity": "warning",
             "message": f"{field.split('.')[-1]} {value!r} names no single instant: it has "
                        f"no time of day or no zone. So the validity period's "
                        f"{' and '.join(bounds)} it decides is undetermined, and a partner's "
                        f"validOn or {' or '.join(filters[b] for b in bounds)} filter "
                        f"(ListFootprints, RequestCreatedEvent) will not match this "
                        f"footprint. Write it with its zone, such as 2027-01-01T00:00:00Z."}
            for (field, value), bounds in decided.items()]


# What `GET /3/footprints` serves as its description in the OpenAPI document: the contract a
# partner integrates against. FastAPI serves a route's docstring OR its `description=`, so
# the whole text is here, beside the date rules it states, and app/main.py passes it in.
LIST_FOOTPRINTS_CONTRACT = """ListFootprints. Array filters arrive as REPEATED query keys.

Filtering is OR within a criterion and AND between criteria, with values
compared case-insensitively. Deprecated footprints are included unless
status=Active is explicitly requested. A repeated `status` matches ANY of its
values, each of which must be Active or Deprecated.

`validOn`, `validAfter` and `validBefore` are each ONE date-time with its zone (RFC
3339: `2027-01-01T00:00:00Z`, a `+` sent as `%2B`), compared as instants as section
5.6.3 defines them: start <= validOn <= end, start > validAfter, end < validBefore. The
validity period is validityPeriodStart to validityPeriodEnd, or the 3 years from
referencePeriodEnd where none is given (section 7.3); a footprint matches no date filter
that needs a bound its stored period does not determine. Any other value, an empty one
included, or one given twice, is `400` `BadRequest` naming it; one left out filters
nothing. A RequestCreatedEvent's date filters are matched the same way."""

"""Dates and instants: parsed once where they enter, stored canonical, compared as dates.

A date a caller sends is read HERE and stored as `date.isoformat()`, never as the text it
arrived in. Python's `date.fromisoformat` reads "20250101" (ISO 8601 basic format) and
"2025-W01-1" (a week date) as well as "2025-01-01", and the platform's own reader
(`calc._parse_iso_date`) took all three, so POST /reporting_periods stored the first two
as sent. Every later reader then disagreed with every other: the hourly report's
strptime refused them ("no usable start/end date"), and each string comparison read
"20240101" as later than "2024-06-30", so a cutoff of 1 January 2024 admitted a position
dated June 2024. A writer therefore accepts only the extended calendar form YYYY-MM-DD,
as `hourly_meter_register.parse_day` already did, and stores the date it read.

An INSTANT (a moment, not a day) is read by `calc.parse_instant`, the rule every
credential expiry is read by: any ISO 8601 date or date-time, "Z" accepted, a stamp with
no offset read as UTC, and a date alone read as midnight UTC at its start. It is compared
as an aware UTC datetime, never as text: "10:00+05:00" is 05:00Z, earlier than "09:00Z",
which a string comparison placed after it.

Stored rows are READ leniently (`calc._parse_iso_date`, `instant_utc`): a value written
before this rule is still read as the date it names, and one that cannot be read at all
is reported by the caller, never treated as an open bound or as "before every cutoff".
"""
import re
from datetime import date, datetime, timezone
from typing import Optional

from .report_inputs import ReportInputError

# ASCII digits only: `\d` also matches Arabic-Indic and other Unicode digits, which
# `date.fromisoformat` would then read.
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# The longest reporting period accepted: two years, 731 days inclusive. A sustainability
# statement covers the period of the financial statements (ESRS 1 para 73; IFRS S1 para
# 64), and the longest financial period UK company law allows is a first or extended
# accounting reference period of 18 months (Companies Act 2006 ss. 391(5) and 392(5)).
# Two years refuses no such period, a 53-week year (371 days) or a transition period, and
# bounds every walk over a period's days or hours: the hourly report enumerates every
# hour, and a 1,000-year period was 8.7 million of them.
MAX_PERIOD_DAYS = 731


class DateRefused(ReportInputError):
    """A date or instant the platform will not take; str() says why. Raised in a route,
    a report's renderer, its export or its checklist, it answers 400 with that message
    (main's ReportInputError handler)."""


def parse_day(value) -> Optional[date]:
    """The calendar date `value` writes as YYYY-MM-DD (surrounding blanks ignored), or
    None for anything else: a basic or week-date form, a datetime, a non-date."""
    if not isinstance(value, str) or not _DAY.fullmatch(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _refusal(name: str, value) -> DateRefused:
    return DateRefused(f"{name} must be a date written YYYY-MM-DD, not {value!r}")


def canonical_day(value, name: str) -> Optional[str]:
    """`value` as a writer stores it: None stays None (no date given); anything else is
    its YYYY-MM-DD date, or DateRefused naming `name`."""
    if value is None:
        return None
    d = parse_day(value)
    if d is None:
        raise _refusal(name, value)
    return d.isoformat()


def stored_day(value):
    """A STORED date as the YYYY-MM-DD it names, read leniently, so text compared with it
    or disclosed from it is the day itself. A period a filed run has read keeps its legacy
    text ('20250630', '2025-W27-1'), because the run's evidence-pack hash covers it, and
    '2025-07-15' sorts before both. A value that names no day is returned as it is."""
    from .calc import _parse_iso_date
    d = _parse_iso_date(value) if isinstance(value, str) else None
    return d.isoformat() if d is not None else value


def unread_date_note(stored, line: dict) -> Optional[str]:
    """What a reader of a line is told when its activity's own date cannot be read and its
    consumption window counted and priced it instead; None for every other line. Only the
    answer to the upload used to say so, and the run, its lineage and its pack showed an
    empty date without a word. Read from the date stored and the basis the run froze on the
    line (`calc.pricing_date`), so a run already filed says it and nothing frozen is
    written."""
    from .calc import _parse_iso_date
    priced = line.get("pricing_date")
    if not isinstance(priced, dict) or _parse_iso_date(stored) is not None \
            or not str(priced.get("basis")).startswith("consumption_window"):
        return None
    return (f"the activity's own date is missing or cannot be read: it is counted and priced "
            f"by its consumption window, at {priced.get('date')}")


def date_note(stored, line: dict) -> dict:
    """`unread_date_note` as the key a line's activity carries, absent where there is none."""
    note = unread_date_note(stored, line)
    return {} if note is None else {"date_note": note}


def reporting_period_bounds(start, end) -> tuple:
    """(start_date, end_date) of a reporting period as stored, each canonical or None
    (an open bound). DateRefused when a bound is not a date written YYYY-MM-DD, when the
    start follows the end, or when the period is longer than MAX_PERIOD_DAYS."""
    s, e = canonical_day(start, "start_date"), canonical_day(end, "end_date")
    if s is not None and e is not None:
        days = (date.fromisoformat(e) - date.fromisoformat(s)).days + 1
        if days < 1:
            raise DateRefused("start_date must be on or before end_date")
        if days > MAX_PERIOD_DAYS:
            raise DateRefused(
                f"a reporting period may cover at most {MAX_PERIOD_DAYS} days (two years); "
                f"{s} to {e} covers {days}. A reporting period is the period of the "
                f"financial statements (ESRS 1 para 73, IFRS S1 para 64), which UK company "
                f"law caps at 18 months; report a longer span as consecutive periods")
    return s, e


def instant_utc(value) -> Optional[datetime]:
    """A stored instant as an aware UTC datetime, or None when it cannot be read (or lies
    so near the edge of datetime's range that it cannot be moved to UTC)."""
    from .calc import parse_instant
    dt = parse_instant(value) if isinstance(value, str) else None
    if dt is None:
        return None
    try:
        return dt.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def require_instant(value, name: str) -> datetime:
    """A caller's instant as an aware UTC datetime, or DateRefused naming `name` and why:
    text that is not an instant, or an instant that cannot be moved to UTC because, in
    UTC, it lies past an end of the range a datetime holds."""
    from .calc import parse_instant
    if (parse_instant(value) if isinstance(value, str) else None) is None:
        raise DateRefused(
            f"{name} must be an ISO 8601 date or date-time, such as 2026-12-23 or "
            f"2026-12-23T09:30:00+01:00, not {value!r}")
    dt = instant_utc(value)
    if dt is None:
        raise DateRefused(
            f"{name} {value!r} is an instant outside the range that can be compared: in "
            f"UTC it falls before 0001-01-01T00:00:00Z or after 9999-12-31T23:59:59Z")
    return dt

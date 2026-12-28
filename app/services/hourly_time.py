"""Reading an hour: the one parser for every hourly timestamp, and the one hour key.

Hourly Scope 2 scores load against certificates and grid intensity hour by hour, so the
time a row names decides which hour its kWh lands in. Every reader and writer of an
hourly row — the CSV and Green Button load writers, the certificate and intensity POSTs,
the matcher — reads time through this module, so one value means one instant everywhere.
`period_hours` is the one reading of which hours a reporting period holds.
"""
import re
from datetime import datetime, timedelta
from typing import Optional

# A trailing UTC designator or offset: "Z", "+02:00", "-0500", "+05". Searched for only
# AFTER the date, so the "-01" of "2027-01-01" is never read as an offset.
_OFFSET = re.compile(r"(?:([Zz])|([+-])(\d{2}):?(\d{2})?)$")
_DATE_ONLY = "%Y-%m-%d"
_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M", "%Y-%m-%dT%H", _DATE_ONLY)

# An instant is kept at least a day inside what `datetime` can hold. Converting an
# offset can step outside it ("0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-01:00"),
# and the matcher steps an hour past a certificate window and a day past a period's
# end. Either used to raise OverflowError out of the CSV upload, both POSTs, the
# migration, and the report of every tenant once one such intensity row was stored.
# A value outside the window names no instant this platform can place in an hour, so it
# is unparseable, like any other.
_EARLIEST = datetime.min + timedelta(days=1)
_LATEST = datetime.max - timedelta(days=1)


def _parse_instant(value) -> Optional[tuple]:
    """(UTC-naive datetime, offset was stated, has a time of day), or None.

    An explicit offset is CONVERTED: "13:00:00+02:00" is 11:00 UTC and "13:00:00-05:00"
    is 18:00 UTC. ("Z" is +00:00.) This used to drop a "+hh:mm" — storing the hour two
    hours late — and refuse a "-hh:mm" outright.

    A value with NO offset is read as UTC. That is the documented meaning of every hour
    column here (models: "ISO-8601 UTC"), of the reporting-period dates the window is
    cut from, and of every row already stored, so it is a statement in UTC rather than
    an unknown zone; the CSV upload counts such rows in its response so a file exported
    in local time is visible. An offset that is not a real one ("+25:00", "+garbage")
    makes the value unparseable — never ignored — and so does an instant outside
    [_EARLIEST, _LATEST].
    """
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    head, tail = s[:10], s[10:]
    offset = None
    m = _OFFSET.search(tail)
    if m:
        if m.group(1):
            offset = timedelta(0)
        else:
            hh, mm = int(m.group(3)), int(m.group(4) or 0)
            if hh > 23 or mm > 59:
                return None
            offset = timedelta(hours=hh, minutes=mm) * (1 if m.group(2) == "+" else -1)
        tail = tail[:m.start()]
    for fmt in _FORMATS:
        try:
            dt = datetime.strptime(head + tail, fmt)
        except ValueError:
            continue
        try:
            dt = dt - offset if offset is not None else dt
        except OverflowError:
            return None
        if not (_EARLIEST <= dt <= _LATEST):
            return None
        return dt, offset is not None, fmt != _DATE_ONLY
    return None


def _parse_hour(value: Optional[str]) -> Optional[datetime]:
    """ISO-8601 to a UTC-naive datetime, or None. Never guesses a format.

    An explicit offset is converted to UTC; no offset means UTC (see _parse_instant).
    """
    parsed = _parse_instant(value)
    return parsed[0] if parsed else None


def period_hours(period) -> Optional[tuple]:
    """[start, end) of a reporting period in UTC hours: from start_date to the end of the
    INCLUSIVE end_date. None when either names no day.

    The one definition: the hourly report scopes itself by it, and the certificate register
    decides by it whether a retirement counts. Each parsed the stored text as an hour, which
    reads YYYY-MM-DD and not '20270101' or '2026-W53-5', the text a period keeps once a
    filed run has read it (the run's evidence-pack hash covers it). So the period of a filed
    run had no hourly report, no certificate could be retired against it, and a retirement
    stored against it read as one that counts nowhere. The bounds are read through
    dates.stored_day, as the run and the removals gate read them.
    """
    from .dates import stored_day
    start, last = (_parse_hour(stored_day(d)) for d in (period.start_date, period.end_date))
    if start is None or last is None:
        return None
    return start, last + timedelta(days=1)


def _hour_key(dt: datetime) -> str:
    """The canonical hour bucket: everything is attributed to the hour it starts in."""
    return dt.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00:00")


def _on_the_hour(dt: datetime) -> bool:
    return dt.minute == 0 and dt.second == 0 and dt.microsecond == 0


def hour_start_key(value) -> tuple:
    """(canonical UTC hour key, None) for a value that names the START of one UTC hour,
    else (None, rejection dict).

    Every writer of an hourly row stores this key and nothing else, so one hour has one
    spelling: "…T00:00:00", "…T00:00:00Z", "…T00:00Z" and "…T00:00:00+00:00" are one
    row, not four rows the matcher sums. Refused rather than bucketed:
      * a value off the hour ("00:15", or "13:00+05:30", which is 07:30 UTC). It is part
        of an hour, or an hour straddling two; either way storing it as an hour would
        let a partial hour look complete, and summing quarters is the caller's job (or
        the Green Button importer's, which checks every hour is fully covered);
      * a date with no time ("2027-01-01"), which reads as midnight but is as likely to
        be a daily total as the 00:00 hour.
    The `reason` strings are part of the CSV endpoint's response contract.
    """
    parsed = _parse_instant(value)
    if parsed is None:
        return None, {"reason": "unparseable hour_start", "value": value}
    dt, _, has_time = parsed
    if not has_time:
        return None, {"reason": "hour_start has no time of day", "value": value}
    if not _on_the_hour(dt):
        return None, {"reason": "hour_start is not the start of a UTC hour", "value": value,
                      "utc": dt.strftime("%Y-%m-%dT%H:%M:%S")}
    return _hour_key(dt), None


def _hours_between(start: datetime, end: datetime) -> list:
    """Hour buckets a [start, end) window touches. End-exclusive."""
    if end <= start:
        return []
    out, cur = [], start.replace(minute=0, second=0, microsecond=0)
    while cur < end:
        out.append(_hour_key(cur))
        cur += timedelta(hours=1)
    return out

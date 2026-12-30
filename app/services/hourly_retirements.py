"""Which retirements count in a period's report, and the report's account of those that
count in none.

A certificate is retired against the one period it is claimed in. The report counts it
only there, or in a period that restates that one once it is frozen (`for_restated`:
exactly the same dates), and only in the hours it was produced in, so a retirement against a period its
production falls outside is no claim in any report. POST /hourly/certificates/{id}/retire
refuses one now; those stored before it did stay stored. `counts_nowhere` is the one rule:
retire, withdraw, a duplicate's 409 and the report all apply it.

NAMED, NOT ONLY COUNTED
In the report of the period such a certificate was produced in, it was
`excluded.retired_for_another_period: 1`, the entry a certificate rightly claimed in
another period makes. Nothing said that it is claimed nowhere, or that it may be withdrawn
and registered again. `block` names each one, with the reason and the remedy.

They stay in the counts they were in. `excluded` and `reconciliation` partition the
certificates held, by count and by kWh, and a reader who adds them up, or reads
retired_for_another_period, finds what was there before; the block says which part of each
count is claimed nowhere (`counted_under`), so nothing is counted twice. Not every one is
under retired_for_another_period: one retired against the very period asked for may be
outside it, or have a window that cannot be read.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from ..models import GranularCertificate, ReportingPeriod
from .dates import stored_day
from .hourly_bounds import ANNUAL_CERTIFICATE_REMEDY, MAX_CERTIFICATE_WINDOW_HOURS
from .hourly_certificates import _LISTED, _kwh
from .hourly_finite import fsum
from .hourly_time import _parse_hour, period_hours


def own_period(db: Session, organisation_id: int,
               period_id: int) -> Optional[ReportingPeriod]:
    return db.query(ReportingPeriod).filter(
        ReportingPeriod.id == period_id,
        ReportingPeriod.organisation_id == organisation_id).first()


def _window(c: GranularCertificate) -> Optional[tuple]:
    """[from, to) of `c`'s production, or None when the report cannot read it
    (hourly_inputs: either end unreadable, or the end not after the start)."""
    made_from, made_to = _parse_hour(c.production_start), _parse_hour(c.production_end)
    if made_from is None or made_to is None or made_to <= made_from:
        return None
    return made_from, made_to


def _overlap(window: tuple, hours: tuple) -> bool:
    return max(window[0], hours[0]) < min(window[1], hours[1])


def _judge(c: GranularCertificate, window: Optional[tuple], p: Optional[ReportingPeriod],
           hours: Optional[tuple]) -> Optional[tuple]:
    """`counts_nowhere`, over a window and a period's hours already read."""
    if p is None:
        return "missing", "the period is not this organisation's"
    if hours is None:
        return "undated", (f"reporting period {p.id} has no usable start_date and end_date "
                           f"({p.start_date!r} to {p.end_date!r})")
    if window is None:
        return "unreadable", (f"its production window cannot be read "
                              f"({c.production_start!r} to {c.production_end!r})")
    if not _overlap(window, hours):
        return "outside", (f"it was produced from {c.production_start} to "
                           f"{c.production_end} (UTC), outside reporting period {p.id} "
                           f"({stored_day(p.start_date)} to {stored_day(p.end_date)})")
    return None


def counts_nowhere(c: GranularCertificate, p: Optional[ReportingPeriod]) -> Optional[tuple]:
    """(kind, why) when certificate `c`, retired against period `p`, would count in no
    period's report; None when its production overlaps p's hours. The report counts a
    retired certificate only in its period's hours, and none whose window it cannot read.
    A period's dates and a certificate's window are never edited, so once true it stays
    true."""
    return _judge(c, _window(c), p, None if p is None else period_hours(p))


def void_retirement(db: Session, c: GranularCertificate) -> Optional[str]:
    """Why `c`'s retirement counts in no period's report, or None: unretired, or retired
    against a period it counts in. Such a retirement is no claim made."""
    if c.retired_for_period_id is None:
        return None
    void = counts_nowhere(c, own_period(db, c.organisation_id, c.retired_for_period_id))
    return void and void[1]


def remedy(c: GranularCertificate) -> str:
    """What the holder of a certificate retired for nothing can do, in requests the API
    accepts. Registration refuses a window over MAX_CERTIFICATE_WINDOW_HOURS, so an annual
    certificate stored before it did is sent where one belongs."""
    withdraw = (f"withdraw it (POST /hourly/certificates/{c.id}/withdraw, with a reason in "
                f"the JSON body)")
    window = _window(c)
    if window and (window[1] - window[0]).total_seconds() / 3600 > MAX_CERTIFICATE_WINDOW_HOURS:
        return (f"{withdraw}. Its production window is longer than the "
                f"{MAX_CERTIFICATE_WINDOW_HOURS} hours an hourly certificate may cover, so "
                f"to claim it, {ANNUAL_CERTIFICATE_REMEDY}")
    return (f"{withdraw}, register it again (POST /hourly/certificates), its window "
            f"corrected if that was what was wrong, and retire it against the period its "
            f"production falls in")


_NOTE = (
    "Certificates retired but claimed in no period's report: retired against a period they "
    "were not produced in, one with no usable dates or one that is not this organisation's, "
    "or with a production window that cannot be read. No report counts such a certificate, "
    "that of the period it was produced in included. They are part of the certificates in "
    "`excluded` and in reconciliation, not in addition to them: `counted_under` gives how "
    "many of them, and how much of their energy, are in each count there. `listed` gives, "
    "for each, why its retirement counts nowhere and what to do; those produced in this "
    f"period come first, then the lowest certificate id, and at most {_LISTED} are listed. "
    "produced_in_this_period is null when the period has no hours or the certificate's "
    "window cannot be read.")


def for_restated(from_restated: list) -> dict:
    """certificates.retired_for_restated_periods, for the available and the unavailable
    report: `from_restated` is hourly_inputs' list of (certificate, its kWh in the period)."""
    by_period = {}
    for c, kwh in from_restated:
        by_period.setdefault(c.retired_for_period_id, []).append((c.id, kwh))
    return {
        "certificates": len(from_restated),
        "kwh_in_period": _kwh(fsum(kwh for _, kwh in from_restated)),
        "by_period": [{
            "reporting_period_id": p, "certificates": len(held),
            "kwh_in_period": _kwh(fsum(kwh for _, kwh in held)),
            "certificate_ids": sorted(i for i, _ in held)[:_LISTED],
        } for p, held in sorted(by_period.items())],
        "note": "Certificates retired for a frozen period over exactly the same dates that "
                "this one restates. A frozen period takes no new run and a certificate is "
                "retired once, so they count here too: the same claim for the same hours, "
                "restated. They are part of this report's figures, not in addition to them, "
                "and a certificate retired for this period is not in the frozen period's "
                f"report. At most {_LISTED} ids are listed for each period.",
    }


def block(db: Session, organisation_id: int, excluded: dict, retired_not_placed: list,
          start: Optional[datetime], end: Optional[datetime]) -> dict:
    """certificates.retired_for_no_period, for the available and the unavailable report.

    `excluded` is the report's exclusion counts; `retired_not_placed` hourly_inputs' list
    of (certificate, the `excluded` count it is in) for every retired certificate placed
    in no hour of the period, which every one that counts nowhere is. The organisation's
    periods are read once: it can hold many thousands of certificates."""
    periods = {} if not retired_not_placed else {
        p.id: (p, period_hours(p)) for p in db.query(ReportingPeriod).filter(
            ReportingPeriod.organisation_id == organisation_id)}
    asked = None if start is None else (start, end)
    void = []
    for c, term in retired_not_placed:
        window = _window(c)
        found = _judge(c, window, *periods.get(c.retired_for_period_id, (None, None)))
        if found is not None:
            here = None if window is None or asked is None else _overlap(window, asked)
            void.append((c, term, found[1], here))
    void.sort(key=lambda v: (v[3] is not True, v[0].id))
    return {
        "certificates": len(void),
        "kwh": _kwh(fsum(c.kwh or 0.0 for c, *_ in void)),
        "counted_under": [{
            "term": name,
            "certificates": sum(1 for v in void if v[1] == name),
            "kwh": _kwh(fsum(v[0].kwh or 0.0 for v in void if v[1] == name)),
        } for name in excluded],
        "listed": [{
            "certificate_id": c.id,
            "certificate": f"{c.issuer}/{c.certificate_ref}",
            "kwh": c.kwh,
            "production_start": c.production_start,
            "production_end": c.production_end,
            "produced_in_this_period": here,
            "retired_for_period_id": c.retired_for_period_id,
            "counted_under": term,
            "why": why,
            "remedy": remedy(c),
        } for c, term, why, here in void[:_LISTED]],
        "note": _NOTE,
    }

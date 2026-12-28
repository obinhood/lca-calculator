"""Hourly certificates and deliverability links: written once, whatever their spelling,
and retired once, against a period they belong to.

A certificate is the one hourly input that is a CLAIM: matched against load, it lowers
the market-based figure. So the register makes sure each is counted once.

ONE CERTIFICATE, ONE ROW
(issuer, certificate_ref) was unique as typed, so 'EnergyTagCo'/'GC-0001',
'EnergyTagCo '/'GC-0001' and 'energytagco'/'GC-0001' were three certificates, each
matched: one organisation's CFE score doubled. Both parts are now stripped and composed
(Unicode NFC: 'É' sent as one code point, or as 'E' and a combining accent as text from
macOS often is, is one text by Unicode's own definition, canonical equivalence, UAX #15),
and a blank one, or one holding a character that does not print, is refused. NFC, not
NFKC: compatibility folding would read a fullwidth or superscript character as another,
and could merge two references that differ. The issuer is compared
without case: it names a registry or issuing body, and no registry tells two issuers
apart by case. The reference keeps its case: no registry rule says references are
case-insensitive (EnergyTag's scheme standard asks only that each certificate carry a
unique identifier; Project-Origin's are UUIDs), and folding it could refuse a second,
real certificate with no way to register it. The database holds the same rule
(uq_gc_issuer_lower_ref), so two registrations in flight at once, from two
organisations, which no organisation lock serialises, end in a 409, never a 500.

RETIRED ONCE, AGAINST A PERIOD IT BELONGS TO
A certificate retired against a period its production falls outside counts in no
period's report: excluded as "retired for another period" from the one it belongs to,
and outside the one it was retired against. So a retirement is refused unless the
period has dates and the certificate's window overlaps the period's hours, as the
report scopes them (`period_hours`, `_counts_nowhere`). The retirement itself is one
conditional UPDATE, matching only while the certificate is unretired or retired against
this same period: two retirements against two periods at once cannot both succeed.
main stored such retirements before this rule. One that counts nowhere is no claim in
any report, so its certificate may be withdrawn and registered again, and every refusal
it meets says so.

WITHDRAWN, NEVER EDITED
A certificate registered in error (a wrong window, a wrong figure) is withdrawn while it
is unretired, or while its retirement counts in no period: its row is deleted, so its
identity is free for the correct registration, and a record of what it was (its
retirement included), who withdrew it and why is kept in granular_certificate_withdrawals
(GET /hourly/certificate_withdrawals). A retirement that counts is a claim made, and its
certificate is not withdrawn.

ONE LINK PER PAIR
A deliverability link's regions are stored as the matcher reads them (`_region`), a
blank one or one over MAX_REGION_CHARS refused, and a pair already declared is a 409
naming it, before the insert and at the database's refusal alike.
"""
import logging
import math
import unicodedata
from datetime import timedelta
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import (DeliverabilityLink, GranularCertificate, GranularCertificateWithdrawal,
                      ReportingPeriod)
from .crosswalk_chain import too_long
from .hourly_bounds import (ANNUAL_CERTIFICATE_REMEDY, MAX_CERTIFICATE_WINDOW_HOURS,
                            certificate_kwh_ceiling, intensity_refusal)
from .hourly_inputs import _region
from .hourly_time import _parse_hour

log = logging.getLogger("app.hourly_certificates")

MAX_REASON_CHARS = 2000
# Per identity part, as stored. Both parts share one unique index entry, which PostgreSQL
# holds to 2,704 bytes: two of these at UTF-8's widest, 4 bytes a character, take 2,040.
MAX_IDENTITY_CHARS = 255
# A region, an intensity's source and its version: the three share one index entry.
MAX_REGION_CHARS = 200
_STAMP = "%Y-%m-%dT%H:%M:%S"


class Refused(Exception):
    """A write refused, with the HTTP status and the detail the route answers."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# --- what may be stored -------------------------------------------------------------

def identity_part(value: Optional[str], name: str) -> str:
    """One part of a certificate's identity as it is stored and compared: composed
    (NFC) and stripped, and refused blank, past MAX_IDENTITY_CHARS, or holding a
    character that does not print (str.isprintable: a control or format character, or a
    space other than U+0020, such as a no-break space)."""
    v = unicodedata.normalize("NFC", value or "").strip()
    if not v:
        raise Refused(400, f"{name} must not be blank: a certificate is known by its "
                           f"issuer and reference")
    long = too_long(name, v, MAX_IDENTITY_CHARS)
    if long:
        raise Refused(400, long)
    if not v.isprintable():
        raise Refused(400, f"{name} {v!r} holds a character that does not print (a "
                           f"control or format character, or a space other than U+0020): "
                           f"it would read as another certificate's {name} and register "
                           f"one certificate twice")
    return v


def region(value: Optional[str], name: str) -> str:
    """A grid region as the matcher reads it (`_region`), refused past MAX_REGION_CHARS,
    and when blank: a certificate or link whose region is unknown can be shown neither
    deliverable nor undeliverable."""
    r = _region(value)
    if not r:
        raise Refused(400, f"{name} must not be blank: the hourly report reads every "
                           f"certificate, rate and link by its region, and a certificate "
                           f"whose region is unknown can be shown neither deliverable nor "
                           f"undeliverable")
    long = too_long(name, r, MAX_REGION_CHARS, " in upper case, as it is stored")
    if long:
        raise Refused(400, long)
    return r


def period_hours(period: ReportingPeriod) -> Optional[tuple]:
    """[start, end) of a reporting period in UTC hours, as the hourly report scopes it
    (hourly_scope2.match): from start_date to the end of the INCLUSIVE end_date. None
    when either date is missing or unreadable."""
    start, end_day = _parse_hour(period.start_date), _parse_hour(period.end_date)
    if start is None or end_day is None:
        return None
    return start, end_day + timedelta(days=1)


def refused_by(exc: IntegrityError, names: tuple, sqlite_said: tuple) -> bool:
    """Whether the database refused a write by one of the unique keys `names`, and
    nothing else (a foreign key, a CHECK, another key). PostgreSQL names the key that
    refused; SQLite names a table constraint's columns, and an index on an expression."""
    said = str(getattr(exc, "orig", exc))
    return any(f'"{n}"' in said for n in names) or said.strip() in sqlite_said


_CERTIFICATE_KEYS = ("uq_gc_issuer_ref", "uq_gc_issuer_lower_ref")
_SQLITE_CERTIFICATE_KEYS = (
    "UNIQUE constraint failed: granular_certificates.issuer, "
    "granular_certificates.certificate_ref",
    "UNIQUE constraint failed: index 'uq_gc_issuer_lower_ref'")
_LINK_KEYS = ("uq_deliverability_pair",)
_SQLITE_LINK_KEYS = (
    "UNIQUE constraint failed: deliverability_links.organisation_id, "
    "deliverability_links.from_region, deliverability_links.to_region",)
INTENSITY_KEYS = ("uq_hourly_intensity_region_hour_source",)
SQLITE_INTENSITY_KEYS = (
    "UNIQUE constraint failed: hourly_grid_intensities.grid_region, "
    "hourly_grid_intensities.hour_start, hourly_grid_intensities.source, "
    "hourly_grid_intensities.version",)


# --- registering a certificate --------------------------------------------------------

def registered(db: Session, issuer: str, ref: str) -> Optional[GranularCertificate]:
    """The certificate stored under this identity, in any organisation: the issuer
    compared by the database's lower(), as its unique index compares it."""
    return db.query(GranularCertificate).filter(
        func.lower(GranularCertificate.issuer) == func.lower(issuer),
        GranularCertificate.certificate_ref == ref).order_by(GranularCertificate.id).first()


def _already(db: Session, held: GranularCertificate, organisation_id: int, issuer: str,
             ref: str, meanwhile: bool) -> Refused:
    when = (" by another request while this one ran, and the database refuses a second"
            if meanwhile else "")
    if held.organisation_id == organisation_id:
        void = void_retirement(db, held)
        then = (f"To correct it, withdraw it (POST /hourly/certificates/{held.id}/withdraw) "
                f"and register it again" if held.retired_for_period_id is None or void else
                f"It is retired against period {held.retired_for_period_id}: a claim made, "
                f"which stays as it was registered")
        if void:
            then += (f": its retirement against period {held.retired_for_period_id} counts "
                     f"in no period's report ({void})")
        return Refused(409, (
            f"certificate {issuer}/{ref} is already registered{when} (id {held.id}, "
            f"stored as {held.issuer}/{held.certificate_ref}): one certificate is counted "
            f"once. Both are compared without surrounding spaces and however their accents "
            f"are encoded (Unicode NFC), the issuer without case too. {then}"))
    return Refused(409, (
        f"certificate {issuer}/{ref} is already registered{when}, by another "
        f"organisation: one certificate is counted once, by the one organisation that "
        f"holds it"))


def register(db: Session, organisation_id: int, *, issuer: str, certificate_ref: str,
             production_start: str, production_end: str, kwh: float, grid_region: str,
             technology: Optional[str], production_device_id: Optional[str],
             kg_co2e_per_kwh: float, now: str) -> GranularCertificate:
    """Store a certificate, or raise Refused naming what the report could not use."""
    issuer = identity_part(issuer, "issuer")
    ref = identity_part(certificate_ref, "certificate_ref")
    grid_region = region(grid_region, "grid_region")
    if not math.isfinite(kwh) or kwh <= 0:
        raise Refused(400, "kwh must be a positive finite number")
    why = intensity_refusal("kg_co2e_per_kwh", kg_co2e_per_kwh)
    if why:
        raise Refused(400, why)
    s, e = _parse_hour(production_start), _parse_hour(production_end)
    if s is None or e is None:
        raise Refused(400, "production_start/end must be ISO-8601 datetimes")
    if e <= s:
        raise Refused(400, "production_end must be after production_start")
    hours = (e - s).total_seconds() / 3600
    if hours > MAX_CERTIFICATE_WINDOW_HOURS:
        raise Refused(422, (
            f"the production window is {hours:g} hours; an hourly certificate's is at most "
            f"{MAX_CERTIFICATE_WINDOW_HOURS}. The hourly report matches certificates hour "
            f"by hour, and spreads a longer window evenly over its hours, which says "
            f"nothing of when the energy was made. To claim it, "
            f"{ANNUAL_CERTIFICATE_REMEDY}"))
    if kwh > certificate_kwh_ceiling(hours):
        raise Refused(400, (
            f"kwh must be at most {certificate_kwh_ceiling(hours):,.0f} for a {hours:g}-hour "
            f"window: the output of the largest power station there is over the window"))
    held = registered(db, issuer, ref)
    if held is not None:
        raise _already(db, held, organisation_id, issuer, ref, meanwhile=False)
    c = GranularCertificate(
        organisation_id=organisation_id, issuer=issuer, certificate_ref=ref,
        production_start=s.strftime(_STAMP), production_end=e.strftime(_STAMP), kwh=kwh,
        technology=technology, grid_region=grid_region,
        production_device_id=production_device_id, kg_co2e_per_kwh=kg_co2e_per_kwh,
        created_at=now)
    db.add(c)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if not refused_by(exc, _CERTIFICATE_KEYS, _SQLITE_CERTIFICATE_KEYS):
            raise
        held = registered(db, issuer, ref)
        if held is None:
            raise Refused(409, (
                f"the database refused certificate {issuer}/{ref}: another request "
                f"registered it while this one ran, and that registration has been "
                f"withdrawn since. Nothing was registered: repeat the registration if it "
                f"still applies")) from None
        raise _already(db, held, organisation_id, issuer, ref, meanwhile=True) from None
    db.refresh(c)
    return c


# --- retiring a certificate -----------------------------------------------------------

def own_certificate(db: Session, organisation_id: int,
                    certificate_id: int) -> GranularCertificate:
    """This organisation's certificate, or 404: another organisation's id is the same
    404 as an id that does not exist."""
    c = db.query(GranularCertificate).filter(
        GranularCertificate.id == certificate_id,
        GranularCertificate.organisation_id == organisation_id).first()
    if c is None:
        raise Refused(404, "certificate not found for this organisation")
    return c


def _own_period(db: Session, organisation_id: int,
                period_id: int) -> Optional[ReportingPeriod]:
    return db.query(ReportingPeriod).filter(
        ReportingPeriod.id == period_id,
        ReportingPeriod.organisation_id == organisation_id).first()


def _counts_nowhere(c: GranularCertificate, p: Optional[ReportingPeriod]) -> Optional[tuple]:
    """(kind, why) when certificate `c`, retired against period `p`, would count in no
    period's report; None when its production overlaps p's hours. The report counts a
    retired certificate only in its period's hours, and none whose window it cannot read
    (hourly_inputs: either end unreadable, or the end not after the start). The one rule
    retire, withdraw and a duplicate's 409 apply. A period's dates and a certificate's
    window are never edited, so once true it stays true."""
    if p is None:
        return "missing", "the period is not this organisation's"
    hours = period_hours(p)
    if hours is None:
        return "undated", (f"reporting period {p.id} has no usable start_date and end_date "
                           f"({p.start_date!r} to {p.end_date!r})")
    made_from, made_to = _parse_hour(c.production_start), _parse_hour(c.production_end)
    if made_from is None or made_to is None or made_to <= made_from:
        return "unreadable", (f"its production window cannot be read "
                              f"({c.production_start!r} to {c.production_end!r})")
    start, end = hours
    if not max(made_from, start) < min(made_to, end):
        return "outside", (f"it was produced from {c.production_start} to "
                           f"{c.production_end} (UTC), outside reporting period {p.id} "
                           f"({p.start_date} to {p.end_date})")
    return None


def void_retirement(db: Session, c: GranularCertificate) -> Optional[str]:
    """Why `c`'s retirement counts in no period's report, or None: unretired, or retired
    against a period it counts in. Such a retirement is no claim made."""
    if c.retired_for_period_id is None:
        return None
    void = _counts_nowhere(c, _own_period(db, c.organisation_id, c.retired_for_period_id))
    return void and void[1]


_WONT_COUNT = {
    "undated": ("a certificate is retired against the period its production falls in, and "
                "an undated period has no hours. Retire it against a dated period (POST "
                "/reporting_periods with start_date and end_date)"),
    "unreadable": ("the hourly report places it in no hour, so retired it would count in no "
                   "period. Withdraw it (POST /hourly/certificates/{id}/withdraw) and "
                   "register it again with its window"),
    "outside": ("retired against it, it would count in no period's report, its own "
                "period's included. Retire it against the period its production falls in"),
}


def _retired_elsewhere(period_id: int, meanwhile: bool) -> Refused:
    return Refused(409, (
        f"certificate already retired against period {period_id}"
        f"{' (by another request, while this one ran)' if meanwhile else ''}; retiring it "
        f"again would be the double count this guard prevents"))


def _retired_for_nothing(c: GranularCertificate, why: str) -> Refused:
    return Refused(409, (
        f"certificate {c.issuer}/{c.certificate_ref} is already retired against period "
        f"{c.retired_for_period_id}, and that retirement counts in no period's report: "
        f"{why}. A retirement that counts nowhere is no claim made, so the certificate may "
        f"be withdrawn: withdraw it (POST /hourly/certificates/{c.id}/withdraw, with a "
        f"reason in the JSON body), register it again (POST /hourly/certificates), its "
        f"window corrected if that was what was wrong, and retire it against the period "
        f"its production falls in"))


def retire(db: Session, organisation_id: int, certificate_id: int, period_id: int, *,
           now: str) -> dict:
    """Retire a certificate against ONE period it belongs to; again against the same
    period is the same answer."""
    c = own_certificate(db, organisation_id, certificate_id)
    p = _own_period(db, organisation_id, period_id)
    if p is None:
        raise Refused(404, "reporting period not found for this organisation")
    if c.retired_for_period_id is not None:
        void = void_retirement(db, c)
        if void:
            raise _retired_for_nothing(c, void)
        if c.retired_for_period_id != period_id:
            raise _retired_elsewhere(c.retired_for_period_id, meanwhile=False)
    misfit = _counts_nowhere(c, p)
    if misfit is not None:
        kind, why = misfit
        raise Refused(409, (f"certificate {c.issuer}/{c.certificate_ref} cannot be "
                            f"retired against reporting period {period_id}: {why}: "
                            + _WONT_COUNT[kind].format(id=c.id)))
    done = db.query(GranularCertificate).filter(
        GranularCertificate.id == c.id,
        GranularCertificate.organisation_id == organisation_id,
        or_(GranularCertificate.retired_for_period_id.is_(None),
            GranularCertificate.retired_for_period_id == period_id),
    ).update({GranularCertificate.retired_for_period_id: period_id,
              GranularCertificate.retired_at: func.coalesce(GranularCertificate.retired_at,
                                                            now)},
             synchronize_session=False)
    if done != 1:
        db.rollback()
        now_held = db.query(GranularCertificate).filter(
            GranularCertificate.id == certificate_id,
            GranularCertificate.organisation_id == organisation_id).first()
        if now_held is None:
            raise Refused(404, "certificate not found for this organisation")
        raise _retired_elsewhere(now_held.retired_for_period_id, meanwhile=True)
    db.commit()
    db.refresh(c)
    return {"id": c.id, "retired_for_period_id": c.retired_for_period_id,
            "retired_at": c.retired_at}


# --- withdrawing a certificate --------------------------------------------------------

def valid_reason(reason: Optional[str]) -> str:
    why = (reason or "").strip()
    if not why:
        raise Refused(400, (
            "reason is required, in the JSON body: say why the certificate was registered "
            "in error. The withdrawal is kept, with who made it and why "
            "(GET /hourly/certificate_withdrawals)"))
    if len(why) > MAX_REASON_CHARS or any(ord(ch) < 32 and ch not in "\t\n\r" for ch in why):
        raise Refused(400, f"reason must be at most {MAX_REASON_CHARS} characters with no "
                           f"control characters")
    return why


def withdraw(db: Session, organisation_id: int, certificate_id: int, *,
             reason: Optional[str], actor: str, actor_user_id: Optional[int],
             now: str) -> dict:
    """Withdraw a certificate registered in error, unretired or retired for nothing:
    delete its row and keep the record of what it was, in one transaction."""
    why = valid_reason(reason)
    c = own_certificate(db, organisation_id, certificate_id)
    held_for = c.retired_for_period_id
    void = void_retirement(db, c)
    if held_for is not None and not void:
        raise _retired_not_withdrawn(held_for)
    record = GranularCertificateWithdrawal(
        organisation_id=organisation_id, certificate_id=c.id, issuer=c.issuer,
        certificate_ref=c.certificate_ref, production_start=c.production_start,
        production_end=c.production_end, kwh=c.kwh, technology=c.technology,
        grid_region=c.grid_region, production_device_id=c.production_device_id,
        kg_co2e_per_kwh=c.kg_co2e_per_kwh, registered_at=c.created_at,
        retired_for_period_id=held_for, retired_at=c.retired_at, reason=why,
        actor=actor, actor_user_id=actor_user_id, withdrawn_at=now)
    # Unretired, it is deleted only while still unretired: a retirement made meanwhile
    # stops it. Retired for nothing, it is deleted only while retired against that same
    # period, which no request can change (retire matches only NULL or the same period).
    gone = db.query(GranularCertificate).filter(
        GranularCertificate.id == c.id,
        GranularCertificate.organisation_id == organisation_id,
        GranularCertificate.retired_for_period_id.is_(None) if held_for is None
        else GranularCertificate.retired_for_period_id == held_for,
    ).delete(synchronize_session=False)
    if gone != 1:
        db.rollback()
        now_held = db.query(GranularCertificate).filter(
            GranularCertificate.id == certificate_id,
            GranularCertificate.organisation_id == organisation_id).first()
        if now_held is None:
            raise Refused(404, "certificate not found for this organisation")
        raise _retired_not_withdrawn(now_held.retired_for_period_id, meanwhile=True)
    db.expunge(c)
    db.add(record)
    db.commit()
    db.refresh(record)
    log.info("hourly certificate withdrawn", extra={"fields": {
        "organisation_id": organisation_id, "certificate_id": certificate_id,
        "withdrawal_id": record.id, "actor": actor, "retired_for_period_id": held_for}})
    voided = (f" Its retirement against period {held_for} counted in no period's report "
              f"({void}), and is kept in the record." if void else "")
    return {"id": certificate_id, "issuer": record.issuer,
            "certificate_ref": record.certificate_ref, "withdrawn_at": record.withdrawn_at,
            "withdrawal_id": record.id,
            "note": ("Withdrawn: the certificate is in no report, and its issuer and "
                     "reference may be registered again (POST /hourly/certificates)."
                     f"{voided} What it was, who withdrew it and why are kept (GET "
                     "/hourly/certificate_withdrawals).")}


def _retired_not_withdrawn(period_id: int, meanwhile: bool = False) -> Refused:
    return Refused(409, (
        f"certificate is retired against period {period_id}"
        f"{' (by another request, while this one ran)' if meanwhile else ''}: a retired "
        f"certificate is a claim already made in that period's report, and is not "
        f"withdrawn. Nothing was changed"))


# --- deliverability links -------------------------------------------------------------

def _declared(db: Session, organisation_id: int, from_region: str,
              to_region: str) -> Optional[DeliverabilityLink]:
    return db.query(DeliverabilityLink).filter(
        DeliverabilityLink.organisation_id == organisation_id,
        DeliverabilityLink.from_region == from_region,
        DeliverabilityLink.to_region == to_region).order_by(DeliverabilityLink.id).first()


def _link_declared(link: DeliverabilityLink, meanwhile: bool) -> Refused:
    return Refused(409, (
        f"a deliverability link from {link.from_region} to {link.to_region} is already "
        f"declared{' by another request, while this one ran' if meanwhile else ''} "
        f"(id {link.id}, basis {link.basis!r}): one pair of regions is one link"))


def declare_link(db: Session, organisation_id: int, *, from_region: str, to_region: str,
                 basis: str, rationale: Optional[str], now: str) -> DeliverabilityLink:
    """Store a declared link, or raise Refused."""
    from_region = region(from_region, "from_region")
    to_region = region(to_region, "to_region")
    if from_region == to_region:
        raise Refused(400, "same-region supply is deliverable implicitly; no link needed")
    held = _declared(db, organisation_id, from_region, to_region)
    if held is not None:
        raise _link_declared(held, meanwhile=False)
    link = DeliverabilityLink(organisation_id=organisation_id, from_region=from_region,
                              to_region=to_region, basis=basis, rationale=rationale,
                              created_at=now)
    db.add(link)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if not refused_by(exc, _LINK_KEYS, _SQLITE_LINK_KEYS):
            raise
        held = _declared(db, organisation_id, from_region, to_region)
        if held is None:
            raise                       # refused by a pair that is gone: never guessed
        raise _link_declared(held, meanwhile=True) from None
    db.refresh(link)
    return link

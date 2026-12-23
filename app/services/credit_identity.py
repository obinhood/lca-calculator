"""When two carbon credits, or two removal records, are ONE.

Three places need each answer and must not drift apart: the write path, which refuses a
second copy with 409 (POST /credits, POST /removals); the removals gate, which refuses
the same tonne claimed as an inventory removal and as a credit (services/removals.py R4);
and the migration that keyed the rows already stored (6a0c3e1d9b42), which replicates
this module PINNED to the versions below, as a migration must keep doing what it did.

A REGISTRY SERIAL is one credit however it is typed. `identity_key` compares it as
Unicode NFKC, case-folded and stripped: 'puro', 'Puro' and ' PURO ' are one registry,
and 'PURO-2025-000001 ' the serial 'PURO-2025-000001'. What draws nothing is dropped,
the format characters (category Cf: zero-width space, soft hyphen, byte-order mark, word
joiner), as Unicode's own NFKC_Casefold mapping drops them; and a run of whitespace is
one space, as the SPA's HTML draws it: two serials that look alike are one. The global
unique key on carbon_credits compared the raw strings, so one credit could be registered,
held and retired two or three times, by one organisation or by two. Each credit stores
its key (`registry_key`, `serial_key`), kept by the model whenever its registry or serial
is set, and the unique index is on the keys. The text as entered is kept beside them, for
display. Registry ALIASES ('gold_standard' and 'Gold Standard') are not folded: they
differ by more than case and whitespace, and 'ver ra' is not 'verra'.

A SUBMISSION is identified by its fields, so a replayed POST (a client retry) is refused
instead of storing a second record that every figure counts. Following the market
instrument's identity (services/instruments.py), free text is NOT part of it: a retry
that corrects a typo in `monitoring_method` or `reversal_accounting` is the same removal,
and the safe direction of error is refusing a genuine second record, which the 409 says
how to record, rather than accepting a duplicate. A credit WITH a serial is identified by
its serial alone, so it carries no submission hash.
"""
import hashlib
import json
import re
import unicodedata
from datetime import date
from typing import Optional

#: Bumped if a hashed field set changes. A row carries the hash its version produced, so
#: a bump must come with a migration that re-hashes, never a silent re-interpretation.
CREDIT_IDENTITY_VERSION = "cc-v1"
REMOVAL_IDENTITY_VERSION = "rr-v1"

# The removal fields that identify one submission, in hashing order. Every field
# POST /removals takes, except the two prose fields below.
REMOVAL_IDENTITY_FIELDS = (
    "reporting_period_id", "entity_id", "record_kind", "reverses_record_id",
    "removal_category", "method", "scope", "quantity_tco2e", "quantification_method",
    "storage_medium", "expected_durability_years", "monitoring_period_years",
    "attribute_retained", "credit_registry", "credit_serial_if_sold", "uncertainty_pct",
    "buffer_pct", "vintage_year", "as_of_date")
REMOVAL_PROSE_FIELDS = ("monitoring_method", "reversal_accounting")

# Codes compared as identity keys (case and surrounding whitespace do not make another
# record); numbers as their float repr (5 and 5.0 are one quantity); the day as a day.
_KEYED = frozenset(("method", "storage_medium", "credit_registry",
                    "credit_serial_if_sold"))
_FLOATS = frozenset(("quantity_tco2e", "uncertainty_pct", "buffer_pct"))
_WHITESPACE = re.compile(r"\s+")


def identity_key(value) -> Optional[str]:
    """A registry, serial or code as identity compares it: NFKC, case-folded, format
    characters dropped, each run of whitespace one space, stripped. None and blank (an
    invisible character alone included) are None: no serial is not the empty serial."""
    if value is None:
        return None
    text = unicodedata.normalize(
        "NFKC", unicodedata.normalize("NFKC", str(value)).casefold())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    key = _WHITESPACE.sub(" ", text).strip()
    return key or None


def recorded_as_sold(attribute_retained, credit_serial_if_sold) -> bool:
    """Whether a removal was transferred as a credit: it says so (attribute_retained is
    false), or it records the credit serial it was sold under. `attribute_retained`
    defaults to true, so a stored true is no evidence the tonne was kept; a serial it was
    sold under is evidence it was sold. A blank serial records nothing."""
    return attribute_retained is False or identity_key(credit_serial_if_sold) is not None


def held_credit(held: dict, registry, serial) -> Optional[int]:
    """The id of the credit in `held` ({(registry_key, serial_key): credit id}) that a
    removal's (credit_registry, credit_serial_if_sold) names, or None. A serial given with
    no registry matches it in any registry held: failing closed."""
    ser = identity_key(serial)
    if ser is None:
        return None
    reg = identity_key(registry)
    if reg is not None:
        return held.get((reg, ser))
    return min((i for (r, s), i in held.items() if s == ser), default=None)


def _number(value):
    return None if value is None else repr(float(value))


def _flag(value):
    return None if value is None else bool(value)


def _day(value):
    """One day, whatever ISO spelling a row written before POST /removals normalised it
    holds ('20250615' and '2025-06-15' are one day); anything unreadable as itself."""
    if value is None:
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return text or None


def _digest(parts) -> str:
    blob = json.dumps(parts, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def credit_submission_hash(organisation_id: int, *, registry, project_id, vintage_year,
                           quantity_tco2e, credit_type, ccp_approved,
                           vcmi_claim) -> str:
    """The identity of a credit submitted with NO serial: every field it was sent with."""
    return _digest([CREDIT_IDENTITY_VERSION, organisation_id, identity_key(registry),
                    identity_key(project_id), vintage_year, _number(quantity_tco2e),
                    credit_type, _flag(ccp_approved), identity_key(vcmi_claim)])


def credit_hash_of(credit) -> Optional[str]:
    """A stored credit's submission hash, or None when it has a serial (its identity)."""
    if identity_key(credit.serial_number) is not None:
        return None
    return credit_submission_hash(
        credit.organisation_id, registry=credit.registry, project_id=credit.project_id,
        vintage_year=credit.vintage_year, quantity_tco2e=credit.quantity_tco2e,
        credit_type=credit.credit_type, ccp_approved=credit.ccp_approved,
        vcmi_claim=credit.vcmi_claim)


def removal_submission_hash(organisation_id: int, fields: dict) -> str:
    """The identity of one removal submission over REMOVAL_IDENTITY_FIELDS."""
    parts = [REMOVAL_IDENTITY_VERSION, organisation_id]
    for name in REMOVAL_IDENTITY_FIELDS:
        v = fields.get(name)
        if name in _KEYED:
            v = identity_key(v)
        elif name in _FLOATS:
            v = _number(v)
        elif name == "attribute_retained":
            v = _flag(v)
        elif name == "as_of_date":
            v = _day(v)
        parts.append(v)
    return _digest(parts)


def removal_hash_of(record) -> str:
    """A stored removal record's submission hash, computed as its POST would have."""
    return removal_submission_hash(
        record.organisation_id, {n: getattr(record, n) for n in REMOVAL_IDENTITY_FIELDS})

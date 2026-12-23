"""Importing and holding PACT ProductFootprints.

The validator in ``services/pact.py`` decides whether a document conforms; this
decides what happens to it. Two rules govern that, and both follow from the fact
that a supplier's PCF is somebody else's assertion which we will later put inside
our own inventory:

1. AN INVALID DOCUMENT IS NEVER STORED AS THOUGH IT PASSED. Import refuses and
   returns the errors. There is no "store it and flag it" path, because a stored
   footprint is exactly the thing that later becomes a primary-data factor — and a
   flag is not a barrier once the row exists.

2. VERSIONING IS IMMUTABLE, AS v3 REQUIRES. A corrected PCF arrives as a NEW id
   listing the old one in `precedingPfIds`. Importing it deprecates the superseded
   row rather than overwriting it, so a filed run that used the old figure can
   still show what it used. Re-importing the SAME id is idempotent, not an update:
   v3 removed in-place edits entirely, so a same-id document whose content differs
   is a protocol violation and is refused with both hashes.
"""
import hashlib
import json
import math
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from ..models import ProductFootprint
from .pact import kg_co2e_per_declared_unit, parse_document, summarise, validate
from .pact_import_answer import incomplete, report_pass, report_released


def _canonical_hash(doc: dict) -> str:
    """Content hash of a document, independent of key order and whitespace."""
    return hashlib.sha256(
        json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _row_document(row: ProductFootprint) -> dict:
    try:
        return json.loads(row.document)
    except (ValueError, TypeError):
        return {}


def _norm(pf_id) -> str:
    """A footprint id as compared: RFC 4122 UUIDs are case-insensitive on input."""
    return str(pf_id).strip().lower()


def _ids_of(text) -> set:
    try:
        vals = json.loads(text or "[]")
    except (ValueError, TypeError):
        return set()
    return {str(v).strip().lower() for v in vals if str(v).strip()} \
        if isinstance(vals, list) else set()


# Supersession never crosses a source. A PUBLISHED footprint is this tenant's own
# disclosure, and only another of its own replaces it; a RECEIVED one is replaced only by
# another RECEIVED one. Without the split, a document imported as received — a supplier's,
# which may name any id — could withdraw the tenant's own published footprints.
#
# Received-to-received is matched on the id ALONE, as v3 matches it. Received footprints
# arrive only through this tenant's own import, so there is no authenticated supplier to
# compare, and `companyIds` are self-asserted: requiring them to overlap protected nothing
# (a forger lists the victim's ids too) and let a genuine correction that re-keys its
# company — a custom code replaced by an LEI — leave the withdrawn figure Active and
# materialisable. A non-overlap is reported instead (`_company_warning`), never skipped.

def _company_warning(new: ProductFootprint, old: ProductFootprint) -> Optional[dict]:
    """A received footprint superseding one whose `companyIds` share nothing with its own."""
    if new.direction != "received" or _ids_of(new.company_ids) & _ids_of(old.company_ids):
        return None
    return {"field": "precedingPfIds", "severity": "warning",
            "message": (f"received footprint {new.pf_id} ({new.company_name}) supersedes "
                        f"{old.pf_id} ({old.company_name}), and their companyIds do not "
                        f"overlap. {old.pf_id} is deprecated all the same — a received "
                        f"footprint's issuer cannot be authenticated here, so the id is "
                        f"what supersedes. Check that one company issued both.")}


def _supersede(db: Session, organisation_id: int, row: ProductFootprint) -> dict:
    """Both directions of supersession for `row`, over what is visible NOW: deprecate what
    it names in `precedingPfIds`, and deprecate it if anything held names it. Same source
    only; ids case-insensitive (RFC 4122). Idempotent. Does NOT commit.

    The superseded rows are KEPT — a filed run that used the old figure must still be
    able to show what it used. The reverse question exists for an out-of-order import —
    the correction arriving before the document it corrects, which is exactly what a
    backfill or a replayed feed does — which otherwise left the superseded footprint
    Active and materialisable as a best-pedigree supplier_specific factor.
    """
    out = {"deprecated": [], "superseded_by": [], "warnings": [], "changed": False}
    me = _norm(row.pf_id)
    try:
        named = json.loads(row.preceding_pf_ids or "[]")
    except (ValueError, TypeError):
        named = []
    wanted = list(dict.fromkeys(_norm(p) for p in named if str(p).strip()
                                and _norm(p) != me)) if isinstance(named, list) else []
    same = (ProductFootprint.organisation_id == organisation_id,
            ProductFootprint.id != row.id,
            ProductFootprint.direction == row.direction)
    if wanted:
        found = {}
        for r in db.query(ProductFootprint).filter(
                *same, func.lower(ProductFootprint.pf_id).in_(wanted)).order_by(
                ProductFootprint.id).all():
            found.setdefault(_norm(r.pf_id), r)
        for key in wanted:
            old = found.get(key)
            if old is None:
                continue
            w = _company_warning(row, old)
            if w:
                out["warnings"].append(w)
            if old.status != "Deprecated":
                old.status = "Deprecated"
                out["deprecated"].append(old.pf_id)
                out["changed"] = True
    # The reverse: anything of the same source naming this one. Narrowed in SQL on the
    # stored `preceding_pf_ids` text (a LIKE can only over-match), confirmed exactly here.
    for r in db.query(ProductFootprint).filter(
            *same, func.lower(ProductFootprint.preceding_pf_ids).like(f"%{me}%")).order_by(
            ProductFootprint.id).all():
        if me in _ids_of(r.preceding_pf_ids):
            out["superseded_by"].append(r.pf_id)
            w = _company_warning(r, row)
            if w:
                out["warnings"].append(w)
    if out["superseded_by"] and row.status != "Deprecated":
        row.status = "Deprecated"
        out["changed"] = True
    return out


def _after_commit(db: Session, organisation_id: int, row_id: int, *, notify: bool,
                  source: Optional[str]) -> dict:
    """The import's SECOND pass, after its commit: supersession in both directions, the
    release of bindings resting on a footprint now withdrawn, then the look for partners
    to notify, each over what is committed NOW.

    The release (`pact_withdrawal.release_withdrawn_bindings`) covers the whole tenant, so it
    also catches a binding that committed after an earlier import's own look; every run
    releases again before it computes and looks once more as it commits
    (`pact_withdrawal.compute_current`), which is the guarantee.

    Two imports of one chain can commit concurrently, each having looked before the other
    committed — N2 found no N1 to deprecate, N1 found no N2 naming it — and both rows were
    left Active. Each import now commits, then looks again; whichever commits second sees
    the first (PostgreSQL READ COMMITTED; SQLite serialises writers anyway). The
    deprecation commits BEFORE the look for holders, so a reader that saw the old row
    Active has its hand-over committed by then (services/pact_holdings.py, "WHY TWO
    LOOKS"). On a database error nothing is raised — the footprint is already stored — and
    `failed` says so; the caller answers non-2xx, and an identical re-import runs this
    again. Each figure is then what its step COMMITTED, or None when the step never did:
    `deprecated` and `superseded_by` until supersession has, `released` until the release
    has, `queued` until the notices have (0 when there is nobody to notify). An empty list
    or a 0 would say there was nothing to do, which nobody looked to see; and a step that
    committed before a later one failed did what it did (pact_import_answer).
    """
    from . import pact_holdings as _H
    from .pact_withdrawal import release_withdrawn_bindings
    res = {"deprecated": None, "superseded_by": None, "warnings": [], "changed": False,
           "released": None, "queued": None if notify else 0, "failed": None}
    try:
        row = db.get(ProductFootprint, row_id)
        step = _supersede(db, organisation_id, row)
        if step["changed"]:
            db.commit()
        res.update(step)
        found = release_withdrawn_bindings(db, organisation_id)
        if found:
            db.commit()
        res["released"] = found
        if notify:
            queued = _H.notify_lineage(db, organisation_id=organisation_id,
                                       pf_id=row.pf_id, source=source)
            if queued:
                db.commit()
            res["queued"] = queued
    except SQLAlchemyError as exc:
        try:
            db.rollback()
        except SQLAlchemyError:
            pass
        res["failed"] = type(exc).__name__
    return res


def _republished(db: Session, organisation_id: int, doc: dict, verdict: dict) -> dict:
    """`verdict`, or a passing one when the only errors are those a NEW publication earns
    (a JSON-number quantity) and `doc` is byte-identical to a footprint already held as
    published. That one was stored before the refusal; re-importing it publishes nothing
    new (/3 serves the held row, each number as its decimal string), and it is the retry
    of the post-commit pass a 503 documents. Refused, the retry was lost. Each error is
    kept as a warning, so the answer still names the field."""
    held = db.query(ProductFootprint).filter(
        ProductFootprint.organisation_id == organisation_id,
        ProductFootprint.direction == "published",
        func.lower(ProductFootprint.pf_id) == _norm(doc.get("id"))).first()
    if held is None or _canonical_hash(_row_document(held)) != _canonical_hash(doc) or (
            not validate(doc, direction="received")["valid"]):
        return verdict
    kept = [{**e, "severity": "warning",
             "message": "This document is already held, byte-identical, as published "
                        "before such a document was refused, so re-importing it publishes "
                        "nothing new and it is not refused for this. A new footprint is: "
                        + e["message"]} for e in verdict["errors"]]
    return {**verdict, "valid": True, "errors": [], "warnings": verdict["warnings"] + kept}


def _merge(*lists) -> list:
    out = []
    for lst in lists:
        for x in lst:
            if x not in out:
                out.append(x)
    return out


def import_footprint(db: Session, organisation_id: int, raw, *,
                     direction: str = "received",
                     source_url: Optional[str] = None,
                     now: Optional[str] = None,
                     event_source: Optional[str] = None) -> dict:
    """Validate and store one ProductFootprint document.

    Returns ``{stored, pf_id, id, warnings, errors, deprecated, reason}``.
    ``stored`` is False for every refusal, and the reason says which.
    ``event_source`` is the CloudEvents `source` of any PublishedEvent this queues.
    """
    from .calc import _utcnow_iso
    now = now or _utcnow_iso()

    if direction not in ("received", "published"):
        return {"stored": False, "errors": [], "warnings": [],
                "reason": "direction must be 'received' or 'published'"}

    doc, parse_error = parse_document(raw)
    if parse_error:
        return {"stored": False, "errors": [{"field": None, "severity": "error",
                                             "message": parse_error}],
                "warnings": [], "reason": parse_error}

    verdict = validate(doc, direction=direction)
    if not verdict["valid"] and direction == "published":
        verdict = _republished(db, organisation_id, doc, verdict)
    if not verdict["valid"]:
        return {"stored": False, "pf_id": doc.get("id"),
                "errors": verdict["errors"], "warnings": verdict["warnings"],
                "reason": f"{len(verdict['errors'])} validation error(s); a "
                          f"non-conforming footprint is not stored, because a stored "
                          f"footprint is what later becomes a primary-data factor"}

    s = summarise(doc)
    incoming_hash = _canonical_hash(doc)

    def _held():
        return db.query(ProductFootprint).filter(
            ProductFootprint.organisation_id == organisation_id,
            func.lower(ProductFootprint.pf_id) == _norm(s["pf_id"])).first()

    def _answer_held(existing):
        if _canonical_hash(_row_document(existing)) == incoming_hash:
            # Nothing to store, but the post-commit pass runs again — supersession both
            # ways, then the look for partners to notify. It is idempotent, and it is the
            # retry when an earlier pass failed or raced.
            again = _after_commit(
                db, organisation_id, existing.id, source=event_source,
                notify=existing.direction == "published" and bool(s["preceding_pf_ids"]))
            out = {"stored": False, "idempotent": True, "id": existing.id,
                   "pf_id": existing.pf_id, "errors": [],
                   "warnings": _merge(verdict["warnings"], again["warnings"]),
                   "reason": "already held, byte-identical content — nothing to do"}
            report_pass(out, again)
            report_released(out, again["released"])
            return incomplete(out, again["failed"]) if again["failed"] else out
        return {
            "stored": False, "id": existing.id, "pf_id": existing.pf_id,
            "errors": [{"field": "id", "severity": "error",
                        "message": "a footprint with this id is already held and the "
                                   "content differs. v3 removed in-place updates: a "
                                   "correction must arrive as a NEW id listing this one "
                                   "in precedingPfIds."}],
            "warnings": verdict["warnings"],
            "held_content_hash": _canonical_hash(_row_document(existing)),
            "incoming_content_hash": incoming_hash,
            "reason": "same id, different content — a protocol violation under v3"}

    existing = _held()
    if existing is not None:
        return _answer_held(existing)

    row = ProductFootprint(
        organisation_id=organisation_id, direction=direction,
        pf_id=s["pf_id"], spec_version=s["spec_version"], status=s["status"],
        created=s["created"],
        preceding_pf_ids=json.dumps(s["preceding_pf_ids"]),
        company_name=s["company_name"], company_ids=json.dumps(s["company_ids"]),
        product_name=s["product_name"], product_description=s["product_description"],
        product_ids=json.dumps(s["product_ids"]),
        declared_unit=s["declared_unit"], declared_unit_amount=s["declared_unit_amount"],
        kg_co2e_per_unit_excl_biogenic=kg_co2e_per_declared_unit(s),
        kg_co2e_per_unit_incl_biogenic=kg_co2e_per_declared_unit(s, include_biogenic=True),
        reference_period_start=s["reference_period_start"],
        reference_period_end=s["reference_period_end"],
        validity_period_start=s["validity_period_start"],
        validity_period_end=s["validity_period_end"],
        primary_data_share=s["primary_data_share"],
        geography_level=s["geography_level"], geography_value=s["geography_value"],
        dqi_technological=s["dqi_technological"],
        dqi_geographical=s["dqi_geographical"],
        dqi_temporal=s["dqi_temporal"],
        # Verbatim. Re-serialised from the parsed object so the stored form is
        # canonical JSON, but no field is added, dropped or coerced.
        document=json.dumps(doc, sort_keys=True, separators=(",", ":")),
        source_url=source_url,
        validation_warnings=json.dumps(verdict["warnings"]),
        received_at=now, created_at=now)
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        # Stored by another request between the look above and this insert: the same id
        # imported twice at once, in the same letter case or another (RFC 4122; the index
        # is on lower(pf_id), uq_pf_org_lower_pfid). The database refused this one, and it
        # is answered as a re-import of what the other stored — idempotent, or 409 for
        # different content — as it would have been had it arrived second.
        db.rollback()
        existing = _held()
        if existing is None:
            raise
        return _answer_held(existing)

    # Supersession, both ways (`_supersede`), and the look for partners to notify:
    # PACT v3 sections 5.8.4 / 6.2.2 — every partner holding anything this footprint's
    # chain replaces is told the chain's current head(s), once each. Both run in THIS
    # transaction — what is visible now commits with the footprint — and again AFTER the
    # commit (`_after_commit`), for an import or a hand-over committed meanwhile.
    first = _supersede(db, organisation_id, row)
    from . import pact_holdings as _H
    notify = direction == "published" and bool(s["preceding_pf_ids"])
    published_events = _H.notify_lineage(
        db, organisation_id=organisation_id, pf_id=row.pf_id,
        source=event_source) if notify else 0

    # What the answer reports of the row, read BEFORE the commit expires it: if the
    # connection is lost after the commit, the answer still says what was stored.
    out = {"stored": True, "id": row.id, "pf_id": row.pf_id,
           "spec_version": row.spec_version,
           "kg_co2e_per_unit": row.kg_co2e_per_unit_excl_biogenic,
           "declared_unit": row.declared_unit}
    db.commit()
    again = _after_commit(db, organisation_id, out["id"], notify=notify,
                          source=event_source)
    report_pass(out, again, first=first, queued_with_import=published_events)
    out.update({
        "errors": [],
        "warnings": _merge(verdict["warnings"], first["warnings"], again["warnings"]),
        "reason": None})
    report_released(out, again["released"])
    return incomplete(out, again["failed"]) if again["failed"] else out


# The figures a row holds as floats. One a double cannot hold was stored before validate()
# refused the documents that make one, and encoding it raised for every list of the
# tenant's footprints: it is reported as null, with a warning saying why.
_FIGURES = ("declared_unit_amount", "kg_co2e_per_unit_excl_biogenic",
            "kg_co2e_per_unit_incl_biogenic", "primary_data_share", "dqi_technological",
            "dqi_geographical", "dqi_temporal")


def _figures(row: ProductFootprint) -> tuple:
    figures, unheld = {}, []
    for name in _FIGURES:
        value = getattr(row, name)
        if value is not None and not math.isfinite(value):
            unheld.append({
                "field": name, "severity": "warning",
                "message": f"{name} is stored as {value}, which no JSON number can carry: "
                           f"the footprint was imported before such documents were "
                           f"refused. It is shown as null."})
            value = None
        figures[name] = value
    return figures, unheld


def footprint_view(row: ProductFootprint, *, include_document: bool = False) -> dict:
    """One held footprint, as reported."""
    fig, unheld = _figures(row)
    out = {
        "id": row.id, "pf_id": row.pf_id, "direction": row.direction,
        "spec_version": row.spec_version, "status": row.status,
        "created": row.created,
        "preceding_pf_ids": json.loads(row.preceding_pf_ids or "[]"),
        "company_name": row.company_name,
        "company_ids": json.loads(row.company_ids or "[]"),
        "product_name": row.product_name,
        "product_description": row.product_description,
        "product_ids": json.loads(row.product_ids or "[]"),
        "declared_unit": row.declared_unit,
        "declared_unit_amount": fig["declared_unit_amount"],
        "kg_co2e_per_unit_excl_biogenic": fig["kg_co2e_per_unit_excl_biogenic"],
        "kg_co2e_per_unit_incl_biogenic": fig["kg_co2e_per_unit_incl_biogenic"],
        "reference_period": {"start": row.reference_period_start,
                             "end": row.reference_period_end},
        "validity_period": {"start": row.validity_period_start,
                            "end": row.validity_period_end},
        "primary_data_share": fig["primary_data_share"],
        "geography": {"level": row.geography_level, "value": row.geography_value},
        "dqi": {"technological": fig["dqi_technological"],
                "geographical": fig["dqi_geographical"],
                "temporal": fig["dqi_temporal"]},
        "source_url": row.source_url,
        "received_at": row.received_at,
        "validation_warnings": json.loads(row.validation_warnings or "[]") + unheld,
        "note": "kg_co2e_per_unit_* are per ONE declared unit. The document quotes "
                "the footprint against declaredUnitAmount, so it was divided at "
                "import; the undivided figure is in the document.",
    }
    if include_document:
        out["document"] = json.loads(row.document)
    return out


def list_footprints_page(db: Session, organisation_id: int, *,
                         direction: Optional[str] = None,
                         status: Optional[str] = None,
                         product_id: Optional[str] = None,
                         limit: int = 100, offset: int = 0) -> dict:
    """One window of the held footprints.

    ``product_id`` is matched against a JSON array inside the row, which SQL here cannot
    index, so that filter alone falls back to windowing in memory — the same compromise
    ``pact_host.list_footprints`` makes. Every other filter windows in the database.
    """
    from .pagination import page_of, page_of_query
    q = db.query(ProductFootprint).filter(
        ProductFootprint.organisation_id == organisation_id)
    if direction:
        q = q.filter(ProductFootprint.direction == direction)
    if status:
        q = q.filter(ProductFootprint.status == status)
    q = q.order_by(ProductFootprint.id.desc())
    if product_id:
        needle = product_id.strip().lower()
        hits = [r for r in q.all()
                if any(needle == str(x).strip().lower()
                       for x in json.loads(r.product_ids or "[]"))]
        page = page_of(hits, limit, offset)
    else:
        page = page_of_query(q, limit, offset)
    page["rows"] = [footprint_view(r) for r in page["rows"]]
    return page


def list_footprints(db: Session, organisation_id: int, *,
                    direction: Optional[str] = None,
                    status: Optional[str] = None,
                    product_id: Optional[str] = None) -> list:
    """Held footprints, newest first, filtered as asked."""
    q = db.query(ProductFootprint).filter(
        ProductFootprint.organisation_id == organisation_id)
    if direction:
        q = q.filter(ProductFootprint.direction == direction)
    if status:
        q = q.filter(ProductFootprint.status == status)
    rows = q.order_by(ProductFootprint.id.desc()).all()
    if product_id:
        needle = product_id.strip().lower()
        rows = [r for r in rows
                if any(needle == str(x).strip().lower()
                       for x in json.loads(r.product_ids or "[]"))]
    return [footprint_view(r) for r in rows]

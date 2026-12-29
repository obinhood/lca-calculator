"""Correcting a reporting entity: its ownership, control, category, days or name.

An entity's facts decide what share of its emissions every run counts, and there was no way
to change one. An associate declared at 40% that is owned at 30% stayed at 40% for ever: a
second POST /entities under the name was a 409, and one under another name left both. A fact
not asserted blocked every report with "assert the missing fact", and no call took it.

CORRECT (POST /entities/{id}/correct). Any of CORRECTABLE, with a required reason. A field
present is set, present as null is cleared (not asserted), absent is untouched, as for a
meter (hourly_meter_corrections). What the entity would become is checked by `checked`, the
one rule a declaration is checked by too, so neither call can store what the other refuses.

FILED RUNS DO NOT MOVE. A run froze every entity's facts and share (RunEntityBoundary) and
reads those. When a fact that decides the boundary changes, every report that rests on the
boundary refuses over it until it is computed again, as on any edit of the boundary
(boundary.boundary_edited_since_run): the disclosures that state it, and the claims made over
its total, neutrality, removals, SBTi and ETS MRV. ISO 14064-2 notes it and goes on, because
its two runs are scenarios kept as they were, and a run's uncertainty and lineage describe the
run itself. The answer to a correction says all of it.

WHO AND WHEN. The entity names whoever stated its ownership and control last
(`declared_actor`) and when (`declared_at`; null while neither was corrected: then it is
`created_at`), and a run freezes both as who made that judgement. A correction of LABELS alone
leaves them: fixing a misspelt name is not stating the share. Every correction is kept, append-only, with each value before and after, so the entity
as first declared can always be read back (GET /entities/{id}/history).

Both writes look before they write (is the name free, what was the value), so both take the
organisation's lock first: the second of two waits, then looks at what the first committed.

An entity that should never have been declared is withdrawn, not corrected
(services/entity_withdrawal.py). It takes no correction and no attribution from then on
(`refuse_withdrawn`, `attributable`), and a new declaration may take its name.
"""
import json
import logging
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ReportingEntity, ReportingEntityCorrection
from .boundary import ACCOUNTING_CATEGORIES, consolidation_fingerprint, live_entities
from .carbon_register import RegisterRefused, valid_reason
from .crosswalk_chain import too_long
from .tenant_ids import own_row

log = logging.getLogger("app.entities")

CORRECTABLE = ("name", "entity_ref", "accounting_category", "equity_share_pct",
               "equity_share_basis", "financial_control", "joint_financial_control",
               "operational_control", "control_rationale", "in_consolidated_accounting_group",
               "effective_from", "effective_to")
LABELS = ("name", "entity_ref")         # what it is called; the rest judges what it is
_WHO = ("declared_actor", "declared_actor_user_id", "declared_at")
WITHDRAWN = ("withdrawn_at", "withdrawn_actor", "withdrawn_actor_user_id", "withdrawn_reason")
VIEW = ("id",) + CORRECTABLE + ("created_at",) + _WHO + WITHDRAWN


def view(e: ReportingEntity) -> dict:
    return {k: getattr(e, k) for k in VIEW}


def checked(facts: dict) -> dict:
    """An entity's facts as they may be stored, or RegisterRefused(400) saying which cannot."""
    from .calc import _parse_iso_date
    if not (facts["name"] or "").strip():
        raise RegisterRefused(400, "name is required: an entity is listed and corrected by it")
    problem = too_long("name", facts["name"])
    if problem:
        raise RegisterRefused(400, problem)
    if facts["accounting_category"] not in ACCOUNTING_CATEGORIES:
        raise RegisterRefused(
            400, f"accounting_category must be one of {list(ACCOUNTING_CATEGORIES)}")
    share = facts["equity_share_pct"]
    if share is not None and not 0 <= share <= 100:        # NaN is in no range
        raise RegisterRefused(400, "equity_share_pct must be finite in [0, 100]")
    if facts["financial_control"] and facts["joint_financial_control"]:
        raise RegisterRefused(400, "an entity cannot have both sole and joint financial control")
    days = {}
    for k in ("effective_from", "effective_to"):
        days[k] = _parse_iso_date(facts[k])
        if facts[k] is not None and days[k] is None:
            raise RegisterRefused(400, f"{k} must be an ISO date")
    if all(days.values()) and days["effective_to"] < days["effective_from"]:
        raise RegisterRefused(400, (
            f"effective_to {facts['effective_to']} is before effective_from "
            f"{facts['effective_from']}: the entity would be inside the boundary on no day"))
    return {**facts, "equity_share_pct": None if share is None else float(share)}


def refuse_withdrawn(e: ReportingEntity) -> None:
    """RegisterRefused (409) for a withdrawn entity: nothing more is stated about it, and
    nothing more is attributed to it."""
    if e.withdrawn_at is not None:
        raise RegisterRefused(409, (
            f"entity {e.id} ({e.name!r}) was withdrawn at {e.withdrawn_at}, and a withdrawal "
            f"is final: nothing was changed. If the operation belongs in the boundary, declare "
            f"it again (POST /entities) and use the new id"),
            entity_id=e.id, withdrawn_at=e.withdrawn_at)


def attributable(db: Session, organisation_id: int, entity_id: int) -> ReportingEntity:
    """The entity a write is about to attribute a record to: 404 when it is not this
    organisation's, 409 when it is withdrawn. Read under the organisation's lock, which the
    caller's commit releases: a withdrawal at the same moment waits for the write and is
    refused over it, or is waited for and refuses it."""
    from ..database import lock_organisation
    lock_organisation(db, organisation_id)
    e = own_row(db, organisation_id, ReportingEntity, entity_id)
    if e is None:
        raise RegisterRefused(404, "entity not found for this organisation")
    db.refresh(e)
    refuse_withdrawn(e)
    return e


def _name_taken(db: Session, organisation_id: int, name: str,
                other_than: Optional[int] = None) -> None:
    same = live_entities(db, organisation_id).filter(
        ReportingEntity.name == name, ReportingEntity.id != (other_than or 0)).first()
    if same is not None:
        raise RegisterRefused(409, (
            f"entity {name!r} already exists (id {same.id}); to change what it states, "
            f"correct it (POST /entities/{same.id}/correct)"), entity_id=same.id)


def declare(db: Session, organisation_id: int, facts: dict, *, actor: str,
            actor_user_id: Optional[int]) -> ReportingEntity:
    """Declare an entity. 400 for facts it cannot hold, 409 for a name in use."""
    from ..database import lock_organisation
    from .calc import _utcnow_iso
    facts = checked(facts)
    lock_organisation(db, organisation_id)
    _name_taken(db, organisation_id, facts["name"])
    e = ReportingEntity(organisation_id=organisation_id, **facts, created_at=_utcnow_iso(),
                        declared_actor=actor, declared_actor_user_id=actor_user_id)
    db.add(e)
    db.commit()
    db.refresh(e)
    return e


def correct(db: Session, organisation_id: int, entity_id: int, *, fields: dict,
            reason: Optional[str], actor: str, actor_user_id: Optional[int]) -> dict:
    """Correct an entity. `fields` holds ONLY the keys the request carried. RegisterRefused
    on any refusal, with nothing changed."""
    from ..database import lock_organisation
    from .calc import _utcnow_iso
    why = valid_reason(reason, "entity", blank=(
        "reason is required, in the JSON body: say why the entity was wrong. Its ownership "
        "and control decide what every run counts, so each correction is kept with who made "
        "it and why (GET /entities/{id}/history)"))
    lock_organisation(db, organisation_id)
    e = own_row(db, organisation_id, ReportingEntity, entity_id)
    if e is None:
        raise RegisterRefused(404, "entity not found for this organisation")
    db.refresh(e)                                   # as it is under the lock
    refuse_withdrawn(e)
    before = {k: getattr(e, k) for k in CORRECTABLE + _WHO}
    after = checked({k: fields.get(k, before[k]) for k in CORRECTABLE})
    if all(after[k] == before[k] for k in CORRECTABLE):
        raise RegisterRefused(400, (
            "nothing would change: every field sent already holds that value" if fields else
            f"nothing to correct: send at least one of {', '.join(CORRECTABLE)}"))
    if after["name"] != before["name"]:
        _name_taken(db, organisation_id, after["name"], other_than=e.id)
    at = _utcnow_iso()
    judged = any(after[k] != before[k] for k in CORRECTABLE if k not in LABELS)
    after.update({"declared_actor": actor, "declared_actor_user_id": actor_user_id,
                  "declared_at": at} if judged else {k: before[k] for k in _WHO})
    changes = {k: {"before": before[k], "after": after[k]} for k in before
               if before[k] != after[k]}
    stood = consolidation_fingerprint(None, None, [e])
    for k, c in changes.items():
        setattr(e, k, c["after"])
    row = ReportingEntityCorrection(
        organisation_id=organisation_id, entity_id=e.id, reason=why, actor=actor,
        changes=json.dumps(changes, sort_keys=True), actor_user_id=actor_user_id,
        at=at)
    db.add(row)
    db.commit()
    db.refresh(e)
    moved = consolidation_fingerprint(None, None, [e]) != stood
    log.info("reporting entity corrected", extra={"fields": {
        "organisation_id": organisation_id, "entity_id": e.id, "actor": actor,
        "correction_id": row.id, "changed": sorted(changes)}})
    return {"entity": view(e), "changes": changes, "correction_id": row.id,
            "boundary_changed": moved, "note": (
        "Every run already computed keeps the facts, shares and figures it froze. Every report "
        "that rests on the organisational boundary, neutrality, removals, SBTi and ETS MRV "
        "included, refuses disclosure over a run that froze another one than is declared now. "
        "A day that moves outside a run's own period is no change to that run. "
        "ISO 14064-2 goes on, and notes it, because its scenarios are kept as they were; a "
        "run's own uncertainty and lineage describe it as it was computed. "
        "So compute again each run you still report from (POST /calculate/run), the base year "
        "included: a changed share or control is a structural change (GHG Protocol Ch.5). A "
        "target keeps the base run it was set on, so set it on the new one (POST /targets)."
        if moved else
        "No figure depends on what changed. A run already computed shows the text it froze; "
        "the next one shows this.")}


def history(db: Session, organisation_id: int, entity_id: int) -> dict:
    """The entity as it stands, as it was first declared, every correction between, its
    withdrawal (None while it is in the boundary), and what live is attributed to it, which
    a withdrawal is refused over (entity_withdrawal.still_attributed)."""
    from .entity_withdrawal import still_attributed
    e = own_row(db, organisation_id, ReportingEntity, entity_id)
    if e is None:
        raise RegisterRefused(404, "entity not found for this organisation")
    rows = db.query(ReportingEntityCorrection).filter(
        ReportingEntityCorrection.organisation_id == organisation_id,
        ReportingEntityCorrection.entity_id == e.id).order_by(
        ReportingEntityCorrection.id).all()
    corrections = [{"id": r.id, "at": r.at, "actor": r.actor, "actor_user_id": r.actor_user_id,
                    "reason": r.reason, "changes": json.loads(r.changes)} for r in rows]
    first = {**view(e), **dict.fromkeys(WITHDRAWN)}
    for c in reversed(corrections):
        first.update({k: v["before"] for k, v in c["changes"].items()})
    return {"entity": view(e), "as_declared": first, "corrections": corrections,
            "withdrawal": None if e.withdrawn_at is None else {
                "at": e.withdrawn_at, "actor": e.withdrawn_actor,
                "actor_user_id": e.withdrawn_actor_user_id, "reason": e.withdrawn_reason},
            "still_attributed": still_attributed(db, organisation_id, e.id)}

"""Withdrawing a reporting entity declared by mistake, and moving what is attributed to it.

Every run freezes every entity the organisation declared, whether or not anything is
attributed to it, so one declared by mistake was in the boundary statement of every later
run. It could be corrected (services/entity_corrections.py) and never removed.

WITHDRAWN, NEVER DELETED (POST /entities/{id}/withdraw). The row is stamped (withdrawn_at,
withdrawn_actor, withdrawn_reason) and stays listed: runs, corrections and activities voided
since name it. It is final, and the entity is in no boundary from then on
(boundary.live_entities), takes no correction and no attribution, and leaves its name free.

NOTHING LIVE MAY STILL NAME IT. A run counts what is attributed to an entity it does not
find at 100%, whatever share the entity had: withdrawn with its activities, a 40% associate
would go from 40% of them to all of them, and a removal of its likewise. So a withdrawal is
refused (409) while a live activity, a live removal record or a registered hourly meter is
attributed to the entity, naming each and the call that moves it. GET /entities/{id}/history
says the same without withdrawing (`still_attributed`), for whoever moves them. For
activities that is POST /activities/entity (`attribute`), which could neither say "the
organisation itself" nor pick out one entity's.

FILED RUNS DO NOT MOVE: each keeps the entity as it froze it, and its boundary differs from
the declared one from then on, as after a correction.

RACES. A withdrawal and every write that attributes something to an entity
(entity_corrections.attributable) take the organisation's lock before they look, so the
second of two sees what the first committed.
"""
import logging
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityRecord, HourlyMeter, RemovalRecord, ReportingEntity
from .activity_void import live
from .boundary import consolidation_fingerprint, live_entities
from .carbon_register import RegisterRefused, valid_reason
from .entity_corrections import WITHDRAWN, attributable, refuse_withdrawn, view
from .finite_values import listed
from .tenant_ids import own_row

log = logging.getLogger("app.entities")

_LISTED = 50


# --- attributing activities ---------------------------------------------------------------

def target(db: Session, organisation_id: int, entity_id: Optional[int],
           to_organisation: bool) -> Optional[ReportingEntity]:
    """What activities are to be attributed to: an entity, or None for the organisation
    itself. Exactly one must be named (400), so a forgotten entity_id clears nothing."""
    if (entity_id is None) == (not to_organisation):
        raise RegisterRefused(400, (
            "say what to attribute the activities to: entity_id=<an entity of this "
            "organisation>, or to_organisation=true for the organisation itself, and not both"))
    return None if entity_id is None else attributable(db, organisation_id, entity_id)


def attributed_to(db: Session, organisation_id: int, entity_id: int):
    """SQL over ActivityRecord: attributed to this entity now. 404 for one that is not this
    organisation's. A withdrawn one is no refusal: what it holds is what must be moved."""
    if own_row(db, organisation_id, ReportingEntity, entity_id) is None:
        raise RegisterRefused(404, "entity not found for this organisation")
    return ActivityRecord.entity_id == entity_id


# --- the withdrawal -----------------------------------------------------------------------

def _held(db: Session, organisation_id: int, entity_id: int, model):
    """The live records of `model` attributed to the entity, by id: what refuses its
    withdrawal, and what `still_attributed` says would."""
    in_force = {ActivityRecord: live, RemovalRecord: lambda: RemovalRecord.voided_at.is_(None),
                HourlyMeter: lambda: HourlyMeter.withdrawn_at.is_(None)}[model]()
    return db.query(model).filter(model.organisation_id == organisation_id,
                                  model.entity_id == entity_id, in_force).order_by(model.id)


def _voidable(db: Session, organisation_id: int, ids: list) -> tuple:
    """(the live removal records to void for `ids` to be, in the order they can be; whether
    any of them must wait for another)."""
    reverses = dict(db.query(RemovalRecord.id, RemovalRecord.reverses_record_id).filter(
        RemovalRecord.organisation_id == organisation_id, RemovalRecord.voided_at.is_(None),
        RemovalRecord.reverses_record_id.isnot(None)).all())
    must = set(ids)
    while more := {i for i, reversed_id in reverses.items() if reversed_id in must} - must:
        must |= more
    order = (sorted((i for i in must if i in reverses), reverse=True)
             + sorted(i for i in must if i not in reverses))
    return order, any(reverses.get(i) in must for i in must)


def void_order(db: Session, organisation_id: int, ids: list, *,
               others_are: str = "not attributed to this entity") -> tuple:
    """(`ids`, live removal records, as they can be voided one after another; how the text
    says so, or None where any order will do).

    One that a live record reverses is not voided (409, carbon_register.void_removal), so
    named in the order they were made they sent a reader to that refusal first. A reversal
    names a record made before it, and may be attributed to something else: it is named here
    too, where it stands in the order."""
    order, ordered = _voidable(db, organisation_id, ids)
    own = [i for i in order if i in set(ids)]
    if not ordered:
        return own, None
    others = ", ".join(str(i) for i in order if i not in set(ids))
    return own, (f", in the order {', '.join(map(str, order[:_LISTED]))} (a removal is not "
                 f"voided while a live record reverses it"
                 + (f"; {others}, {others_are}, does" if others else "") + ")")


def _refuse_while_attributed(db: Session, e: ReportingEntity) -> None:
    """RegisterRefused (409) while a live record is attributed to the entity, naming those
    of each kind, how many there are and the call that moves them."""
    kinds = (
        ("activity_ids", "activities", ActivityRecord, "Live activities", (
            f"attribute them to another entity (POST /activities/entity?from_entity_id={e.id}"
            f"&entity_id={{other_id}}) or to the organisation itself (POST /activities/entity"
            f"?from_entity_id={e.id}&to_organisation=true)")),
        ("removal_ids", "removals", RemovalRecord, "Live removal records", (
            "void each (POST /removals/{{removal_id}}/void){order} and, where the removal is "
            "real, record it again with another entity_id or none (POST /removals){also}")),
        ("meter_ids", "meters", HourlyMeter, "Registered hourly meters", (
            "correct the entity_id of each, null for none (POST /hourly/meters/{meter_id}/"
            "correct), or withdraw it (POST /hourly/meters/{meter_id}/withdraw)")))
    said, context = [], {}
    for named_as, counted, model, what, remedy in kinds:
        ids = [i for (i,) in _held(db, e.organisation_id, e.id, model).with_entities(model.id)]
        if ids:
            if model is RemovalRecord:
                ids, order = void_order(db, e.organisation_id, ids)
                remedy = remedy.format(order=order or "", also=(
                    ", a reversal after the removal it reverses and with its new id"
                    if order else ""))
            named = ", ".join(map(str, ids[:_LISTED]))
            more = f" and {len(ids) - _LISTED} more" if len(ids) > _LISTED else ""
            said.append(f" {what}: {len(ids)} (ids {named}{more}); {remedy}.")
            context.update({named_as: ids[:_LISTED], counted: len(ids)})
    if said:
        raise RegisterRefused(409, (
            f"entity {e.id} ({e.name!r}) was not withdrawn: a run counts at 100% what is "
            f"attributed to an entity it does not find, so move what is attributed to this "
            f"one first." + "".join(said)), entity_id=e.id, **context)


_REMOVAL = ("id", "entity_id", "record_kind", "reverses_record_id", "removal_category",
            "method", "quantity_tco2e", "as_of_date")
_METER = ("id", "metering_point", "entity_id", "label", "active_from", "active_to")


def still_attributed(db: Session, organisation_id: int, entity_id: int) -> dict:
    """What a withdrawal of this entity would be refused over now, asked without making one:
    asked again once nothing is left, the withdrawal itself withdraws, for good.

    How many of each kind, and the first _LISTED removals and meters themselves. The removals
    are in the order they can be voided, with any record that must be voided first although
    it is another entity's (its `entity_id` says so): `removals` does not count that one."""
    def rows(model, ids, columns):
        found = {r.id: r for r in db.query(model).filter(
            model.organisation_id == organisation_id, model.id.in_(ids[:_LISTED]))}
        return [listed({k: getattr(found[i], k) for k in columns})
                for i in ids[:_LISTED] if i in found]
    removals, meters = ([i for (i,) in _held(db, organisation_id, entity_id, m)
                         .with_entities(m.id)] for m in (RemovalRecord, HourlyMeter))
    return {"activities": _held(db, organisation_id, entity_id, ActivityRecord).count(),
            "removals": len(removals),
            "removal_records": rows(RemovalRecord, _voidable(
                db, organisation_id, removals)[0], _REMOVAL),
            "meters": len(meters), "meter_records": rows(HourlyMeter, meters, _METER)}


def withdraw(db: Session, organisation_id: int, entity_id: int, *, reason: Optional[str],
             actor: str, actor_user_id: Optional[int]) -> dict:
    """Withdraw an entity. RegisterRefused on any refusal, with nothing changed: 400 without
    a reason, 404, 409 for one withdrawn already or that live records are attributed to."""
    from ..database import lock_organisation
    from .calc import _utcnow_iso
    why = valid_reason(reason, "entity", blank=(
        "reason is required, in the JSON body: say why the entity was declared by mistake. "
        "It is in no run from then on, so the withdrawal is kept with who made it and why "
        "(GET /entities/{id}/history)"))
    lock_organisation(db, organisation_id)
    e = own_row(db, organisation_id, ReportingEntity, entity_id)
    if e is None:
        raise RegisterRefused(404, "entity not found for this organisation")
    db.refresh(e)                                   # as it is under the lock
    refuse_withdrawn(e)
    _refuse_while_attributed(db, e)

    def boundary():
        return consolidation_fingerprint(None, None, live_entities(db, organisation_id).all())
    stood = boundary()
    for column, value in zip(WITHDRAWN, (_utcnow_iso(), actor, actor_user_id, why)):
        setattr(e, column, value)
    db.commit()
    db.refresh(e)
    log.info("reporting entity withdrawn", extra={"fields": {
        "organisation_id": organisation_id, "entity_id": e.id, "actor": actor}})
    return {"entity": view(e), "boundary_changed": boundary() != stood, "note": (
        "The entity stays listed, withdrawn, and is in no run from now on. A run already "
        "computed keeps the facts, shares and figures it froze, this entity's among them, so "
        "compute again each run you still report from (POST /calculate/run), the base year "
        "included.")}

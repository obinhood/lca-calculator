"""Who made each judgement — ONE definition, measured across every record that holds one.

#114 recorded the authenticated principal on the mapping journal, and #115 made
"attributed" mean a NAMED PERSON rather than any credential. Both measured one table.
The evidence pack then answered ISSA 5000's "who made each judgement" from that one
table, while the platform held five other kinds of human judgement that named nobody:
a misstatement accepted uncorrected, a Scope 3 category excluded as immaterial, the
consolidation approach and the control assertions that decide which entities count at
all, the tenant's answer to an assuror's finding, and the opinion itself. A pack that
read CLOSED off the journal alone was closing a control over records it never looked at.

THE VOCABULARY is `Principal.actor`, written by the handler that made the judgement:

  * 'user:<email>' — a named person. The ONLY kind that answers "who".
  * 'token:<id>'   — a credential with no user behind it (a firm, a CI job).
  * 'org_key'      — the tenant's shared organisation key: the organisation acted.
  * 'engine'       — a machine wrote it (the resolver's bindings, the demo seed).
  * NULL           — the record was made before this platform captured who made it.
                     NEVER back-filled: inventing a decider for a filed run is the
                     misleading answer the gap was kept open to avoid.

`actor_kind` is the one function that sorts those into three kinds, and both this module
and `mapping_audit.summary` use it, so the journal and the pack cannot come to disagree
about what a named person is.

FREE TEXT IS NEVER ATTRIBUTION. `Scope3CategoryDeclaration.declared_by` and
`AssuranceEngagement.assuror_name` are whatever the caller typed; any credential can
type any name. They are kept for what they say (who is accountable, which firm) and are
never read here.

WHAT IS MEASURED: the judgement records AS THEY STAND. The mapping journal is append-only,
so every decision it ever recorded is counted. The other tables are updated in place —
a re-disposition or a re-declaration replaces the decider along with every other field,
exactly as it always replaced the note and the status. They answer "who made the
judgement that stands now", which is the strongest claim an in-place row can support.

WHAT IS NOT CAPTURED, AND IS THEREFORE COUNTED AGAINST THE CLAIM: a preparer's declared
scope, GHGP category or entity on an activity. Those are written in bulk over many rows,
each row carrying several independent declarations, and the platform records no actor
for any of them. They are judgements an assuror relies on — they move figures between
scopes, categories and consolidation shares — so a pack that left them out of the count
would close the gap over judgements it cannot attribute. They are counted, by activity,
and keep the gap OPEN until a declaration journal records who makes them.
"""
from typing import Iterable, Optional, Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

ATTRIBUTION_VERSION = "attr-v1"

NAMED_PERSON = "named_person"
IMPERSONAL = "impersonal_credential"
NO_ACTOR = "no_actor_recorded"


def actor_kind(actor: Optional[str]) -> str:
    """Which of the three kinds an actor string is. The ONE definition.

    Only 'user:<email>' names a person. The shared organisation key, a token issued to
    no individual, and the engine are all recorded — "a credential acted and we know
    which" is more than "we have no idea" — but none of them answers "who".
    """
    if not actor:
        return NO_ACTOR
    if str(actor).startswith("user:"):
        return NAMED_PERSON
    return IMPERSONAL


def actor_fields(principal) -> Tuple[str, Optional[int]]:
    """(actor, actor_user_id) for a judgement made by this principal.

    One place, so every judgement names its principal the same way. The id is set only
    for a named user; it is the joinable convenience, and the string is the evidence.
    """
    user = getattr(principal, "user", None)
    return principal.actor, (user.id if user is not None else None)


# --- the judgement records ---------------------------------------------------------------
#
# (record key, what one judgement is, the table that holds it). The order is the order the
# pack lists them in, so it is fixed.
JUDGEMENT_RECORDS = (
    ("binding_decision",
     "factor-binding decisions (approve, override, PACT bind)", "mapping_audit_events"),
    ("misstatement_disposition",
     "misstatement dispositions (corrected, or accepted uncorrected)", "activity_findings"),
    ("scope3_screen", "Scope 3 category screens", "scope3_category_declarations"),
    ("consolidation_approach",
     "the stated consolidation approach and its reason", "organisations"),
    ("boundary_entity", "entity ownership and control assertions", "reporting_entities"),
    ("assurance_finding_resolution",
     "resolutions of an assuror's findings", "assurance_findings"),
    ("assurance_conclusion", "assurance opinions entered", "assurance_engagements"),
)


def _rows(db: Session, organisation_id: int, record: str) -> list:
    """[(actor, decided_at)] — one tuple per judgement of this kind, for this tenant."""
    from ..models import (
        ActivityFinding, AssuranceEngagement, AssuranceFinding, MappingAuditEvent,
        Organisation, ReportingEntity, Scope3CategoryDeclaration,
    )
    from .mapping_audit import HUMAN_ACTIONS

    if record == "binding_decision":
        return db.query(MappingAuditEvent.actor, MappingAuditEvent.at).filter(
            MappingAuditEvent.organisation_id == organisation_id,
            MappingAuditEvent.action.in_(HUMAN_ACTIONS)).all()
    if record == "misstatement_disposition":
        # A disposition is recorded when a reason code is — the DB requires one for
        # 'corrected'/'accepted', and a superseded finding KEEPS its disposition (only a
        # re-open clears it). Keyed on the reason code OR the status, so a row that
        # somehow carries one without the other is still counted rather than missed.
        return db.query(ActivityFinding.disposition_actor,
                        ActivityFinding.dispositioned_at).filter(
            ActivityFinding.organisation_id == organisation_id,
            or_(ActivityFinding.disposition_reason_code.isnot(None),
                ActivityFinding.status.in_(("corrected", "accepted")))).all()
    if record == "scope3_screen":
        return db.query(Scope3CategoryDeclaration.declared_actor,
                        Scope3CategoryDeclaration.updated_at).filter(
            Scope3CategoryDeclaration.organisation_id == organisation_id).all()
    if record == "consolidation_approach":
        # The column DEFAULTS to operational_control, so an approach alone is not a
        # judgement — nobody chose it. A stated reason is: Ch.3 asks for one, and it
        # cannot be defaulted.
        return db.query(Organisation.consolidation_approach_actor,
                        Organisation.consolidation_approach_decided_at).filter(
            Organisation.id == organisation_id,
            Organisation.consolidation_approach_reason.isnot(None)).all()
    if record == "boundary_entity":
        return db.query(ReportingEntity.declared_actor, ReportingEntity.created_at).filter(
            ReportingEntity.organisation_id == organisation_id).all()
    if record == "assurance_finding_resolution":
        return db.query(AssuranceFinding.resolved_actor, AssuranceFinding.resolved_at)\
            .join(AssuranceEngagement,
                  AssuranceEngagement.id == AssuranceFinding.engagement_id)\
            .filter(AssuranceEngagement.organisation_id == organisation_id,
                    AssuranceFinding.status == "resolved").all()
    if record == "assurance_conclusion":
        return db.query(AssuranceEngagement.concluded_actor,
                        AssuranceEngagement.concluded_at).filter(
            AssuranceEngagement.organisation_id == organisation_id,
            or_(AssuranceEngagement.status == "concluded",
                AssuranceEngagement.concluded_at.isnot(None))).all()
    raise ValueError(f"unknown judgement record {record!r}")


def tally(rows: Iterable[tuple]) -> dict:
    """Count (actor, at) pairs by kind. Every row lands in exactly one bucket."""
    named, impersonal, unknown, named_at = 0, 0, 0, []
    for actor, at in rows:
        kind = actor_kind(actor)
        if kind == NAMED_PERSON:
            named += 1
            if at:
                named_at.append(at)
        elif kind == IMPERSONAL:
            impersonal += 1
        else:
            unknown += 1
    return {"judgements": named + impersonal + unknown,
            "by_a_named_person": named,
            "by_an_impersonal_credential": impersonal,
            "no_actor_recorded": unknown,
            "earliest_attributed_at": min(named_at) if named_at else None}


def _uncaptured_declarations(db: Session, organisation_id: int) -> dict:
    """Activity-level declarations that ARE judgements and record no actor at all.

    Counted per activity rather than per declaration: one bulk POST can stamp the same
    declaration on hundreds of rows, and nothing records how many POSTs there were.
    """
    from ..models import ActivityRecord
    base = db.query(func.count(ActivityRecord.id)).filter(
        ActivityRecord.organisation_id == organisation_id)
    scope = base.filter(ActivityRecord.scope.isnot(None)).scalar() or 0
    category = base.filter(ActivityRecord.ghgp_category.isnot(None)).scalar() or 0
    entity = base.filter(ActivityRecord.entity_id.isnot(None)).scalar() or 0
    any_ = base.filter(or_(ActivityRecord.scope.isnot(None),
                           ActivityRecord.ghgp_category.isnot(None),
                           ActivityRecord.entity_id.isnot(None))).scalar() or 0
    return {
        "activities": int(any_),
        "with_a_declared_scope": int(scope),
        "with_a_declared_ghgp_category": int(category),
        "attributed_to_an_entity": int(entity),
        "why": "A preparer's declared scope, GHGP category and entity attribution are "
               "written in bulk over many activities, several to a row, and the "
               "platform records no actor for any of them. They move figures between "
               "scopes, categories and consolidation shares, so they are judgements an "
               "assuror relies on, and they are counted here rather than left out of "
               "the claim.",
    }


def judgement_attribution(db: Session, organisation_id: int) -> dict:
    """Who made each judgement this organisation's records hold, by record and by kind.

    `judgements` counts the records whose decider is RECORDED-or-unknown; the activity
    declarations whose decider the platform does not capture at all are reported apart,
    under `not_captured`, because they are counted in activities rather than judgements.
    Both count against the claim: the evidence pack closes reviewer identity only when
    every judgement names a person AND nothing uncaptured remains.
    """
    by_record = []
    for key, label, table in JUDGEMENT_RECORDS:
        t = tally(_rows(db, organisation_id, key))
        by_record.append({"record": key, "label": label, "table": table, **t})

    named = sum(r["by_a_named_person"] for r in by_record)
    impersonal = sum(r["by_an_impersonal_credential"] for r in by_record)
    unknown = sum(r["no_actor_recorded"] for r in by_record)
    starts = [r["earliest_attributed_at"] for r in by_record if r["earliest_attributed_at"]]
    return {
        "version": ATTRIBUTION_VERSION,
        "judgements": named + impersonal + unknown,
        "attributed": named,
        "unattributed": impersonal + unknown,
        "by_a_named_person": named,
        "by_an_impersonal_credential": impersonal,
        "no_actor_recorded": unknown,
        "earliest_attributed_at": min(starts) if starts else None,
        "by_record": by_record,
        "not_captured": _uncaptured_declarations(db, organisation_id),
        "measured_on": "every judgement record this organisation holds, as it stands",
        "note": "Only 'user:<email>' names a person. The shared organisation key and a "
                "token issued to no individual are recorded but name an organisation "
                "or a credential, not who decided. NULL means the record was made "
                "before the platform captured who made it, and is never back-filled. "
                "Free-text names (declared_by, assuror_name) are self-asserted and are "
                "never counted. In-place records name who made the judgement that "
                "stands now; the mapping journal is append-only and names every one.",
    }

"""Who made each judgement — ONE definition, measured across every record that holds one.

#114 recorded the authenticated principal on the mapping journal, and #115 made
"attributed" mean a NAMED PERSON rather than any credential. Both measured one table.
The evidence pack then answered ISSA 5000's "who made each judgement" from that one
table, while the platform held other kinds of human judgement that named nobody.

THE VOCABULARY is `Principal.actor`, written by the handler that made the judgement, and
`actor_kind` sorts it into FOUR kinds:

  * 'user:<email>'        NAMED_PERSON — the only kind that answers "who".
  * 'token:<id>', 'org_key'  IMPERSONAL — a credential that names an organisation or a
                          firm, not a person.
  * 'engine'              ENGINE — a machine wrote it (the resolver, the demo seed). Not
                          a credential at all, and reported as itself.
  * NULL                  NO_ACTOR — made before the platform captured who made it.
                          NEVER back-filled.

FREE TEXT IS NEVER ATTRIBUTION. `declared_by` and `assuror_name` are whatever the caller
typed; they are kept for what they say and never read here.

TWO MEASUREMENTS, because a pack is about a run and a run is immutable:

  * `freeze_statement(db, run)` — the judgements THE RUN RESTS ON, as they stood when it
    was computed, frozen onto `CalculationRun.attribution_statement`. The pack's
    reviewer-identity gap (inside content_hash) reads ONLY this, so nothing done after
    the run — a re-declaration, an `unset`, a later disposition, the opinion — can
    rewrite what the pack says about it, or move the stamp. Scope 3 screens and entity
    assertions are read from the run's own frozen copies, which now freeze their
    decider; the rest have no per-row frozen copy, so their decider is captured into
    the statement at computation.
  * `judgement_attribution(db, org)` — every record AS IT STANDS NOW, including the
    judgements that only exist after a run (an assuror's finding, its resolution, the
    opinion). Served under the pack's current_state block and current_state_hash, which
    is expected to move.

A BINDING DECISION is a human-bound activity ('approved' / 'overridden'), and its decider
is the latest human event the journal holds for it. An activity bound by a person BEFORE
the journal existed has no event at all; it is counted as NO_ACTOR, not skipped — the
journal's migration back-filled nothing, so skipping it would close the gap over every
pre-journal approval.

WHAT IS NOT CAPTURED, AND IS COUNTED AGAINST THE CLAIM: a preparer's declared scope, GHGP
category or entity on an activity. The platform records no actor for those. They move
figures between scopes, categories and consolidation shares, so they are counted (by
activity) and keep the gap OPEN — for a run, from what the run's lines FROZE.
"""
import json
from typing import Iterable, Optional, Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

ATTRIBUTION_VERSION = "attr-v2"

NAMED_PERSON = "named_person"
IMPERSONAL = "impersonal_credential"
ENGINE = "engine"
NO_ACTOR = "no_actor_recorded"

HUMAN_BOUND_STATUSES = ("approved", "overridden")

# The kinds a judgement can be, the key each is counted under. Read by name everywhere,
# so the pack's guard and this module cannot disagree about which counts exist.
KIND_KEYS = (("by_a_named_person", NAMED_PERSON),
             ("by_an_impersonal_credential", IMPERSONAL),
             ("by_the_engine", ENGINE),
             ("no_actor_recorded", NO_ACTOR))


def actor_kind(actor: Optional[str]) -> str:
    """Which of the four kinds an actor string is. The ONE definition."""
    if not actor:
        return NO_ACTOR
    if str(actor).startswith("user:"):
        return NAMED_PERSON
    if actor == "engine":
        return ENGINE
    return IMPERSONAL


def actor_fields(principal) -> Tuple[str, Optional[int]]:
    """(actor, actor_user_id) for a judgement made by this principal. One place, so every
    judgement names its principal the same way. The id is set only for a named user."""
    user = getattr(principal, "user", None)
    return principal.actor, (user.id if user is not None else None)


# (record key, what one judgement is, the table that holds it). Fixed order: the order the
# pack lists them in.
RECORDS = {
    "binding_decision": ("factor bindings made by a person (approve, override, PACT bind)",
                         "activities + mapping_audit_events"),
    "misstatement_disposition": ("misstatement dispositions (corrected, or accepted "
                                 "uncorrected)", "activity_findings"),
    "scope3_screen": ("Scope 3 category screens", "scope3_category_declarations"),
    "consolidation_approach": ("the stated consolidation approach and its reason",
                               "organisations"),
    "boundary_entity": ("entity ownership and control assertions", "reporting_entities"),
    "assurance_finding_raised": ("assurance findings raised, with their severity",
                                 "assurance_findings"),
    "assurance_finding_resolution": ("resolutions of an assuror's findings",
                                     "assurance_findings"),
    "assurance_conclusion": ("assurance opinions entered", "assurance_engagements"),
}
# What a RUN rests on. The assurance kinds happen after a run by definition, so they are
# measured live only — the frozen statement says so rather than leaving them out silently.
RUN_RECORDS = ("binding_decision", "misstatement_disposition", "scope3_screen",
               "consolidation_approach", "boundary_entity")
LIVE_RECORDS = tuple(RECORDS)


def tally(rows: Iterable[tuple]) -> dict:
    """Count (actor, at, user_id) rows by kind. Every row lands in exactly one bucket."""
    counts = {key: 0 for key, _ in KIND_KEYS}
    named_at = []
    by_kind = dict((kind, key) for key, kind in KIND_KEYS)
    for actor, at, _uid in rows:
        kind = actor_kind(actor)
        counts[by_kind[kind]] += 1
        if kind == NAMED_PERSON and at:
            named_at.append(at)
    return {"judgements": sum(counts.values()), **counts,
            "earliest_attributed_at": min(named_at) if named_at else None}


# --- the rows: (actor, at, user_id), one per judgement ----------------------------------

def _binding_rows(db: Session, organisation_id: int, activity_ids=None) -> list:
    """One row per HUMAN-BOUND activity, naming the latest human event the journal holds
    for it — or nobody, for a binding made before the journal existed."""
    from ..models import ActivityRecord, MappingAuditEvent
    from .mapping_audit import HUMAN_ACTIONS
    q = db.query(ActivityRecord.id).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.mapping_status.in_(HUMAN_BOUND_STATUSES))
    if activity_ids is not None:
        if not activity_ids:
            return []
        q = q.filter(ActivityRecord.id.in_(list(activity_ids)))
    bound = [a for (a,) in q.all()]
    if not bound:
        return []
    latest = {}
    for e in db.query(MappingAuditEvent).filter(
            MappingAuditEvent.organisation_id == organisation_id,
            MappingAuditEvent.action.in_(HUMAN_ACTIONS),
            MappingAuditEvent.activity_id.in_(bound)).order_by(MappingAuditEvent.id):
        latest[e.activity_id] = (e.actor, e.at, e.actor_user_id)
    return [latest.get(a, (None, None, None)) for a in bound]


def _live_rows(db: Session, organisation_id: int, record: str) -> list:
    from ..models import (
        ActivityFinding, AssuranceEngagement, AssuranceFinding, Organisation,
        ReportingEntity, Scope3CategoryDeclaration,
    )
    if record == "binding_decision":
        return _binding_rows(db, organisation_id)
    if record == "misstatement_disposition":
        # A disposition is recorded when a reason code is — the DB requires one for
        # 'corrected'/'accepted', and a superseded finding KEEPS its disposition.
        return db.query(ActivityFinding.disposition_actor, ActivityFinding.dispositioned_at,
                        ActivityFinding.disposition_actor_user_id).filter(
            ActivityFinding.organisation_id == organisation_id,
            or_(ActivityFinding.disposition_reason_code.isnot(None),
                ActivityFinding.status.in_(("corrected", "accepted")))).all()
    if record == "scope3_screen":
        return db.query(Scope3CategoryDeclaration.declared_actor,
                        Scope3CategoryDeclaration.updated_at,
                        Scope3CategoryDeclaration.declared_actor_user_id).filter(
            Scope3CategoryDeclaration.organisation_id == organisation_id).all()
    if record == "consolidation_approach":
        # The approach DEFAULTS to operational_control, so an approach alone is nobody's
        # judgement. A stated reason is: Ch.3 asks for one and it cannot be defaulted.
        return db.query(Organisation.consolidation_approach_actor,
                        Organisation.consolidation_approach_decided_at,
                        Organisation.consolidation_approach_actor_user_id).filter(
            Organisation.id == organisation_id,
            Organisation.consolidation_approach_reason.isnot(None)).all()
    if record == "boundary_entity":
        return db.query(ReportingEntity.declared_actor, ReportingEntity.created_at,
                        ReportingEntity.declared_actor_user_id).filter(
            ReportingEntity.organisation_id == organisation_id).all()
    def _findings(*cols):
        # AssuranceFinding has no organisation_id; the tenant is its engagement's.
        return db.query(*cols).join(
            AssuranceEngagement, AssuranceEngagement.id == AssuranceFinding.engagement_id
        ).filter(AssuranceEngagement.organisation_id == organisation_id)
    if record == "assurance_finding_raised":
        return _findings(AssuranceFinding.raised_actor, AssuranceFinding.created_at,
                         AssuranceFinding.raised_actor_user_id).all()
    if record == "assurance_finding_resolution":
        return _findings(AssuranceFinding.resolved_actor, AssuranceFinding.resolved_at,
                         AssuranceFinding.resolved_actor_user_id).filter(
            AssuranceFinding.status == "resolved").all()
    if record == "assurance_conclusion":
        return db.query(AssuranceEngagement.concluded_actor, AssuranceEngagement.concluded_at,
                        AssuranceEngagement.concluded_actor_user_id).filter(
            AssuranceEngagement.organisation_id == organisation_id,
            or_(AssuranceEngagement.status == "concluded",
                AssuranceEngagement.concluded_at.isnot(None))).all()
    raise ValueError(f"unknown judgement record {record!r}")


def _run_rows(db: Session, run, record: str) -> list:
    """The judgements a RUN rests on, read where possible from what the run froze."""
    from ..models import Organisation, ReportingEntity, RunEntityBoundary, RunScope3Declaration
    if record == "binding_decision":
        return _binding_rows(db, run.organisation_id, _run_activity_ids(db, run))
    if record == "misstatement_disposition":
        # The screening statement frozen onto the run is org-wide, so the dispositions it
        # counted are too — captured here at the same moment.
        return _live_rows(db, run.organisation_id, record)
    if record == "scope3_screen":
        return [(d.declared_actor, d.screened_at, d.declared_actor_user_id)
                for d in db.query(RunScope3Declaration).filter(
                    RunScope3Declaration.run_id == run.id,
                    RunScope3Declaration.status != "undeclared")]
    if record == "consolidation_approach":
        org = db.get(Organisation, run.organisation_id)
        if org is None or not run.consolidation_reason:
            return []
        return [(org.consolidation_approach_actor, org.consolidation_approach_decided_at,
                 org.consolidation_approach_actor_user_id)]
    if record == "boundary_entity":
        rows = db.query(RunEntityBoundary).filter(
            RunEntityBoundary.run_id == run.id,
            RunEntityBoundary.entity_id.isnot(None)).all()
        created = {e.id: e.created_at for e in db.query(ReportingEntity).filter(
            ReportingEntity.id.in_([r.entity_id for r in rows]))} if rows else {}
        return [(r.declared_actor, created.get(r.entity_id), r.declared_actor_user_id)
                for r in rows]
    raise ValueError(f"{record!r} is not a judgement a run rests on")


def _run_activity_ids(db: Session, run) -> set:
    from ..models import EmissionLineItem
    return {a for (a,) in db.query(EmissionLineItem.activity_id).filter(
        EmissionLineItem.run_id == run.id).distinct() if a is not None}


# --- what the platform does not capture ----------------------------------------------------

_DECLARED_GHGP_SOURCES = ("explicit", "conflict_non_scope3", "invalid_explicit")
_UNCAPTURED_WHY = ("A preparer's declared scope, GHGP category and entity attribution are "
                   "written in bulk over many activities, several to a row, and the "
                   "platform records no actor for any of them. They move figures between "
                   "scopes, categories and consolidation shares, so they are judgements "
                   "an assuror relies on, and they are counted rather than left out of "
                   "the claim.")


def _uncaptured_live(db: Session, organisation_id: int) -> dict:
    """Activity-level declarations, as they stand now. Counted per activity."""
    from ..models import ActivityRecord
    base = db.query(func.count(ActivityRecord.id)).filter(
        ActivityRecord.organisation_id == organisation_id)
    scope = base.filter(ActivityRecord.scope.isnot(None)).scalar() or 0
    category = base.filter(ActivityRecord.ghgp_category.isnot(None)).scalar() or 0
    entity = base.filter(ActivityRecord.entity_id.isnot(None)).scalar() or 0
    any_ = base.filter(or_(ActivityRecord.scope.isnot(None),
                           ActivityRecord.ghgp_category.isnot(None),
                           ActivityRecord.entity_id.isnot(None))).scalar() or 0
    return {"activities": int(any_), "with_a_declared_scope": int(scope),
            "with_a_declared_ghgp_category": int(category),
            "attributed_to_an_entity": int(entity), "why": _UNCAPTURED_WHY}


def _uncaptured_in_run(db: Session, run) -> dict:
    """The same count, from what the run's own lines FROZE — so clearing a declaration
    after the run cannot remove it from the run's verdict."""
    from ..models import EmissionLineItem
    from .frozen import parse_detail
    scope, category, entity = set(), set(), set()
    for aid, details in db.query(EmissionLineItem.activity_id, EmissionLineItem.details)\
            .filter(EmissionLineItem.run_id == run.id):
        d = parse_detail(details)
        if d.get("scope_source") == "explicit":
            scope.add(aid)
        if d.get("ghgp_category_source") in _DECLARED_GHGP_SOURCES:
            category.add(aid)
        if (d.get("consolidation") or {}).get("entity_id") is not None:
            entity.add(aid)
    return {"activities": len(scope | category | entity),
            "with_a_declared_scope": len(scope),
            "with_a_declared_ghgp_category": len(category),
            "attributed_to_an_entity": len(entity), "why": _UNCAPTURED_WHY}


# --- who minted the credential a named person acted with ---------------------------------

def _vouchers(db: Session, organisation_id: int, user_id: int) -> list:
    """Every recorded edge saying who could act as this user, or who made them one: the
    minter of each of their tokens, and the creator of their account. (actor, user_id)."""
    from ..models import ApiToken, User
    edges = [(t.issued_by, t.issued_by_user_id) for t in db.query(ApiToken).filter(
        ApiToken.organisation_id == organisation_id, ApiToken.user_id == user_id)]
    u = db.get(User, user_id)
    if u is None or u.organisation_id != organisation_id:
        # The user row is gone or belongs elsewhere: nothing about who vouched for them
        # can be read, which is unknown — never clean.
        edges.append((None, None))
    else:
        edges.append((u.created_by, u.created_by_user_id))
    return edges


def trace_to_root(db: Session, organisation_id: int, user_id: Optional[int]) -> dict:
    """Follow who minted a person's credentials — and who minted THEIR minter's — back to
    the first link that is not a person.

    One hop is not enough. The shared key creates an owner and mints the owner's token
    (and so holds its secret); with that token it mints a token for a second user; acting
    as that second user, the first version of this check saw a token minted by a PERSON
    and disclosed nothing. Every tenant is bootstrapped by the shared key, so the chain
    always ends there eventually — which is why the result is the number of HOPS, not a
    yes/no: one hop is "the shared key minted this person's own credential", more hops is
    the normal bootstrap with people in between.

    Breadth-first, so `hops_to_no_person` is the SHORTEST chain. An edge with no recorded
    minter, or one naming a person who cannot be joined, is UNRECORDED at that hop — never
    clean. A chain that only ever leads back into people already visited (a cycle) has no
    root anyone can name, and is reported as unrecorded too.
    """
    out = {"hops_to_no_person": None, "unrecorded_at_hop": None}
    if user_id is None:
        out["unrecorded_at_hop"] = 1
        return out
    seen, frontier, hop = {user_id}, [user_id], 1
    while frontier and (out["hops_to_no_person"] is None or out["unrecorded_at_hop"] is None):
        nxt = []
        for uid in frontier:
            for actor, actor_uid in _vouchers(db, organisation_id, uid):
                kind = actor_kind(actor)
                if kind == NAMED_PERSON and actor_uid is not None:
                    if actor_uid not in seen:
                        seen.add(actor_uid)
                        nxt.append(actor_uid)
                elif kind in (IMPERSONAL, ENGINE):
                    if out["hops_to_no_person"] is None:
                        out["hops_to_no_person"] = hop
                elif out["unrecorded_at_hop"] is None:
                    out["unrecorded_at_hop"] = hop
        frontier, hop = nxt, hop + 1
    if out["hops_to_no_person"] is None and out["unrecorded_at_hop"] is None:
        out["unrecorded_at_hop"] = hop          # a closed cycle: no nameable root
    return out


def credential_issuance(db: Session, organisation_id: int, rows: list) -> dict:
    """Of the named-person judgements, how many trace — through any number of people — to
    a credential naming no person, and at how many hops; and how many pass through a
    minter that was never recorded.

    DISCLOSED, NOT A VERDICT. The shared key bootstrapping the first owner is the designed
    path, so nearly every chain ends there; the hop count is what separates "the shared
    key minted this person's own token" (1) from the ordinary bootstrap (2 and more). A
    judgement records the person, not which of their tokens, so every credential the
    person holds is followed — an upper bound, the conservative direction.
    """
    named = [uid for actor, _at, uid in rows if actor_kind(actor) == NAMED_PERSON]
    traces = {u: trace_to_root(db, organisation_id, u) for u in set(named)}
    by_hops, unrecorded = {}, 0
    for u in named:
        t = traces[u]
        if t["hops_to_no_person"] is not None:
            k = str(t["hops_to_no_person"])
            by_hops[k] = by_hops.get(k, 0) + 1
        if t["unrecorded_at_hop"] is not None:
            unrecorded += 1
    return {"named_person_judgements": len(named),
            "traced_to_a_credential_naming_no_person": sum(by_hops.values()),
            "by_hops_to_a_credential_naming_no_person": dict(sorted(by_hops.items(),
                                                                    key=lambda kv: int(kv[0]))),
            "passing_through_an_unrecorded_minter": unrecorded}


# --- the two measurements ----------------------------------------------------------------

def _assemble(by_record: list, not_captured: dict, issuance: dict) -> dict:
    totals = {key: sum(r[key] for r in by_record) for key, _ in KIND_KEYS}
    starts = [r["earliest_attributed_at"] for r in by_record if r["earliest_attributed_at"]]
    return {
        "version": ATTRIBUTION_VERSION,
        "judgements": sum(totals.values()),
        "attributed": totals["by_a_named_person"],
        "unattributed": sum(totals.values()) - totals["by_a_named_person"],
        **totals,
        "earliest_attributed_at": min(starts) if starts else None,
        "by_record": by_record,
        "not_captured": not_captured,
        "credential_issuance": issuance,
    }


def _records(rows_for, keys) -> Tuple[list, list]:
    by_record, all_rows = [], []
    for key in keys:
        rows = list(rows_for(key))
        all_rows.extend(rows)
        label, table = RECORDS[key]
        by_record.append({"record": key, "label": label, "table": table, **tally(rows)})
    return by_record, all_rows


def judgement_attribution(db: Session, organisation_id: int) -> dict:
    """Every judgement record this organisation holds, AS IT STANDS NOW."""
    by_record, rows = _records(lambda k: _live_rows(db, organisation_id, k), LIVE_RECORDS)
    out = _assemble(by_record, _uncaptured_live(db, organisation_id),
                    credential_issuance(db, organisation_id, rows))
    out["measured_on"] = ("every judgement record this organisation holds, as it stands "
                          "now — live, so expected to change")
    return out


def journal_coverage_of_run(db: Session, run) -> dict:
    """How many of the run's bound activities the journal covers, at freeze time."""
    from ..models import MappingAuditEvent
    bound = _run_activity_ids(db, run)
    journalled = {a for (a,) in db.query(MappingAuditEvent.activity_id).filter(
        MappingAuditEvent.organisation_id == run.organisation_id).distinct() if a in bound}
    return {"bound_activities": len(bound), "journalled_activities": len(journalled),
            "unjournalled_activities": len(bound) - len(journalled),
            "note": "Measured on THIS run's bound activities when it was computed, and "
                    "frozen with it."}


def freeze_statement(db: Session, run, now: str) -> dict:
    """Who made each judgement this run rests on, as they stood at computation."""
    by_record, rows = _records(lambda k: _run_rows(db, run, k), RUN_RECORDS)
    out = _assemble(by_record, _uncaptured_in_run(db, run),
                    credential_issuance(db, run.organisation_id, rows))
    out.update({
        "run_id": run.id,
        "frozen_at": now,
        "journal_coverage": journal_coverage_of_run(db, run),
        "measured_live_only": [{"record": k, "label": RECORDS[k][0]}
                               for k in LIVE_RECORDS if k not in RUN_RECORDS],
        "measured_on": "the judgements this run rests on, frozen when it was computed",
    })
    return out


def run_statement(run) -> Optional[dict]:
    """The statement frozen onto a run, or None if it predates the freeze (or is
    unreadable — never a partial dict that a reader would take for a measurement)."""
    raw = getattr(run, "attribution_statement", None)
    if not raw:
        return None
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return out if isinstance(out, dict) else None

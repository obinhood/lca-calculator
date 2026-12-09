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
    assertions are read from the run's own frozen copies, and activity declarations from
    the run's own lines, which freeze their decider; the rest have no per-row frozen
    copy, so their decider is captured into the statement at computation.
  * `judgement_attribution(db, org)` — every record AS IT STANDS NOW, including the
    judgements that only exist after a run (an assuror's finding, its resolution, the
    opinion). Served under the pack's current_state block and current_state_hash, which
    is expected to move.

A BINDING DECISION is a human-bound activity ('approved' / 'overridden'), and its decider
is the latest human event the journal holds for it. An activity bound by a person BEFORE
the journal existed has no event at all; it is counted as NO_ACTOR, not skipped — the
journal's migration back-filled nothing, so skipping it would close the gap over every
pre-journal approval.

AN ACTIVITY DECLARATION is one declaration on one activity: its declared scope, GHGP
category, entity, consumption window, classification chain or screening series. Each is
written in bulk by an /activities/* endpoint (a window also by a CSV upload), which
records its decider on the row through `stamp_declaration`, the same `actor_fields` pair
every judgement uses. Until attr-v3 nobody was recorded, and the pack counted these
under `not_captured` and kept the gap open whoever made them; a declaration made before
then still carries NULL and counts as NO_ACTOR, never back-filled. A run freezes the
decider of each declaration a line rests on onto that line (`line_declarers`), read from
the same row in the same moment as the value, and its statement reads them from there.
"""
import json
from typing import Iterable, Optional, Tuple

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

# attr-v3: activity declarations are judgements with a recorded decider, counted under
# by_record (one per activity per declaration) instead of under `not_captured`.
ATTRIBUTION_VERSION = "attr-v3"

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


# What a machine is recorded as, in the (actor, actor_user_id) shape actor_fields returns.
ENGINE_ACTOR = ("engine", None)

# An activity's preparer declarations: record key -> declaration. The declaration names
# its three columns on `activities`: `<decl>_actor`, `<decl>_actor_user_id` and
# `<decl>_declared_at`.
ACTIVITY_RECORDS = {
    "activity_scope": "scope",
    "activity_ghgp_category": "ghgp_category",
    "activity_entity": "entity",
    "activity_coverage_window": "coverage_window",
    "activity_crosswalk_chain": "crosswalk_chain",
    "activity_series_key": "series_key",
}


def stamp_declaration(activity, declaration: str, who: Tuple[str, Optional[int]],
                      at: str) -> None:
    """Record WHO made `declaration` on this activity, and when. Every writer of an
    activity declaration calls this with `actor_fields(principal)` (or ENGINE_ACTOR), so
    none of them names its decider differently from any other judgement."""
    if declaration not in ACTIVITY_RECORDS.values():
        raise ValueError(f"unknown activity declaration {declaration!r}")
    actor, user_id = who
    setattr(activity, f"{declaration}_actor", actor)
    setattr(activity, f"{declaration}_actor_user_id", user_id)
    setattr(activity, f"{declaration}_declared_at", at)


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
    # One judgement per activity per declaration, made in bulk by /activities/*.
    "activity_scope": ("activities' declared GHG Protocol scopes", "activities"),
    "activity_ghgp_category": ("activities' declared GHGP Scope 3 categories", "activities"),
    "activity_entity": ("activities' attributions to a reporting entity", "activities"),
    "activity_coverage_window": ("activities' declared consumption windows", "activities"),
    "activity_crosswalk_chain": ("activities' declared classification chains", "activities"),
    "activity_series_key": ("activities' declared screening series", "activities"),
}
# What a RUN rests on. The rest are measured live only, and the frozen statement names
# each with why rather than leaving it out silently.
RUN_RECORDS = ("binding_decision", "misstatement_disposition", "scope3_screen",
               "consolidation_approach", "boundary_entity", "activity_scope",
               "activity_ghgp_category", "activity_entity", "activity_coverage_window",
               "activity_crosswalk_chain")
LIVE_RECORDS = tuple(RECORDS)
_LIVE_ONLY_WHY = {
    "assurance_finding_raised": "made only after a run",
    "assurance_finding_resolution": "made only after a run",
    "assurance_conclusion": "made only after a run",
    "activity_series_key": "it enrols activities in period-over-period screening, which "
                           "no run computes",
}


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


def _declared_now(declaration: str):
    """The SQL predicate "this activity carries `declaration` now". A blank string is no
    declaration, as the engine reads it (`if a.scope:`)."""
    from ..models import ActivityRecord as A

    def _text(col):
        return and_(col.isnot(None), col != "")
    return {
        "scope": lambda: _text(A.scope),
        "ghgp_category": lambda: A.ghgp_category.isnot(None),
        "entity": lambda: A.entity_id.isnot(None),
        "coverage_window": lambda: and_(_text(A.coverage_start), _text(A.coverage_end)),
        "series_key": lambda: _text(A.series_key),
        "crosswalk_chain": lambda: _text(A.crosswalk_chain),
    }[declaration]()


def _live_rows(db: Session, organisation_id: int, record: str) -> list:
    from ..models import (
        ActivityFinding, ActivityRecord, AssuranceEngagement, AssuranceFinding,
        Organisation, ReportingEntity, Scope3CategoryDeclaration,
    )
    if record == "binding_decision":
        return _binding_rows(db, organisation_id)
    if record in ACTIVITY_RECORDS:
        d = ACTIVITY_RECORDS[record]
        return db.query(getattr(ActivityRecord, f"{d}_actor"),
                        getattr(ActivityRecord, f"{d}_declared_at"),
                        getattr(ActivityRecord, f"{d}_actor_user_id")).filter(
            ActivityRecord.organisation_id == organisation_id, _declared_now(d)).all()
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


def _run_rows(db: Session, run, record: str, declarations: Optional[dict] = None) -> list:
    """The judgements a RUN rests on, read where possible from what the run froze.
    `declarations` is `_run_declaration_rows(db, run)`, passed to read the lines once."""
    from ..models import Organisation, ReportingEntity, RunEntityBoundary, RunScope3Declaration
    if record == "binding_decision":
        return _binding_rows(db, run.organisation_id, _run_activity_ids(db, run))
    if record in ACTIVITY_RECORDS and record in RUN_RECORDS:
        if declarations is None:
            declarations = _run_declaration_rows(db, run)
        return list(declarations[ACTIVITY_RECORDS[record]].values())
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


# --- activity declarations: frozen onto the run's own lines --------------------------------

_DECLARED_GHGP_SOURCES = ("explicit", "conflict_non_scope3", "invalid_explicit")
# Every declaration that reaches a figure now names its decider, so a v3 statement leaves
# nothing here; the key stays because a statement without it is unreadable (fails closed).
_NOTHING_UNCAPTURED_WHY = (
    "Nothing a run rests on goes unrecorded: an activity's declared scope, GHGP category, "
    "entity, consumption window and classification chain are counted under by_record, "
    "one judgement per activity, with the principal that declared each. One declared "
    "before deciders were recorded counts there as no actor recorded, never as captured.")


def _not_captured() -> dict:
    return {"activities": 0, "why": _NOTHING_UNCAPTURED_WHY}


def _decider(activity, declaration: str) -> dict:
    return {"actor": getattr(activity, f"{declaration}_actor", None),
            "actor_user_id": getattr(activity, f"{declaration}_actor_user_id", None),
            "at": getattr(activity, f"{declaration}_declared_at", None)}


def line_declarers(activity, *, scope_source: str, ghgp_category_source: Optional[str],
                   window_used: bool) -> dict:
    """WHO made each declaration one line rests on, to freeze onto that line.

    Called by compute_co2e while it builds the line, from the same row it read the value
    from, so a value and its decider cannot come from two different moments. A line rests
    on: an explicit scope; a declared GHGP category the derivation read; an entity; a
    window that decided its period membership or proration (`window_used`); a declared
    classification chain. A declaration with no recorded decider is frozen as such — the
    key present, the actor None — and counts as NO_ACTOR.
    """
    rests = (("scope", scope_source == "explicit"),
             ("ghgp_category", ghgp_category_source in _DECLARED_GHGP_SOURCES),
             ("entity", activity.entity_id is not None),
             ("coverage_window", bool(window_used)),
             ("crosswalk_chain", bool(activity.crosswalk_chain)))
    return {decl: _decider(activity, decl) for decl, yes in rests if yes}


def _run_declaration_rows(db: Session, run) -> dict:
    """{declaration: {activity_id: (actor, at, user_id)}} for every declaration the run's
    lines rest on, from what the lines FROZE — so re-declaring or clearing after the run
    cannot change the run's verdict.

    FAILS CLOSED. A line whose own lineage shows it used a declaration (scope_source,
    ghgp_category_source, consolidation.entity_id, temporal_proration, crosswalk) counts
    it even when no decider was frozen with it, and then as NO_ACTOR — a line that lost
    its `declared_by` must not close the gap over the declaration it used.
    """
    from ..models import EmissionLineItem
    from .frozen import parse_detail
    out = {d: {} for d in ACTIVITY_RECORDS.values()}
    for aid, details in db.query(EmissionLineItem.activity_id, EmissionLineItem.details)\
            .filter(EmissionLineItem.run_id == run.id):
        if aid is None:
            continue
        d = parse_detail(details)
        frozen = d.get("declared_by")
        frozen = frozen if isinstance(frozen, dict) else {}
        used = {
            "scope": d.get("scope_source") == "explicit",
            "ghgp_category": d.get("ghgp_category_source") in _DECLARED_GHGP_SOURCES,
            "entity": (d.get("consolidation") or {}).get("entity_id") is not None,
            "coverage_window": d.get("temporal_proration") is not None,
            "crosswalk_chain": d.get("crosswalk") is not None,
        }
        for decl in used:
            if not (used[decl] or decl in frozen):
                continue
            who = frozen.get(decl)
            who = who if isinstance(who, dict) else {}
            out[decl][aid] = (who.get("actor"), who.get("at"), who.get("actor_user_id"))
    return out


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
    out = _assemble(by_record, _not_captured(),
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
    declarations = _run_declaration_rows(db, run)
    by_record, rows = _records(lambda k: _run_rows(db, run, k, declarations), RUN_RECORDS)
    out = _assemble(by_record, _not_captured(),
                    credential_issuance(db, run.organisation_id, rows))
    out.update({
        "run_id": run.id,
        "frozen_at": now,
        "journal_coverage": journal_coverage_of_run(db, run),
        "measured_live_only": [{"record": k, "label": RECORDS[k][0],
                                "why": _LIVE_ONLY_WHY[k]}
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

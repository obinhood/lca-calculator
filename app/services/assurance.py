"""Assurance readiness + engagement views (ISAE 3410 / ISO 14064-3 / ISSA 5000).

The immutable run's frozen lineage is the evidence base. Readiness maps the
run's own quality signals to the assurance criteria an assuror would test, so
"assurance-ready" is a checked claim, not a hope.
"""
import copy
import json
import re
from datetime import timedelta
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import func

from ..models import (
    CalculationRun, EmissionLineItem, AssuranceEngagement, AssuranceFinding, User,
)
from ..reports.summary import summary
from .assurance_standards import applicable_standards, run_period_start
from .boundary import boundary_edited_since_run
from .boundary_days import readiness_check
from .calc import credential_expired, parse_instant
from .frozen import parse_detail, parse_optional
from .run_coverage import coverage_blocker, coverage_shown


# --- the assuror's engagement token ----------------------------------------------------
#
# The product owner's policy: the token `grant_access` mints expires. Its lifetime is
# chosen at grant (default 180 days, at most 365), and a concluded engagement shortens it
# to the end of the period an assuror has to assemble the final engagement file.
ASSUROR_TOKEN_DEFAULT_DAYS = 180
ASSUROR_TOKEN_MAX_DAYS = 365

# ISSA 5000 (IAASB final pronouncement, November 2024), paragraph 72 requires the
# practitioner to assemble the final engagement file on a timely basis after the date of
# the assurance report. Its application material, A180, sets the limit: "ordinarily not
# more than 60 days after the date of the assurance report". ISQM 1 A83, as amended by
# ISSA 5000, gives the same 60 days for engagements under the ISAs, ISSAs and ISAEs (ISA
# 230 A21 for audits). Assembly is administrative, with no new procedures, but the assuror
# still reads the evidence to do it; past this window there is nothing left to read for.
#
# `concluded_at` stands in for the date of the assurance report. The platform does not
# record the report date: the tenant enters the opinion, so `concluded_at` is when the
# opinion was put on file here, which may be later than the date the report bears.
FINAL_FILE_ASSEMBLY_DAYS = 60

# Why `granted_by` is null. Only a grant made before grant_access recorded its principal
# can lack one; none is back-filled, because nobody knows who made it.
GRANTED_BY_UNKNOWN_REASON = (
    "Not recorded: granted before the platform recorded who grants assuror access "
    "(migration 834f66d3b500). Who granted it is unknown, not nobody; a new grant "
    "records the principal that makes it.")


def _granted_by(eng: AssuranceEngagement) -> dict:
    """Who granted the token, or null WITH the reason: never left out, never guessed."""
    actor = eng.access_granted_actor
    return {"granted_by": actor,
            "granted_by_unknown_reason": None if actor else GRANTED_BY_UNKNOWN_REASON}


def assuror_access(eng: AssuranceEngagement) -> Optional[dict]:
    """The assuror token's state. None if no token was ever granted.

    THE ONE PLACE it is decided. `_engagement_for_reader` admits the token only when this
    says `status == "live"`, and the engagement view and list show the same block, so the
    tenant reads exactly the rule that is enforced. `status` is one of:

      "live"     the token reads;
      "expired"  past its effective expiry (`expired` is True);
      "revoked"  the tenant ended it (`revoke_access`): when, and by whom.

    EVERY STATE SAYS WHO GRANTED THE TOKEN (`granted_by`, the principal grant_access
    recorded), a revoked one included: the revocation ends the grant, it does not erase
    its record. A grant made before that was recorded reads `granted_by: None` with
    `granted_by_unknown_reason`, never a guessed principal and never a missing key.

    A REVOKED BLOCK CARRIES NO `expired` AND NO EXPIRY. Revocation, not the clock, ended
    the token, and either value would mislead: `expired: False` reads as live, `expired:
    True` as expired. A revoked token's hash is cleared, so the revocation is read FIRST,
    or it would be reported as never granted; and it is read even if a hash is somehow
    present, so a revocation record alone refuses the token.

      effective expiry = the stored expiry, or, once the engagement is concluded, the
                         earlier of that and concluded_at + FINAL_FILE_ASSEMBLY_DAYS.

    Read when the token is used, never stored, so a conclusion shortens a token already
    issued. Either bound unreadable (or missing) gives NO effective expiry, which
    `credential_expired` reads as expired: NULL never means "never".
    """
    if eng.access_revoked_at is not None:
        return {"status": "revoked", "granted_at": eng.access_granted_at,
                **_granted_by(eng),
                "revoked_at": eng.access_revoked_at,
                "revoked_by": eng.access_revoked_actor}
    if not eng.access_token_hash:
        return None
    effective = parse_instant(eng.access_token_expires_at)
    if effective is not None and (eng.status == "concluded" or eng.concluded_at):
        concluded = parse_instant(eng.concluded_at)
        try:
            bound = (concluded + timedelta(days=FINAL_FILE_ASSEMBLY_DAYS)
                     if concluded is not None else None)
        except OverflowError:                   # a year-9999 stamp: unreadable, so closed
            bound = None
        effective = min(effective, bound) if bound is not None else None
    effective_at = effective.isoformat() if effective is not None else None
    expired = credential_expired(effective_at)
    return {
        "status": "expired" if expired else "live",
        "granted_at": eng.access_granted_at,
        **_granted_by(eng),
        "expires_at": eng.access_token_expires_at,
        "effective_expires_at": effective_at,
        "expired": expired,
    }


def grants_with_unrecorded_granter(db: Session, organisation_id: int) -> int:
    """This tenant's engagements whose assuror access was granted by nobody on record.

    For the export, which serves the raw columns: there a NULL `access_granted_actor` is
    also what a never-granted engagement carries, so the export says how many are the
    unknown kind and why. Read through `assuror_access`, the one place "granted" and
    `granted_by` are decided, never from the columns again.
    """
    engs = db.query(AssuranceEngagement).filter(
        AssuranceEngagement.organisation_id == organisation_id)
    states = (assuror_access(eng) for eng in engs)
    return sum(1 for s in states if s is not None and s["granted_by"] is None)


# --- what the external assuror is shown of WHO acted ------------------------------------
#
# The product owner's decision (9 December 2026, "Show role only"): the external assuror,
# reading with X-Assurance-Token, is shown the ROLE of the tenant person who did something,
# never their email. The tenant's own credentials keep reading `user:<email>`.
#
# THE ONE PLACE it is applied is `assuror_body`, and every body a route that admits the
# assuror returns passes through it (`main._reader_response`). It walks the whole body
# rather than naming fields, so a field added later inherits the rule. At render time
# only: nothing stored is rewritten, and neither route publishes a hash of its body.
#
# The role is the one the person's account holds NOW. The platform records who acted and
# when, never the role they held then, so a role shown here is not a claim about that time
# and the body says so (`role_basis`).
ROLE_BASIS = "current role; the role at the time is not recorded"
ROLE_LABELS = {"owner": "tenant owner", "admin": "tenant admin",
               "member": "tenant member", "auditor": "tenant auditor"}
# A person whose account is suspended (the leaver path) holds no role in the tenant now.
SUSPENDED_LABEL = "tenant user (account suspended)"
# `user:<email>` naming nobody on this tenant's user table: never a guessed role.
UNRESOLVED_LABEL = "tenant user (role not on record)"
# The non-person actors are facts about the act itself, not about anyone's current role:
# `token:<id>` is written only for a token acting with no named user (`Principal.actor`).
TOKEN_LABEL = "tenant API token (no named user)"
ORG_KEY_LABEL = "tenant organisation key"
ENGINE_LABEL = "engine"
# Under an actor key, a value outside the vocabulary is withheld, never passed through.
UNRECOGNISED_LABEL = "tenant credential (not recognised)"

ACTOR_NOTICE = {
    "shown_as": "role",
    "role_basis": ROLE_BASIS,
    "note": ("Who acted is shown as the role the person's account holds now, never as the "
             "person. The role they held when they acted is not recorded. Two acts shown "
             "with the same label may be one person or several, so this view cannot show "
             "whether the person who raised a finding also resolved it; two acts shown "
             "with different person labels in one response were made by different user "
             "accounts."),
    "labels": {
        **{label: f"a named person whose account now has the {role} role"
           for role, label in ROLE_LABELS.items()},
        SUSPENDED_LABEL: "a named person whose account is now suspended",
        UNRESOLVED_LABEL: "a named person this tenant's user records no longer resolve",
        TOKEN_LABEL: "an API token that acted with no named user",
        ORG_KEY_LABEL: "the tenant's organisation key, which names no person",
        ENGINE_LABEL: "the platform itself",
        UNRECOGNISED_LABEL: "a recorded actor of a form this view does not recognise",
    },
}

# Keys whose string value IS an actor, whatever it holds. `*_by` is not a rule: the
# readiness block carries `superseded_by: "ISSA_5000"`.
_ACTOR_KEYS = frozenset(("actor", "concluded_by", "raised_by", "resolved_by",
                         "granted_by", "revoked_by", "dispositioned_by", "created_by",
                         "issued_by"))
# Anywhere else, only a string that IS an actor in full: text that merely contains
# "user:" or "@" (a finding description, a file name) is the tenant's and is left alone.
_PERSON_ACTOR = re.compile(r"user:\S+@\S+")
_TOKEN_ACTOR = re.compile(r"token:[0-9]+")
# The one ENGINE sentence that ever embedded an actor. #150 wrote a hop pinned to a retired
# crosswalk version as "version <repr> of this organisation's own <A> -> <B> table was
# retired at <when> by <actor>: <why>. ...", and lines frozen before crosswalk xw-v5 keep
# those bytes as the hop's `unresolved_reason`. Only that actor is shown as its role: the
# version and the reason around it are the tenant's text. Matched from the start, the
# version as the repr() it was written with, so nothing the tenant typed is taken for the
# slot: quoted for a string, and bare for the number or boolean a chain's JSON pinned,
# which #150 took as it came (on SQLite 2025 matched version '2025', True version '1';
# 2026.5, 1e+20, -5 and inf were written too). A string's repr opens with a quote, which
# the bare form never holds, so the two cannot be confused. `<when>` is an ISO instant
# ending in a digit, so an xw-v5 sentence ("retired at <when>: <why>") never matches, even
# when the tenant's reason opens with "by ".
_ENGINE_PROSE_KEYS = frozenset(("unresolved_reason",))
_RETIRED_BY = re.compile(r"version (?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[^\s'\"]+) "
                         r"of this organisation's own [A-Z_]+ -> [A-Z_]+ table was retired "
                         r"at \S*[0-9] by ")
# An actor ended by the ": " that follows it there, when it names nobody on the user table.
# A person's address cannot be delimited by pattern (one may hold ':' or a space), so a
# person this tenant knows is matched against its own addresses first (_actor_opening).
_OTHER_ACTOR_OPENING = re.compile(r"(?:token:[0-9]+|org_key|engine|user:[^@]+@.+?)(?=: )",
                                  re.S)


def _is_actor_key(key) -> bool:
    return isinstance(key, str) and (key in _ACTOR_KEYS or key.endswith("_actor"))


def _is_person_id_key(key) -> bool:
    """A person's numeric id is a pseudonym, and the assuror is shown role only."""
    return isinstance(key, str) and (key == "user_id" or key.endswith("_user_id"))


def _is_actor_string(value) -> bool:
    return isinstance(value, str) and bool(_PERSON_ACTOR.fullmatch(value)
                                           or _TOKEN_ACTOR.fullmatch(value))


def actor_role_label(actor: str, people: dict) -> str:
    """The label an assuror is shown for one actor string. `people` maps each email on
    this tenant's user table to (role, status)."""
    if actor.startswith("user:"):
        person = people.get(actor[len("user:"):])
        if person is None:
            return UNRESOLVED_LABEL
        role, status = person
        if status != "active":
            return SUSPENDED_LABEL
        return ROLE_LABELS.get(role, UNRESOLVED_LABEL)
    if _TOKEN_ACTOR.fullmatch(actor):
        return TOKEN_LABEL
    if actor == "org_key":
        return ORG_KEY_LABEL
    if actor == "engine":
        return ENGINE_LABEL
    return UNRECOGNISED_LABEL


def _actor_opening(text: str, people: dict) -> Optional[str]:
    """The recorded actor `text` opens with, up to the ": " written after it, or None. A
    person of this tenant is matched by their own address, longest first, so neither that
    ':' nor a colleague whose address extends theirs is read as part of it."""
    for email in sorted(people, key=len, reverse=True):
        if text.startswith(f"user:{email}: "):
            return f"user:{email}"
    m = _OTHER_ACTOR_OPENING.match(text)
    return m.group(0) if m else None


def _prose_reduced(text: str, people: dict) -> str:
    """Engine prose with the actor it embedded shown as a role (see _RETIRED_BY)."""
    m = _RETIRED_BY.match(text)
    actor = _actor_opening(text[m.end():], people) if m else None
    if actor is None:
        return text
    return text[:m.end()] + actor_role_label(actor, people) + text[m.end() + len(actor):]


def _reduced(node, people: dict):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if _is_person_id_key(key):
                continue
            if _is_actor_string(key):
                key = actor_role_label(key, people)
                if key in out:          # two actors, one role: never merged silently
                    raise ValueError("an actor-keyed mapping reached the assuror's view "
                                     "and two of its actors share a role")
            if isinstance(value, str) and _is_actor_key(key):
                out[key] = actor_role_label(value, people)
            elif isinstance(value, str) and key in _ENGINE_PROSE_KEYS:
                out[key] = _prose_reduced(value, people)
            else:
                out[key] = _reduced(value, people)
        return out
    if isinstance(node, list):
        return [_reduced(v, people) for v in node]
    if _is_actor_string(node):
        return actor_role_label(node, people)
    return node


def assuror_body(db: Session, organisation_id: int, body):
    """`body` as the external assuror is shown it: every actor reduced to a role label,
    every person id dropped, and the basis of the roles stated (`actor_roles`).

    Returns a new structure; `body` and everything stored are left as they were. NULL
    stays NULL: an act with no recorded actor is not given one.
    """
    people = {email: (role, status) for email, role, status in db.query(
        User.email, User.role, User.status).filter(User.organisation_id == organisation_id)}
    out = _reduced(body, people)
    if isinstance(out, dict):
        out["actor_roles"] = copy.deepcopy(ACTOR_NOTICE)
    return out


# The one check about the boundary AS IT STANDS NOW. The evidence pack keeps it out of the
# run's stamp by this name (evidence_pack._as_computed).
BOUNDARY_CHECK = "boundary_unchanged_since_run"


def readiness_assessment(db: Session, run: CalculationRun) -> dict:
    """Map a run's quality signals to the assurance criteria (completeness,
    consistency, accuracy, traceability, reproducibility, data quality)."""
    s = summary(db, organisation_id=run.organisation_id, run_id=run.id)
    cov = s["coverage"]
    dq = s.get("data_quality") or {}

    # Traceability: every location line item carries a frozen factor id.
    loc_lines = db.query(EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run.id, EmissionLineItem.method == "location").all()
    n_lines = len(loc_lines)
    n_traceable = sum(1 for (d,) in loc_lines if parse_detail(d).get("factor_id"))

    checks = []

    def chk(name, ok, criterion, detail=""):
        checks.append({"check": name, "pass": bool(ok), "criterion": criterion,
                       "detail": detail})

    # A null share (0 of 0 records) is a refusal here as it is in every report's gate.
    chk("completeness", coverage_blocker(cov) is None and not s.get("partial"),
        "ISO 14064-3 / ISAE 3410 — complete organisational boundary, no silent exclusions",
        f"coverage {coverage_shown(cov)}; partial={bool(s.get('partial'))}")
    chk("no_excluded_activities",
        (run.unmapped or 0) == 0 and (run.unit_errors or 0) == 0
        and (run.data_errors or 0) == 0 and (run.gwp_mismatch or 0) == 0,
        "all activities calculated (excluded items would be a scope limitation)",
        f"unmapped={run.unmapped} unit_errors={run.unit_errors} "
        f"data_errors={run.data_errors} gwp_mismatch={run.gwp_mismatch}")
    chk("consistency_single_gwp", bool(run.gwp_set),
        "single GWP vintage applied consistently across the inventory", run.gwp_set)
    chk("reproducibility", not cov["stale"],
        "run is immutable and not superseded by later activity changes",
        f"stale={cov['stale']}")
    # A run that counted 40% of a venture since corrected to 90% was `ready` for an
    # unqualified opinion. Its own check, so an engagement concluded before it was asked reads
    # that a check was added, never that its run changed (`_verdict_drift`).
    edited = boundary_edited_since_run(db, run)
    chk(BOUNDARY_CHECK, bool(run.consolidation_fingerprint) and not edited,
        "GHG Protocol Ch. 3 — the run was consolidated under the boundary declared now",
        edited or ("edited=False" if run.consolidation_fingerprint else "cannot be "
                   "determined: the run froze no boundary fingerprint; recompute it"))
    chk(*readiness_check(db, run))
    chk("data_quality_quantified", bool(dq.get("has_data")),
        "quantified data-quality (ecoinvent pedigree) supporting the estimate",
        f"score={dq.get('emissions_weighted_score')}")
    # Scope 2 volume honesty. Frozen onto the run at calculation time, never re-derived
    # from the live instrument table: a filed run's verdict must not change because a
    # certificate was added or withdrawn afterwards.
    #
    # An UNEVALUATED run is not a passing run. A run frozen before this statement existed
    # that nonetheless applied contractual instruments has no verdict, and letting it
    # through is precisely the failure this check closes — a readiness gate that passes
    # over an absent figure. A run that applied none has nothing to over-declare.
    cov = (parse_detail(run.scope2_coverage_statement)
           if getattr(run, "scope2_coverage_statement", None) else None)
    s2 = s.get("scope2") or {}
    if cov:
        # `is False` on purpose: None means "could not be decided" (an unbounded
        # contractual instrument), and an undecided claim does not pass.
        s2_ok, s2_why = cov.get("over_declared") is False, cov.get("reason", "")
        # Nor does Scope 2 load whose carrier nothing identified, where a certificate or
        # the residual mix would price it as electricity (CC-05): the renderers' shared
        # gate blocks on it, and readiness is not looser than they are.
        from .instruments import unidentified_carrier_blocker
        carrier_blocker = unidentified_carrier_blocker(cov)
        if carrier_blocker:
            s2_ok, s2_why = False, carrier_blocker
    elif (s2.get("kwh_contractual") or 0.0) > 0:
        s2_ok, s2_why = False, ("run was frozen before the over-declaration check "
                                "existed and did apply contractual instruments — "
                                "recompute the run to obtain a verdict")
    else:
        s2_ok, s2_why = True, "no contractual instrument applied to this run"
    chk("scope2_declared_coverage_within_load", s2_ok,
        "GHG Protocol Scope 2 Guidance Ch. 4 — a contractual instrument covers at most "
        "the consumption matched to it; declaring more volume than was consumed "
        "overstates the market-based figure", s2_why)
    chk("traceability", n_lines > 0 and n_traceable == n_lines,
        "every reported figure traceable to source records and a pinned factor version",
        f"{n_traceable}/{n_lines} line items carry a frozen factor id")

    ready = all(c["pass"] for c in checks)
    # WHICH standard the engagement falls under is decided by the period being
    # assured, not by today's date: ISAE 3410 is withdrawn with effect from
    # 2026-12-15 and superseded by ISSA 5000. Resolving it here (from the run's own
    # frozen period link) keeps a historical run citing the standard that actually
    # governed it, instead of every past engagement silently restating itself the
    # moment the clock passes the cutoff.
    period_start = run_period_start(db, run)
    return {"ready": ready, "checks": checks,
            "assurance_standard": applicable_standards(period_start),
            "note": "Automated readiness against assurance criteria; does not constitute "
                    "assurance — an accredited assuror must perform the engagement."}


def _verdicts(readiness) -> dict:
    return {c["check"]: bool(c["pass"]) for c in (readiness or {}).get("checks", [])
            if isinstance(c, dict) and "check" in c}


def _verdict_drift(snapshot, live) -> bool:
    """True only where a check PRESENT AT CONCLUSION now answers differently."""
    if snapshot is None:
        return False
    was, now = _verdicts(snapshot), _verdicts(live)
    return any(name in now and now[name] != verdict for name, verdict in was.items())


def _checks_added(snapshot, live) -> list:
    if snapshot is None:
        return []
    return sorted(set(_verdicts(live)) - set(_verdicts(snapshot)))


def engagement_view(db: Session, eng: AssuranceEngagement,
                    include_owner_fields: bool = True) -> dict:
    run = db.get(CalculationRun, eng.run_id)
    findings = db.query(AssuranceFinding).filter(
        AssuranceFinding.engagement_id == eng.id).order_by(AssuranceFinding.id).all()
    materiality_t = (eng.materiality_pct / 100.0) * (run.total_co2e or 0.0) / 1000.0
    open_material = [f for f in findings if f.status == "open" and f.severity == "material"]

    live_readiness = readiness_assessment(db, run)
    # For a concluded engagement show the readiness FROZEN at conclusion, and flag
    # if the run has since drifted (so a reader isn't misled by a live recompute).
    snapshot = parse_optional(eng.readiness_snapshot)
    readiness_shown = snapshot if snapshot is not None else live_readiness
    ready_now = live_readiness["ready"]
    ready_permitted = ready_now and not open_material

    view = {
        "engagement": {
            "id": eng.id, "standard": eng.standard, "level": eng.level,
            "assuror_name": eng.assuror_name, "period_label": eng.period_label,
            "materiality_pct": eng.materiality_pct, "status": eng.status,
            "opinion": eng.opinion, "opinion_note": eng.opinion_note,
            "created_at": eng.created_at, "concluded_at": eng.concluded_at,
            # The authenticated principal that ENTERED the opinion. The assuror is shown it
            # too, as a role (`assuror_body`): the reader most entitled to know what kind
            # of tenant credential put an opinion on the file in their name. NULL =
            # concluded before attribution.
            "concluded_by": eng.concluded_actor,
            # The assuror token's STATUS, never its hash: when it was granted and by whom,
            # when it stops working and whether it already has, or who revoked it and
            # when. Shown to the assuror too, who is owed notice of when their own access
            # ends and, as with `concluded_by`, of what issued it (as a role).
            # None = never granted.
            "assuror_access": assuror_access(eng),
        },
        "run": {"id": run.id, "gwp_set": run.gwp_set,
                "total_co2e_tco2e": round((run.total_co2e or 0.0) / 1000.0, 6),
                "created_at": run.created_at},
        "materiality_tco2e": round(materiality_t, 6),
        "readiness": readiness_shown,
        "readiness_is_snapshot_at_conclusion": snapshot is not None,
        # Compared CHECK BY CHECK, over the checks that existed at conclusion.
        #
        # A run is immutable, so this field can only honestly mean "a check that was
        # applied then reaches a different verdict now". Comparing the two `ready`
        # booleans does not mean that: adding a check to this module flips the live
        # verdict and the field then reports that the RUN drifted, when what changed
        # was this code. The engagement is a filed record and that is a false claim
        # about it.
        "run_changed_since_conclusion": _verdict_drift(snapshot, live_readiness),
        # A check introduced after conclusion is not drift, but it is not nothing
        # either — the run was never assessed against it. Named rather than hidden.
        "readiness_checks_added_since_conclusion": _checks_added(snapshot, live_readiness),
        "findings": [{
            "id": f.id, "severity": f.severity, "status": f.status,
            "description": f.description, "line_item_id": f.line_item_id,
            "resolution_note": f.resolution_note, "created_at": f.created_at,
            "raised_by": f.raised_actor,
            "resolved_by": f.resolved_actor, "resolved_at": f.resolved_at,
        } for f in findings],
        "open_material_findings": len(open_material),
        "conclusion_gate": {
            "unqualified_permitted": ready_permitted,
            "reason": ("ready and no open material findings" if ready_permitted
                       else "readiness checklist failing and/or open material findings"),
        },
    }
    if not include_owner_fields:
        view["engagement"].pop("assuror_name", None)  # keep the assuror view lean
    return view

"""Data lifecycle: erasure, retention, tenant deletion and portability.

Until now nothing in this platform deleted anything. There was no DELETE, PUT or PATCH
on any of the 125 operations, no deletion path by API or by DBA, and the obvious manual
workaround fails on referential integrity. Two commercial consequences followed: a
processor DPA under GDPR Art. 28(3)(g) promises deletion or return of all personal data
on termination and we could not honour it, and an onboarding typo was permanent and
invisible because nothing could be read back or exported.

This module is the whole deletion surface. Every path that removes or erases tenant data
goes through here, so the reproduction contract is defended in ONE place rather than
re-argued at each call site.


THE DELETION POLICY, AND WHY IT IS SAFE
=======================================

The hard question is not how to delete a row. It is what deleting one does to a filed
calculation run that froze it. A run is the product's core claim: it must re-render
byte-identically years later, reading only what it froze. So before choosing a policy I
traced every reader of ActivityRecord reachable from a frozen-run renderer. Three facts
decide it.

**1. The staleness fingerprint does not hash the free text.**
``calc.activities_fingerprint`` hashes
``id:factor_id:quantity:unit:date:category:ghgp_category:entity_id:coverage_start:coverage_end``.
``description`` and ``source_file`` are not in it. Blanking those two fields therefore
leaves every existing run's fingerprint BIT-IDENTICAL — no filed run flips to "stale".
Deleting the row instead removes its id from the set and changes the fingerprint, so
every prior run silently starts reporting itself stale.

**2. The frozen-run renderers INNER JOIN the live activities table.**
``reports/secr.py`` joins ActivityRecord to EmissionLineItem to build the SECR / ESOS /
ESRS E1-5 kWh figure; ``services/evidence_pack.py`` does the same for transaction detail,
and takes its line count from that query. An inner join does not raise when the parent
row disappears — the row simply stops being returned. A hard delete would therefore make
a filed energy total silently FALL while the emissions total beside it, read from
``EmissionLineItem.co2e``, stayed exactly where it was. That is the renderer-disagreement
defect class, reached by deletion.

**3. For runs frozen before the category/unit/quantity freeze, the live row is the only copy.**
``secr.py`` reads ``_d["activity_category"] if "activity_category" in _d else _live_cat``
(and the same for unit and quantity). The ``in`` test rather than a truthiness test is
deliberate there. A run frozen before those keys existed has NO frozen fallback: delete
its activity and the energy figure is not merely un-joinable, it is unrecoverable.

So the policy has three verbs, because the data has three genuinely different
relationships to a filed disclosure:

================================  ==========================  ==============================
situation                         action                      why
================================  ==========================  ==============================
no run froze this activity        HARD DELETE                 nothing depends on it
>= 1 run froze it                 REDACT the free text        erases the personal data;
                                                              provably cannot move a figure
a run may have left it out, and   as if that run froze it,    a row is deleted only where
its record of what it left out    and the answer says which   no run is known to need it
cannot be read (exclusion_index)  and why                     AND none may
caller demanded a hard delete     REFUSE, 409, naming every   a refusal must say WHY; never
of a frozen activity              blocking run                silently downgrade to redact
================================  ==========================  ==============================

**Why redaction is honest and not a dodge.** Every figure a filed run renders comes from
``EmissionLineItem.co2e``, the frozen ``details`` blob, or quantity/unit/category/date —
all of which redaction leaves untouched. An emissions figure cannot be in the free text.
The reproduction contract over NUMBERS is kept exactly, and there is a test asserting the
fingerprint is unchanged.

What redaction does change is rendered FREE TEXT: the evidence pack puts
``activity.description`` into its transaction detail. A pack re-rendered after an erasure
will show the tombstone instead. That is unavoidable — Art. 17 erasure and "re-renders
byte-identically forever" are in genuine conflict for personal free text, and only one of
the two is a legal obligation. The honest resolution is NOT to claim a byte-identity we
no longer have; it is to make the change VISIBLE. The tombstone is self-describing
(``[redacted <ISO> - <reason>]``) so a reader sees "this was erased under an erasure
request" and never "this line never had a description". An absence that announces itself
is the cannot_determine doctrine applied to text.

**Consequences deliberately not hidden.**

* ``services/screening.py`` keys duplicate detection partly on ``description``, so a
  redacted row hashes differently and a FUTURE screening run may group it differently.
  Filed runs are unaffected: ``RunScreeningStatement`` freezes the verdict and
  ``screening_version`` is frozen on the run.
* ``upload_hash`` is KEPT. Erasing an activity does not let the same CSV be re-uploaded
  (the idempotency guard still returns 409). The hash is not personal data, and the
  ingestion event genuinely happened.
* ``resolver.auto_map_activity`` reads ``description``, but only when binding a factor.
  An already-bound row never re-resolves, so redaction cannot re-map anything.
* A HARD delete of an unfrozen activity can CLEAR a staleness warning. ``summary``
  computes ``stale`` by comparing the live activity fingerprint with the frozen one, so
  removing a row that was added AFTER a run returns the live set to what the run froze
  and the run correctly stops reporting itself stale. No disclosed figure moves, and the
  verdict is accurate — the run really does match current data again — but the direction
  is worth knowing, so it is pinned by
  ``test_hard_delete_can_clear_a_staleness_warning``. Redaction, the path a frozen row
  takes, cannot do even this: the fingerprint is byte-identical either way.


WHY THE TENANT-DELETE DOES NOT TRUST THE CASCADE
================================================

``delete_tenant`` neither relies on ON DELETE CASCADE (the models declare none) nor
hardcodes a table list that would rot. It classifies EVERY table in ``Base.metadata``
into one of three buckets and ``assert_tables_classified`` raises on any table it has
never heard of. A table added later fails the test suite instead of silently orphaning
its rows — the recurring defect in this codebase is a readiness verdict that passes over
something it never looked at, so the classification is exhaustive by construction.

Delete order is ``reversed(Base.metadata.sorted_tables)``: SQLAlchemy sorts parents
first, so reversed is children first, which is FK-safe without anyone maintaining an
order by hand. ``PRAGMA foreign_keys=ON`` is set on every SQLite connection
(``database.py``), so self-referential FKs (``removal_records.reverses_record_id``,
for one) are NULLed before that table's rows are deleted: a multi-row DELETE otherwise fails on the
row still referenced by its sibling.
"""
import json
import logging
from typing import Dict, List, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ..models import (
    ActivityRecord, Base, CalculationRun, EmissionLineItem, Organisation,
)
from .frozen import run_exclusions

# A local logger with no format of its own. If app/observability.py is present on the
# branch, swapping this one line to `observability.get_logger(__name__)` is the whole
# integration — the name is already in the `app.*` tree that module configures.
log = logging.getLogger("app.lifecycle")

# Reasons recorded on a redaction. Free-form strings are rejected at the API boundary so
# the tombstone cannot become a second free-text field carrying personal data.
REDACTION_REASONS = ("erasure_request", "retention", "correction", "tenant_deletion")

# The fields a redaction clears. EXACTLY the free text on the row, the two fields an
# ingestion path can put personal data into and the reason a person typed for a void, and
# deliberately nothing else: every other column on the row is either a number a filed run
# depends on, or a code with no personal content. That it was voided, when and by which
# credential stay, as who made each declaration on the row does.
#
# `description` carries employee names on commuting and business-travel lines and site
# contacts on supply lines; `source_file` carries uploaded filenames, which in practice
# carry names and employee ids. None is in activities_fingerprint().
REDACTED_FIELDS = ("description", "source_file", "void_reason")

# Columns that must NEVER leave the process, on any read path: list endpoints, exports,
# subject-access responses. One set, applied centrally, so a new serialiser cannot leak a
# credential by forgetting — same doctrine as models.factor_visible_to().
#
# Deliberately an exact-name set and NOT a regex over "hash|key|secret": `upload_hash`,
# `series_key`, `finding_key`, `entity_key`, `market_key` and `year_key` are ordinary
# business data a tenant needs back, and a pattern match would silently strip them from
# every export — losing the customer's own identifiers to protect nothing.
NEVER_SERIALISE = frozenset((
    "api_key_hash",            # organisations — the tenant credential
    "client_secret_hash",      # pact_clients — a partner's secret
    "token_hash",              # pact_tokens — a bearer token
    "access_token_hash",       # assurance_engagements — the assuror's access grant
    # pact_recipient_endpoints — a secret a PARTNER issued to this tenant. Encrypted, but
    # ciphertext is still a secret's worth of exposure if the key ever leaks with it.
    "client_secret_ciphertext",
))


def safe_row(mapping) -> dict:
    """One row as a plain dict with every credential column dropped."""
    return {k: v for k, v in dict(mapping).items() if k not in NEVER_SERIALISE}


# The tables erasure and retention actually reach: `activities` and its two children.
ERASURE_TABLES = ("activities", "activity_findings", "mapping_audit_events")


def erasure_scope() -> dict:
    """What an erasure or retention run covers, and what it does NOT.

    Declared in every success payload. Both operations act on activity records only —
    reporting entities, nature sites, financed positions, assurance engagements,
    product footprints and the rest are untouched. A payload that said only "retention
    applied" invited the reading that the whole inventory had aged out.

    The uncovered count is DERIVED from the table classification, not written down, for
    the same reason the delete order is: a hardcoded number silently stops being true
    the next time a tenant table is added.

    The MIXED_TENANCY tables are in it, named again under `own_rows_only`: they also hold
    platform reference rows, and only this organisation's own rows of them are meant.
    Derived from TENANT_DIRECT and TENANT_VIA alone, the list named the rows of the
    tenant's own crosswalk tables and contributed factors (crosswalk_mappings,
    factor_gas_masses) but not the tables and factors themselves.
    """
    all_tenant = set(TENANT_DIRECT) | set(TENANT_VIA) | set(MIXED_TENANCY)
    not_covered = sorted(all_tenant - set(ERASURE_TABLES))
    return {
        "tables_covered": list(ERASURE_TABLES),
        "tables_not_covered": not_covered,
        "tables_not_covered_count": len(not_covered),
        "own_rows_only": sorted(MIXED_TENANCY),
        "note": ("Erasure and retention act on activity records only. The tables listed "
                 "in tables_not_covered are NOT touched — use "
                 "DELETE /organisations/self to remove everything, or "
                 "GET /organisations/export to see the full set first. The tables "
                 "named in own_rows_only also hold the platform's reference data; in "
                 "them, only this organisation's own rows are meant."),
    }


def tombstone(at: str, reason: str, activity_id: int) -> str:
    """The text left in a redacted field. UNIQUE PER ROW, deliberately.

    Self-describing on purpose. An empty string or NULL would make an erased
    description indistinguishable from one that was never recorded, which is the
    silent-absence failure this platform treats as a defect everywhere else.

    The activity id is in the string because `source_file` is a BULK-MUTATION SELECTOR:
    four endpoints (/activities/coverage_window, /activities/entity,
    /activities/crosswalk_chain, /activities/series_key) accept
    `source_file=<name>` and UPDATE every matching row. A tombstone shared by a whole
    retention sweep would be a selector matching all of them at once, and three of the
    fields those endpoints set — entity_id, coverage_start, coverage_end — are in
    activities_fingerprint(), with entity_id also driving the consolidation share. A
    wrongly-wide bulk update there moves published figures.

    Per-row uniqueness removes that entirely: no two rows ever carry the same redacted
    value, so no redacted value can select a batch. (The converse is inherent to erasure
    and not fixable here: a filter on the ORIGINAL filename cannot match a row whose
    filename has been erased. That is what erasure means; `upload_hash` is deliberately
    retained so the provenance link to the upload survives without the name.)
    """
    return "[redacted {} - {} - activity {}]".format(at, reason, activity_id)


# --- THE shared rule --------------------------------------------------------------------

def _could_have_covered(db: Session, run, activities) -> List[ActivityRecord]:
    """Those of `activities`, all of the run's organisation, that `run` could have covered
    when it was computed: not voided before it, and in its period by calc.covered_by, which
    keeps a row whose date cannot be read.

    A window decides that in place of the date, and one may be declared after the run. The
    stamp of the last declaration tells: declared before the run, it is the window the run
    read; declared since, or at a moment nobody recorded, what the run read is not known and
    the row counts. A moment that cannot be read is not before the run."""
    from .activity_void import _period
    from .calc import covered_by, parse_instant
    computed = parse_instant(run.created_at)

    def before_it(moment) -> bool:
        at = parse_instant(moment)
        return computed is not None and at is not None and at < computed

    rows = [a for a in activities if not before_it(a.voided_at)]
    covered = {a.id for a in covered_by(rows, _period(db, run))}
    return [a for a in rows if a.id in covered or (
        (a.coverage_start or a.coverage_end) and not before_it(a.coverage_window_declared_at))]


def exclusion_index(db: Session, organisation_id: int,
                    activities: Optional[List[ActivityRecord]] = None
                    ) -> Dict[int, List[dict]]:
    """{activity_id: [runs that froze it as an EXCLUSION, or may have]} for one organisation.

    A run freezes an activity in one of two ways, and only one of them leaves a line
    item. ``compute_co2e`` writes a per-activity exclusion register to ``run.notes`` —
    ``[{"activity_id": ..., "error": ...}]`` — for a negative quantity, an unconvertible
    unit, a missing quantity and the rest. Those activities produce NO EmissionLineItem,
    so a blocker check that only joins line items reports "no run froze this" and the
    row is hard-deleted, leaving the filed run's exclusion register pointing at an
    activity id that no longer resolves: a disclosure naming a record that does not
    exist.

    Built as an index rather than queried per activity because a retention sweep asks
    this of every row, and ``notes`` is a JSON blob — portable JSON querying across
    SQLite and PostgreSQL is not worth buying for this.

    A register that cannot be read, or holds an entry naming no activity, was taken for one
    that names nothing, and the row it names was hard-deleted. Which rows it names is not
    known, so every row that run could have covered is held by it, with `frozen_as` null and
    the reason in `frozen_as_note`. `activities` are the rows asked about, the organisation's
    own; without them all of its rows are read, and only where there is such a run.
    """
    from .erasure_record import FROZEN_AS_UNKNOWN
    index: Dict[int, List[dict]] = {}
    runs = db.query(CalculationRun.id, CalculationRun.created_at, CalculationRun.status,
                    CalculationRun.reporting_period_id, CalculationRun.notes,
                    CalculationRun.unit_errors, CalculationRun.data_errors,
                    CalculationRun.gwp_mismatch).filter(
        CalculationRun.organisation_id == organisation_id).all()
    for run in runs:
        held = {"run_id": run.id, "created_at": run.created_at, "status": run.status,
                "reporting_period_id": run.reporting_period_id, "frozen_lines": 0}
        left_out = run_exclusions(run)["exclusions"]
        named = [e for e in left_out or []
                 if isinstance(e, dict) and isinstance(e.get("activity_id"), int)]
        for entry in named:
            index.setdefault(entry["activity_id"], []).append({
                **held, "frozen_as": "exclusion", "exclusion_reason": entry.get("error")})
        if left_out is not None and len(named) == len(left_out):
            continue
        if activities is None:
            activities = db.query(ActivityRecord).filter(
                ActivityRecord.organisation_id == organisation_id).all()
        known = {entry["activity_id"] for entry in named}
        for a in _could_have_covered(db, run, activities):
            if a.id not in known:
                index.setdefault(a.id, []).append({
                    **held, "frozen_as": None, "frozen_as_note": FROZEN_AS_UNKNOWN})
    return index


def runs_freezing_activity(db: Session, activity_id: int,
                           exclusions: Optional[Dict[int, List[dict]]] = None
                           ) -> List[dict]:
    """THE definition of "a filed run depends on this activity". One rule, every path.

    Returns a row per run that froze this activity, newest first, with enough identity
    for a refusal to NAME what blocks it rather than just saying no.

    Every deletion path must consult this — single-record erasure, retention sweeps, and
    anything added later. The callers are pinned by tests/test_lifecycle.py, so a new
    deletion path that forgets it fails the suite rather than quietly breaking a filed
    disclosure. Same doctrine as models.factor_visible_to().

    A run freezes an activity TWO ways, and both count, as does a run that may have frozen
    it the second way and cannot say (`frozen_as` null, erasure_record.held_by):

      * as a LINE — any EmissionLineItem references it, whatever the method or scope.
        The SECR energy join and the evidence pack's transaction detail read location
        lines; a market line is just as frozen.
      * as an EXCLUSION — the run's frozen ``notes`` register names it as an errored or
        uncalculable record. No line item exists, but the run has filed a statement
        ABOUT that activity id, and its coverage counters were computed over it.

    Only counting lines decided the reproduction contract on half the picture. Pass
    `exclusions` (from exclusion_index) when asking about many activities at once; it is
    computed on demand otherwise.
    """
    rows = (db.query(CalculationRun.id, CalculationRun.created_at, CalculationRun.status,
                     CalculationRun.reporting_period_id,
                     func.count(EmissionLineItem.id))
            .join(EmissionLineItem, EmissionLineItem.run_id == CalculationRun.id)
            .filter(EmissionLineItem.activity_id == activity_id)
            .group_by(CalculationRun.id, CalculationRun.created_at,
                      CalculationRun.status, CalculationRun.reporting_period_id)
            .all())
    out = [{"run_id": r[0], "created_at": r[1], "status": r[2],
            "reporting_period_id": r[3], "frozen_lines": r[4],
            "frozen_as": "line"} for r in rows]

    if exclusions is None:
        activity = db.get(ActivityRecord, activity_id)
        exclusions = (exclusion_index(db, activity.organisation_id, [activity])
                      if activity is not None else {})
    seen = {r["run_id"] for r in out}
    for entry in exclusions.get(activity_id, []):
        # A run that BOTH lined and excluded the activity is already blocking; the line
        # is the stronger statement, so don't double-report it.
        if entry["run_id"] not in seen:
            out.append(entry)

    # Newest first, but a NULL created_at must not sort as newest — it sorts last, and
    # stays visible either way.
    out.sort(key=lambda r: (r["created_at"] is not None, r["created_at"] or ""),
             reverse=True)
    return out


def _own_activity(db: Session, organisation_id: int, activity_id: int) -> Optional[ActivityRecord]:
    """The caller's own activity, or None. Mirrors main._get_own_activity but returns
    None rather than raising, so the service stays free of HTTP concerns."""
    a = db.get(ActivityRecord, activity_id)
    if a is None or a.organisation_id != organisation_id:
        return None
    return a


# --- erasure ----------------------------------------------------------------------------

def redact_activity(db: Session, activity: ActivityRecord, reason: str, now: str,
                    commit: bool = True) -> dict:
    """Clear the free text, keep the row. Idempotent.

    Re-redacting an already-redacted row does NOT overwrite the original tombstone:
    the first erasure is the one that happened, and moving its timestamp forward would
    misreport when the personal data actually went. A row voided after it was redacted
    holds free text again, the void's reason, and that alone is cleared.
    """
    from .erasure_record import text_since_redaction
    voided_since = text_since_redaction(activity)
    if activity.redacted_at is not None and not voided_since:
        return {"action": "already_redacted", "activity_id": activity.id,
                "redacted_at": activity.redacted_at,
                "redaction_reason": activity.redaction_reason}
    mark = tombstone(now, reason, activity.id)
    cleared = []
    for field in (("void_reason",) if voided_since else REDACTED_FIELDS):
        # Stamp ONLY a field that actually held something. Stamping an empty one wrote
        # "[redacted ...]" over a NULL and made the evidence pack assert an erasure that
        # never happened — personal data reported as removed where none existed. That is
        # the absence-is-not-a-finding invariant inverted, and on an artefact whose whole
        # purpose is to be shown to an assuror a fabricated erasure record is worse than
        # no record at all. An empty field stays exactly as it was.
        if getattr(activity, field, None):
            cleared.append(field)
            setattr(activity, field, mark)
    if not voided_since:
        activity.redacted_at = now
        activity.redaction_reason = reason
    if commit:
        db.commit()
    log.info("activity redacted", extra={"fields": {
        "activity_id": activity.id, "organisation_id": activity.organisation_id,
        "reason": reason, "fields_cleared": cleared}})
    out = {"action": "redacted", "activity_id": activity.id,
           "redacted_at": activity.redacted_at,
           "redaction_reason": activity.redaction_reason, "fields_cleared": cleared}
    if not cleared:
        # `redacted_at` still records that the request was honoured — the row is now
        # guaranteed free of free text, which is true and auditable — but the reader is
        # told plainly that nothing had to be removed, so "redacted" is never mistaken
        # for "personal data was found here".
        out["nothing_to_redact"] = True
        out["note"] = ("the request was applied, but this record held no free text: "
                       "no field was overwritten and nothing was erased")
    return out


def _hard_delete_activity(db: Session, activity: ActivityRecord,
                          commit: bool = True) -> dict:
    """Remove an activity no run froze, plus the child rows that reference it.

    activity_findings and mapping_audit_events both carry a NOT NULL FK to activities,
    so they must go first or the DELETE fails under PRAGMA foreign_keys=ON.
    """
    from ..models import ActivityFinding, MappingAuditEvent
    aid = activity.id
    org_id = activity.organisation_id
    # The row first, on PostgreSQL: a mapping pass or a person's decision that wrote it and
    # has not committed holds it, and the journal DELETE below would miss the event it is
    # about to commit, then the row's DELETE wait for it and fail on the foreign key. Locked,
    # the delete waits, then deletes the journal as committed. SQLite drops the clause and
    # admits one writer: there the first DELETE below waits for the commit instead.
    db.query(ActivityRecord.id).filter(ActivityRecord.id == aid).with_for_update().all()
    findings = db.query(ActivityFinding).filter(
        ActivityFinding.activity_id == aid).delete(synchronize_session=False)
    events = db.query(MappingAuditEvent).filter(
        MappingAuditEvent.activity_id == aid).delete(synchronize_session=False)
    db.delete(activity)
    if commit:
        db.commit()
    log.info("activity hard deleted", extra={"fields": {
        "activity_id": aid, "organisation_id": org_id,
        "findings_deleted": findings, "audit_events_deleted": events}})
    return {"action": "deleted", "activity_id": aid,
            "findings_deleted": findings, "audit_events_deleted": events}


def erase_activity(db: Session, organisation_id: int, activity_id: int, *,
                   mode: str, reason: str, now: str) -> dict:
    """Erase one activity under the policy in this module's docstring.

    mode:
      auto    - hard delete if no run froze it or may have, else redact. The sane default.
      hard    - hard delete, or REFUSE with the blocking runs named.
      redact  - always redact, even when nothing froze it (erase the text, keep the row).

    Returns a dict carrying `action`; the caller maps that onto HTTP. `blocked` is the
    only action that is a refusal, and it always carries `blocking_runs`. Every success
    (`redacted`, `already_redacted`, `deleted`) carries `scope`, from erasure_scope().
    """
    if mode not in ("auto", "hard", "redact"):
        raise ValueError("mode must be auto, hard or redact")
    if reason not in REDACTION_REASONS:
        raise ValueError("reason must be one of {}".format(", ".join(REDACTION_REASONS)))

    # The organisation's write lock first, as a screen takes it before it reads: erased
    # while a screen wrote findings on it, the row was gone from under them. The erasure
    # waits for the screen, then deletes those findings with the row.
    from ..database import lock_organisation
    lock_organisation(db, organisation_id)
    activity = _own_activity(db, organisation_id, activity_id)
    if activity is None:
        return {"action": "not_found", "activity_id": activity_id}

    blockers = runs_freezing_activity(db, activity_id)
    from .erasure_record import hard_delete_refused, kept_row_note

    if mode == "redact":
        out = redact_activity(db, activity, reason, now)
        out["blocking_runs"] = blockers
    elif not blockers:
        out = _hard_delete_activity(db, activity)
    elif mode == "hard":
        # The refusal names what blocks it. A bare 409 would leave the caller with no
        # way to find out which disclosure they would have broken.
        log.info("hard delete refused", extra={"fields": {
            "activity_id": activity_id, "organisation_id": organisation_id,
            "blocking_runs": [b["run_id"] for b in blockers]}})
        return {
            "action": "blocked", "activity_id": activity_id,
            "blocking_runs": blockers,
            "reason": hard_delete_refused(blockers),
            "remedy": "mode=redact",
        }
    else:
        out = redact_activity(db, activity, reason, now)
        out["blocking_runs"] = blockers
        out["note"] = kept_row_note(   # only the erasure that happened
            out, blockers, voided=activity.voided_at is not None)

    # Declared once, at the one exit every success takes, rather than per outcome: a hard
    # delete and a row found already redacted each returned 200 without it.
    out["scope"] = erasure_scope()
    return out


def erase_hourly_load(db: Session, organisation_id: int, load_id: int, *,
                      reason: str, actor: str) -> dict:
    """Hard-delete one hourly load row of this organisation.

    The correction path for a meter-hour the hourly report withholds (stored twice, or
    held under two ids one may be a rewrite of) or cannot place (an hour_start it cannot
    read): no writer may overwrite such a row, because which one a new figure would
    replace is unknown, so the operator removes the wrong one by id. No calculation run
    freezes hourly load — the hourly Scope 2 report is computed live and nothing in
    compute_co2e reads it — so there is no redaction verb here: a delete cannot move a
    filed figure. `actor` is the request's Principal.actor: who deleted it is logged.
    """
    from ..models import HourlyLoad
    if reason not in REDACTION_REASONS:
        raise ValueError("reason must be one of {}".format(", ".join(REDACTION_REASONS)))
    row = db.query(HourlyLoad).filter(HourlyLoad.id == load_id,
                                      HourlyLoad.organisation_id == organisation_id).first()
    if row is None:
        return {"action": "not_found", "hourly_load_id": load_id}
    out = {"action": "deleted", "hourly_load_id": load_id, "reason": reason,
           "metering_point": row.metering_point, "hour_start": row.hour_start,
           "kwh": row.kwh}
    db.delete(row)
    db.commit()
    log.info("hourly load hard deleted", extra={"fields": {
        "hourly_load_id": load_id, "organisation_id": organisation_id, "reason": reason,
        "actor": actor}})
    return out


def erase_hourly_loads_of_meter(db: Session, organisation_id: int, metering_point: str,
                                *, reason: str, actor: str, from_hour=None,
                                before_hour=None) -> dict:
    """Hard-delete every hourly load row of one metering point of this organisation, or
    those whose hour starts in [from_hour, before_hour) (UTC-naive datetimes, either
    optional) — the correction for a meter stored under a wrong id, row by row otherwise.

    `metering_point` is required and matched exactly: there is no "every meter". With a
    range, a row whose hour_start cannot be read is not in it as far as anyone can tell,
    so it is kept and named (`kept_unreadable`) for erase_hourly_load. Logged with
    `actor`, the request's Principal.actor, and every id deleted.
    """
    from ..models import HourlyLoad
    from .hourly_time import _parse_hour
    if reason not in REDACTION_REASONS:
        raise ValueError("reason must be one of {}".format(", ".join(REDACTION_REASONS)))
    if not metering_point:
        raise ValueError("metering_point is required")
    rows = db.query(HourlyLoad).filter(
        HourlyLoad.organisation_id == organisation_id,
        HourlyLoad.metering_point == metering_point).order_by(HourlyLoad.id).all()
    if not rows:
        return {"action": "not_found", "metering_point": metering_point}
    doomed, unreadable = [], []
    for row in rows:
        if from_hour is None and before_hour is None:
            doomed.append(row)
            continue
        dt = _parse_hour(row.hour_start)
        if dt is None:
            unreadable.append(row.id)
        elif (from_hour is None or dt >= from_hour) and (
                before_hour is None or dt < before_hour):
            doomed.append(row)
    ids = [r.id for r in doomed]
    for row in doomed:
        db.delete(row)
    db.commit()
    log.info("hourly load rows of one metering point hard deleted", extra={"fields": {
        "organisation_id": organisation_id, "metering_point": metering_point,
        "reason": reason, "actor": actor, "deleted": len(ids), "hourly_load_ids": ids,
        "from_hour": from_hour.isoformat() if from_hour else None,
        "before_hour": before_hour.isoformat() if before_hour else None}})
    return {"action": "deleted", "metering_point": metering_point, "reason": reason,
            "deleted": len(ids), "ids": ids, "kept_unreadable": unreadable}


# --- retention --------------------------------------------------------------------------

# A period is a number of days a cutoff can be computed from: at most 100 years. Unbounded,
# 10**9 days was stored with a 200 and every preview of it was a 500 (timedelta refuses
# it; 2**31 does not fit a C int; 739973 days reaches back past 0001-01-01).
RETENTION_DAYS_MAX = 36500


def check_retention_days(days: int) -> int:
    """`days`, or ValueError naming the bound: the one rule the write, preview and apply
    share, so a period stored before the bound is refused with a remedy the API takes."""
    if not 1 <= days <= RETENTION_DAYS_MAX:
        raise ValueError(
            f"retention_days {days} is outside 1..{RETENTION_DAYS_MAX} (at most 100 "
            f"years): pass a period inside it, or set this organisation's period again "
            f"with POST /organisations/retention?retention_days=<1..{RETENTION_DAYS_MAX}>")
    return days


def _cutoff(retention_days: int, as_of: str) -> str:
    """The ISO date on/before which an activity is out of retention."""
    from datetime import date, timedelta
    from .calc import _parse_iso_date
    check_retention_days(retention_days)
    d = _parse_iso_date(as_of)
    if d is None:
        raise ValueError("as_of must be an ISO date (YYYY-MM-DD)")
    if isinstance(d, date):
        try:
            return (d - timedelta(days=retention_days)).isoformat()
        except OverflowError:
            raise ValueError(
                f"as_of {as_of} minus {retention_days} "
                f"day{'' if retention_days == 1 else 's'} is before 0001-01-01, the "
                f"earliest date a cutoff can be: pass a later as_of")
    raise ValueError("as_of must be an ISO date (YYYY-MM-DD)")


def retention_candidates(db: Session, organisation_id: int, retention_days: int,
                         as_of: str) -> dict:
    """Which activities fall outside retention, split by what CAN be done to them.

    This is the dry run's whole substance, and it is deliberately split rather than
    reporting one total: "we would touch 400 rows" hides that 380 of them can only be
    redacted because filed runs froze them. A preview that overstated what would be
    deleted would be as misleading as one that understated it.

    An activity with a NULL or malformed date is NEVER a candidate. It cannot be shown to
    be outside the window, and the honest answer to "is this older than N days" with no
    usable date is cannot_determine, not yes. Those rows are counted and reported so the
    silence is visible.
    """
    from .calc import _parse_iso_date
    from .erasure_record import held_by, text_since_redaction, unreadable_exclusions
    cutoff = _cutoff(retention_days, as_of)
    rows = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id).all()

    # Built once for the whole sweep rather than per row: the exclusion register lives in
    # each run's JSON `notes`, so asking per activity would re-read every run per row.
    exclusions = exclusion_index(db, organisation_id, rows)

    deletable, redactable, already, undated = [], [], [], []
    unsure: Dict[int, List[int]] = {}       # redactable only because a run cannot say
    for a in rows:
        if a.date is None or _parse_iso_date(a.date) is None:
            undated.append(a.id)
            continue
        if a.date >= cutoff:
            continue
        if a.redacted_at is not None and not text_since_redaction(a):
            already.append(a.id)
            continue
        froze, may_have = held_by(runs_freezing_activity(db, a.id, exclusions=exclusions))
        if froze or may_have:
            redactable.append(a.id)
            if not froze:
                unsure[a.id] = may_have
        else:
            deletable.append(a.id)

    return {
        "retention_days": retention_days, "as_of": as_of, "cutoff_date": cutoff,
        "activities_total": len(rows),
        "scope": erasure_scope(),
        "would_hard_delete": sorted(deletable),
        "would_redact": sorted(redactable),
        "already_redacted": sorted(already),
        "undated_skipped": sorted(undated),
        "counts": {
            "would_hard_delete": len(deletable),
            "would_redact": len(redactable),
            "already_redacted": len(already),
            "undated_skipped": len(undated),
        },
        "note": ("Rows with no usable date are skipped, never deleted: nothing shows them "
                 "to be outside the window. Rows a filed run froze are redacted, not "
                 "deleted, so those runs stay reproducible."),
        **unreadable_exclusions(unsure),
    }


def retention_apply(db: Session, organisation_id: int, retention_days: int,
                    as_of: str, now: str) -> dict:
    """Apply retention. Same split as the preview, then acted on.

    Recomputes the candidate set rather than taking it from the caller: a preview the
    client replayed later could act on a row a run has frozen in the meantime.
    """
    from .mapping_pass import hold_rows
    plan = retention_candidates(db, organisation_id, retention_days, as_of)
    exclusions = exclusion_index(db, organisation_id)
    # Every row it writes, locked first in id order, as the mapping pass locks its rows.
    # Locked as each write reached it, a delete's lock on a later row was held while the
    # redaction of an earlier one waited for a pass holding it: a deadlock on PostgreSQL.
    hold_rows(db, plan["would_hard_delete"] + plan["would_redact"])
    deleted, redacted = [], []
    for aid in plan["would_hard_delete"]:
        a = _own_activity(db, organisation_id, aid)
        if a is None:
            continue
        # Re-check under the shared rule: a run may have frozen this row since the plan
        # was computed, which turns a delete into a redaction.
        if runs_freezing_activity(db, aid, exclusions=exclusions):
            redact_activity(db, a, "retention", now, commit=False)
            redacted.append(aid)
        else:
            _hard_delete_activity(db, a, commit=False)
            deleted.append(aid)
    for aid in plan["would_redact"]:
        a = _own_activity(db, organisation_id, aid)
        if a is None:
            continue
        redact_activity(db, a, "retention", now, commit=False)
        redacted.append(aid)
    db.commit()
    log.info("retention applied", extra={"fields": {
        "organisation_id": organisation_id, "retention_days": retention_days,
        "as_of": as_of, "deleted": len(deleted), "redacted": len(redacted)}})
    out = {
        "retention_days": retention_days, "as_of": as_of,
        "cutoff_date": plan["cutoff_date"],
        "hard_deleted": sorted(deleted), "redacted": sorted(redacted),
        "undated_skipped": plan["undated_skipped"],
        "counts": {"hard_deleted": len(deleted), "redacted": len(redacted),
                   "undated_skipped": len(plan["undated_skipped"])},
        "scope": erasure_scope(),
    }
    if "unreadable_exclusions" in plan:
        out["unreadable_exclusions"] = plan["unreadable_exclusions"]
    return out


# --- tenant deletion --------------------------------------------------------------------

# Every table in Base.metadata, classified. See the module docstring for why this is
# exhaustive rather than a list of the ones someone remembered.
#
# TENANT_DIRECT: has its own organisation_id column.
TENANT_DIRECT = (
    "activities", "activity_findings", "api_tokens", "assurance_engagements",
    "carbon_credits", "cbam_goods", "calculation_runs", "deliverability_links",
    "emissions_targets", "financed_positions", "granular_certificates",
    "granular_certificate_withdrawals", "hourly_loads",
    "hourly_meters", "hourly_meter_revisions",
    "lca_assessments", "mapping_audit_events", "market_instruments", "nature_sites",
    "nature_targets", "pact_clients", "pact_footprint_holdings", "pact_outbound_events",
    "pact_recipient_endpoints", "pact_tokens", "product_footprints",
    "removal_records", "reporting_entities", "reporting_entity_corrections",
    "reporting_periods",
    "scope3_category_declarations", "taxonomy_activities", "users",
    "screening_passes",
)

# TENANT_VIA: no organisation_id of its own; reached through a parent that has one.
# (child table) -> (fk column on child, parent table, parent pk)
TENANT_VIA = {
    "assurance_findings": ("engagement_id", "assurance_engagements", "id"),
    "emission_line_items": ("run_id", "calculation_runs", "id"),
    # Per-gas masses follow their FACTOR's tenancy. The parent is the one MIXED table
    # here (see GLOBAL_REFERENCE below): the join to emission_factors.organisation_id
    # therefore removes the gas rows of factors THIS tenant contributed and leaves the
    # platform catalogue's gas rows — which is the same split delete_tenant applies to
    # the parent itself, so the two cannot disagree. Delete order is derived from the
    # FK graph, so these children go before their factors without a hand-kept list.
    "factor_gas_masses": ("factor_id", "emission_factors", "id"),
    # Rows of a crosswalk follow their TABLE's tenancy, by the same split: the join to
    # crosswalks.organisation_id reaches the rows of this tenant's own chart-of-accounts
    # tables and never a platform concordance's.
    "crosswalk_mappings": ("crosswalk_id", "crosswalks", "id"),
    "lca_items": ("assessment_id", "lca_assessments", "id"),
    "nature_impacts_dependencies": ("site_id", "nature_sites", "id"),
    "pact_delivery_attempts": ("outbound_event_id", "pact_outbound_events", "id"),
    "run_entity_boundary": ("run_id", "calculation_runs", "id"),
    "run_financed_lines": ("run_id", "calculation_runs", "id"),
    "run_removal_lines": ("run_id", "calculation_runs", "id"),
    "run_residual_mix_statements": ("run_id", "calculation_runs", "id"),
    "run_scope3_declarations": ("run_id", "calculation_runs", "id"),
    "run_screening_statements": ("run_id", "calculation_runs", "id"),
}

# GLOBAL_REFERENCE: platform data shared by every tenant, or the tenant row itself.
# Deleting any of these as part of a tenant wipe would damage other tenants.
#
# The MIXED_TENANCY tables are the subtle ones: MOSTLY global, but a non-NULL
# organisation_id row is that tenant's own — a factor it contributed (see
# models.factor_visible_to), or its own chart-of-accounts crosswalk (models.Crosswalk).
# Those rows ARE tenant data and are handled explicitly in delete_tenant, orphan_scan and
# export_tenant rather than by this classification, because the table is a mix.
GLOBAL_REFERENCE = (
    "cbam_benchmarks", "cbam_default_values", "crosswalks",
    "emission_factors", "fx_rates", "hourly_grid_intensities", "organisations",
    "price_indices", "residual_mix_rates",
)
MIXED_TENANCY = ("emission_factors", "crosswalks")


def assert_tables_classified(metadata) -> None:
    """Every table must be in exactly one bucket. Raises otherwise.

    This is the gate that cannot fail open. A table added later and classified nowhere
    makes this raise — and the test that calls it fail — instead of having its rows
    quietly survive a tenant deletion that reported success.
    """
    known = set(TENANT_DIRECT) | set(TENANT_VIA) | set(GLOBAL_REFERENCE)
    actual = set(metadata.tables.keys())
    unclassified = sorted(actual - known)
    if unclassified:
        raise AssertionError(
            "lifecycle.py does not classify these tables, so a tenant deletion would "
            "silently leave their rows behind: {}. Add each to TENANT_DIRECT, "
            "TENANT_VIA or GLOBAL_REFERENCE.".format(unclassified))
    stale = sorted(known - actual)
    if stale:
        raise AssertionError(
            "lifecycle.py classifies tables that no longer exist: {}".format(stale))
    overlap = (set(TENANT_DIRECT) & set(TENANT_VIA)) | \
              (set(TENANT_DIRECT) & set(GLOBAL_REFERENCE)) | \
              (set(TENANT_VIA) & set(GLOBAL_REFERENCE))
    if overlap:
        raise AssertionError("tables classified twice: {}".format(sorted(overlap)))


def _org_scoped_tables(metadata) -> List[str]:
    """Tenant tables in FK-SAFE DELETE ORDER (children first).

    Derived from metadata.sorted_tables, which puts parents first — so reversed is
    children first. Nobody maintains an order by hand, and a new FK reorders this
    automatically.
    """
    tenant = set(TENANT_DIRECT) | set(TENANT_VIA)
    return [t.name for t in reversed(metadata.sorted_tables) if t.name in tenant]


def _delete_where(metadata, table_name: str, organisation_id: int):
    """The DELETE statement selecting exactly this org's rows from one table."""
    t = metadata.tables[table_name]
    if table_name in TENANT_DIRECT:
        return delete(t).where(t.c.organisation_id == organisation_id)
    fk_col, parent, parent_pk = TENANT_VIA[table_name]
    p = metadata.tables[parent]
    inner = select(p.c[parent_pk]).where(p.c.organisation_id == organisation_id)
    return delete(t).where(t.c[fk_col].in_(inner))


def _count_where(db: Session, metadata, table_name: str, organisation_id: int) -> int:
    """How many rows this org still has in one table."""
    t = metadata.tables[table_name]
    if table_name in TENANT_DIRECT:
        stmt = select(func.count()).select_from(t).where(
            t.c.organisation_id == organisation_id)
    else:
        fk_col, parent, parent_pk = TENANT_VIA[table_name]
        p = metadata.tables[parent]
        inner = select(p.c[parent_pk]).where(p.c.organisation_id == organisation_id)
        stmt = select(func.count()).select_from(t).where(t.c[fk_col].in_(inner))
    return int(db.execute(stmt).scalar() or 0)


def _own_mixed_counts(db: Session, metadata, organisation_id: int) -> Dict[str, int]:
    """{MIXED_TENANCY table: this org's OWN rows in it}, for each table where it has any.

    THE count of those rows, read by delete_tenant's pre-deletion inventory and by
    orphan_scan's verdict. When only orphan_scan counted them, the inventory a deletion
    logs and returns as `rows_before` left out the tenant's own crosswalk tables and
    contributed factors, while `rows_deleted` beside it reported removing them. The
    platform's rows (organisation_id NULL) are reference data and never counted.
    """
    out: Dict[str, int] = {}
    for name in MIXED_TENANCY:
        t = metadata.tables[name]
        n = int(db.execute(select(func.count()).select_from(t).where(
            t.c.organisation_id == organisation_id)).scalar() or 0)
        if n:
            out[name] = n
    return out


def parent_id_snapshot(db: Session, organisation_id: int) -> Dict[str, List[int]]:
    """{parent table: this org's row ids}, captured BEFORE a deletion.

    The key to verifying a TENANT_VIA table. Those tables have no organisation_id of
    their own and are reached through a parent, so once the parent rows are gone the
    subquery that identifies "this org's children" matches nothing and the child count
    reads zero whether or not any child survived. Holding the parent ids lets the
    after-scan ask the only question that distinguishes the two: are there still rows
    pointing at ids that used to belong to this organisation?
    """
    md = Base.metadata
    parents = {spec[1] for spec in TENANT_VIA.values()}
    snapshot: Dict[str, List[int]] = {}
    for parent in sorted(parents):
        p = md.tables[parent]
        pk = next(spec[2] for spec in TENANT_VIA.values() if spec[1] == parent)
        snapshot[parent] = [
            int(r[0]) for r in db.execute(
                select(p.c[pk]).where(p.c.organisation_id == organisation_id))]
    return snapshot


def orphan_scan(db: Session, organisation_id: int,
                parent_ids: Optional[Dict[str, List[int]]] = None) -> dict:
    """Rows still attributable to this org, per table. Used to VERIFY a deletion.

    A tenant deletion is only done when this is empty. The point is not to trust that
    the delete statements covered everything — it is to re-count and find out.

    `parent_ids` (from parent_id_snapshot, taken before the deletion) is what makes the
    TENANT_VIA half of that verdict real. WITHOUT it those counts are computed through
    the live parent, which is itself deleted, so they are structurally zero and the
    verdict silently covered only 24 of 34 tenant tables while reporting on all of them.
    A verification that cannot observe the thing it verifies is worse than none, because
    its green result gets quoted — so the return now DECLARES its own coverage instead of
    leaving the reader to assume it.
    """
    md = Base.metadata
    remaining = {}
    unverifiable = []
    for name in _org_scoped_tables(md):
        if name in TENANT_VIA and parent_ids is not None:
            fk_col, parent, _pk = TENANT_VIA[name]
            ids = parent_ids.get(parent) or []
            t = md.tables[name]
            n = 0
            # Chunked: a tenant can have more parent ids than SQLite's variable limit.
            for i in range(0, len(ids), 500):
                n += int(db.execute(
                    select(func.count()).select_from(t).where(
                        t.c[fk_col].in_(ids[i:i + 500]))).scalar() or 0)
        elif name in TENANT_VIA:
            n = _count_where(db, md, name, organisation_id)
            unverifiable.append(name)
        else:
            n = _count_where(db, md, name, organisation_id)
        if n:
            remaining[name] = n
    remaining.update(_own_mixed_counts(db, md, organisation_id))
    org_rows = db.query(func.count(Organisation.id)).filter(
        Organisation.id == organisation_id).scalar() or 0
    scanned = _org_scoped_tables(md)
    return {
        "organisation_id": organisation_id, "remaining": remaining,
        "organisation_row_present": bool(org_rows),
        "clean": not remaining and not org_rows,
        "coverage": {
            # + the tenant's own rows of each MIXED_TENANCY table
            "tables_scanned": len(scanned) + len(MIXED_TENANCY),
            "tables_verified_directly": (len(scanned) + len(MIXED_TENANCY)
                                         - len(unverifiable)),
            # Named, not just counted: a reader must be able to see WHICH tables the
            # verdict could not speak for, rather than trusting a bare number.
            "tables_not_verifiable": sorted(unverifiable),
            "note": ("Tables listed in tables_not_verifiable are reached through a "
                     "parent that no longer exists, so their counts cannot distinguish "
                     "'no rows' from 'orphaned rows'. Pass parent_ids from "
                     "parent_id_snapshot(), taken before the deletion, to verify them."
                     if unverifiable else
                     "Every org-scoped table was counted against ids known to belong "
                     "to this organisation."),
        },
    }


def delete_tenant(db: Session, organisation_id: int, org_name: str, now: str) -> dict:
    """Delete an organisation and everything belonging to it. IRREVERSIBLE.

    FK-safe by construction (children first, order derived from the metadata), and
    verified rather than trusted: orphan_scan runs afterwards and the result carries its
    verdict, so a caller is never told "deleted" over rows that survived.
    """
    md = Base.metadata

    assert_tables_classified(md)

    # Both captured BEFORE anything is deleted, and both are load-bearing: the counts
    # are what the deletion must account for, and the parent ids are the only way the
    # after-scan can tell an emptied TENANT_VIA table from an orphaned one. The counts
    # include the tenant's own rows of each MIXED_TENANCY table, which it deletes too.
    before = {}
    for name in _org_scoped_tables(md):
        n = _count_where(db, md, name, organisation_id)
        if n:
            before[name] = n
    before.update(_own_mixed_counts(db, md, organisation_id))
    parent_ids = parent_id_snapshot(db, organisation_id)

    log.warning("tenant deletion starting", extra={"fields": {
        "organisation_id": organisation_id, "organisation_name": org_name,
        "confirmed_at": now, "rows_by_table": before}})

    # Self-referential FKs must be broken before the rows go: PRAGMA foreign_keys=ON
    # checks each row as it is deleted, so a row still referenced by a sibling in the
    # same multi-row DELETE fails. removal_records has two today (reverses_record_id and
    # stands_for_record_id); the loop finds any added later rather than naming them.
    self_refs = {}
    for name in _org_scoped_tables(md):
        t = md.tables[name]
        for fk in t.foreign_keys:
            if fk.column.table.name == name and fk.parent.nullable:
                self_refs.setdefault(name, []).append(fk.parent.name)
    for name, cols in self_refs.items():
        t = md.tables[name]
        if name in TENANT_DIRECT:
            where = t.c.organisation_id == organisation_id
        else:
            fk_col, parent, parent_pk = TENANT_VIA[name]
            p = md.tables[parent]
            where = t.c[fk_col].in_(
                select(p.c[parent_pk]).where(p.c.organisation_id == organisation_id))
        db.execute(update(t).where(where).values({c: None for c in cols}))

    deleted = {}
    for name in _org_scoped_tables(md):
        res = db.execute(_delete_where(md, name, organisation_id))
        if res.rowcount:
            deleted[name] = int(res.rowcount)

    # Factors this tenant contributed, and its own chart-of-accounts crosswalks, are
    # theirs and go with them. The global rows (organisation_id IS NULL) are platform
    # reference data and must survive — deleting them would break every other tenant.
    # No need to unbind anything first: the children (activities, factor_gas_masses,
    # crosswalk_mappings) are already deleted above, and another tenant's rows cannot
    # reference these — a contributed factor is visible only to its owner
    # (factor_visible_to), and a tenant crosswalk is resolved only for its owner
    # (crosswalk_tenant.select_table).
    for name in MIXED_TENANCY:
        t = md.tables[name]
        res = db.execute(delete(t).where(t.c.organisation_id == organisation_id))
        if res.rowcount:
            deleted[name] = int(res.rowcount)

    org = db.get(Organisation, organisation_id)
    if org is not None:
        db.delete(org)
    db.commit()

    verdict = orphan_scan(db, organisation_id, parent_ids=parent_ids)
    log.warning("tenant deletion complete", extra={"fields": {
        "organisation_id": organisation_id, "organisation_name": org_name,
        "rows_deleted": deleted, "clean": verdict["clean"],
        "remaining": verdict["remaining"]}})
    return {
        "organisation_id": organisation_id, "organisation_name": org_name,
        "confirmed_at": now,
        "rows_before": before, "rows_deleted": deleted,
        "verified_no_orphans": verdict["clean"],
        "remaining": verdict["remaining"],
        # The verdict declares what it was able to check, so "verified" is never taken
        # on trust. With the pre-deletion parent ids this covers every tenant table.
        "verification_coverage": verdict["coverage"],
        "irreversible": True,
    }


# --- portability ------------------------------------------------------------------------

# What a tenant export covers, in dependency order so an importer can replay it. Tables,
# not hand-written queries, so a column added later appears in the export without anyone
# remembering to add it — the same reason the delete plan is derived.
EXPORT_TABLES = (
    "reporting_periods", "reporting_entities",
    # What each entity stated before a correction, with who corrected it and why: the
    # entity's row holds only what it states now.
    "reporting_entity_corrections", "activities", "activity_findings",
    "mapping_audit_events", "calculation_runs", "emission_line_items",
    "run_entity_boundary", "run_scope3_declarations", "run_screening_statements",
    "run_residual_mix_statements", "run_financed_lines", "run_removal_lines",
    "scope3_category_declarations", "assurance_engagements", "assurance_findings",
    "emissions_targets", "carbon_credits", "removal_records", "market_instruments",
    "granular_certificates", "hourly_loads", "deliverability_links",
    # The certificates withdrawn as registered in error: what each was, who withdrew it and
    # why. Their rows are gone, so this is the only record of them.
    "granular_certificate_withdrawals",
    # The meters the tenant declared it has: what its hourly coverage is judged against.
    "hourly_meters",
    # Every change to those registrations, with who made it: the register is read live, so
    # this is the only record of what it said before a correction.
    "hourly_meter_revisions",
    "financed_positions", "product_footprints", "nature_sites",
    "nature_impacts_dependencies", "nature_targets", "lca_assessments", "lca_items",
    "taxonomy_activities", "cbam_goods", "pact_clients",
    # What was sent to which partner, and every attempt to send it. The tenant's own
    # record of disclosure: the payloads are its published footprints, and the attempts
    # carry no credential (see models.PactDeliveryAttempt).
    "pact_outbound_events", "pact_delivery_attempts",
    # Which partner was handed which published footprint, and when first: the rest of the
    # tenant's record of disclosure, and who a PublishedEvent goes to. No credential.
    "pact_footprint_holdings",
    # Per-gas masses of the factors this tenant CONTRIBUTED. Exported rather than
    # excluded: the rows under own_emission_factors are incomplete without them — an
    # F-gas or refrigerant factor has NO column-backed mass at all, so exporting the
    # factor alone would hand a churning customer a row whose emissions cannot be
    # reproduced. The TENANT_VIA join scopes this to their own factors; the platform
    # catalogue's gas rows are reference data and stay out, exactly as its factors do.
    "factor_gas_masses",
    # The rows of the tenant's OWN chart-of-accounts crosswalks (the tables themselves are
    # under own_crosswalks), each naming who added it. Scoped by the TENANT_VIA join, so a
    # platform concordance's rows stay out, as the platform tables do.
    "crosswalk_mappings",
    # Each screen the tenant ran: when, at what materiality, over which data. What a run's
    # frozen screening statement was judged against (models.ScreeningPass).
    "screening_passes",
    # The tenant's own people. A churning customer must be able to see who had access and
    # with what role, and a data subject asking under Art. 15 is answered from here as
    # well as from `activities` — `users.email` and `users.name` are the only columns in
    # the schema that identify a person BY DESIGN rather than incidentally through free
    # text. No credential travels with them: tokens live in `api_tokens`, excluded below.
    "users",
)

# pact_tokens is deliberately NOT exported: the rows are bearer credentials, and an
# export file is copied, mailed and left in buckets. Their absence is stated in the
# payload rather than left for the reader to notice.
EXPORT_EXCLUDED = {
    "pact_tokens": "bearer tokens are credentials, not inventory data",
    # Same reason, and the same doctrine as `pact_tokens`. The hash alone could not be
    # replayed, but an export naming every live credential, its scope and its expiry is a
    # map of the tenant's attack surface, and `NEVER_SERIALISE` would strip the hash
    # while leaving that map intact. The row is excluded whole instead.
    "api_tokens": ("API tokens are credentials, not inventory data; see the users "
                   "export for who had access"),
    # A secret a partner issued to this tenant, plus the URL and client id it unlocks.
    # NEVER_SERIALISE would strip the ciphertext, but the rest is half a credential and the
    # address it opens, so the row is excluded whole — the `api_tokens` reasoning.
    "pact_recipient_endpoints": ("credentials a PACT partner issued to this tenant, and "
                                 "where they are used; see pact_clients for who the "
                                 "partners are"),
    "emission_factors": ("factors this tenant contributed are included under "
                         "own_emission_factors; the platform's global catalogue is "
                         "reference data, not tenant data"),
    "crosswalks": ("this tenant's own chart-of-accounts crosswalks are included under "
                   "own_crosswalks; platform concordances are reference data, not "
                   "tenant data"),
}


# THE TENANT'S ACCESS-CONTROL STATE, keyed by table: rows that describe WHO MAY ACT on
# this tenant rather than what was measured. ONE definition with two readers, so they
# cannot disagree:
#
#   * `main._register_list_endpoints` gates a list route on `require_tenant_admin` when
#     its model's table is here (`/users`, `/tokens`, `/pact/clients`);
#   * `export_tenant` withholds these tables from a principal that may not administer.
#
# Before they shared it, the list gate was a set of PATHS in main.py and the export was
# gated only on `current_org`. An auditor's read token was refused `GET /users` and
# `GET /pact/clients` and got both, whole, from `GET /organisations/export`.
#
# The outbox tables are here because their only other read path, `GET /pact/outbox`, is
# admin-only: it names every partner and why delivery to each failed. The same was true
# of the export, for any credential. `api_tokens` and `pact_recipient_endpoints` are here
# for the list gate and for completeness; the export already leaves them out for everyone
# (`EXPORT_EXCLUDED`).
#
# Each value is the reason the export gives when it withholds the table.
_WITHHELD = ("withheld from this credential, which may not administer the tenant; an "
             "owner's or admin's export includes it")
ADMIN_ONLY_TABLES = {
    "users": "who has access to this tenant and in which role: " + _WITHHELD,
    "api_tokens": "the tenant's issued credentials: " + _WITHHELD,
    "pact_clients": ("which PACT partners may read this tenant's published footprints, "
                     "and whether each grant is live: " + _WITHHELD),
    "pact_outbound_events": ("what was sent to which PACT partner, and why delivery "
                             "failed: " + _WITHHELD),
    "pact_delivery_attempts": "every attempt to deliver to a PACT partner: " + _WITHHELD,
    "pact_footprint_holdings": ("which PACT partner has been handed which published "
                                "footprint: " + _WITHHELD),
    "pact_recipient_endpoints": ("where, and as whom, PACT events are delivered: "
                                 + _WITHHELD),
}


def export_tenant(db: Session, organisation_id: int, now: str, *,
                  may_administer: bool) -> dict:
    """Everything this tenant owns, as plain JSON-able rows.

    Also the GDPR Art. 15 subject-access substrate: a data subject's rows live in
    `activities` (descriptions) and the site/commuting lines that reference them, so an
    Art. 15 request is answered by filtering this payload rather than by a second
    half-built export path.

    Rows are emitted column-for-column from the table metadata, so this cannot drift out
    of date as the schema grows.

    `may_administer` is REQUIRED and has no default. When it is False, the tables in
    `ADMIN_ONLY_TABLES` are left out of `data` and `counts`, and each is listed in
    `excluded` with its reason, so a partial export says that it is partial. An owner's
    or admin's export is unchanged.
    """
    md = Base.metadata

    assert_tables_classified(md)

    withheld = {} if may_administer else {
        name: reason for name, reason in ADMIN_ONLY_TABLES.items()
        if name in EXPORT_TABLES}

    from .export_floats import note as _non_finite_note, null_non_finite
    data: Dict[str, list] = {}
    counts: Dict[str, int] = {}
    non_finite: list = []
    for name in EXPORT_TABLES:
        if name in withheld:
            continue
        t = md.tables[name]
        if name in TENANT_DIRECT:
            stmt = select(t).where(t.c.organisation_id == organisation_id)
        else:
            fk_col, parent, parent_pk = TENANT_VIA[name]
            p = md.tables[parent]
            inner = select(p.c[parent_pk]).where(p.c.organisation_id == organisation_id)
            stmt = select(t).where(t.c[fk_col].in_(inner))
        rows = [safe_row(r._mapping) for r in db.execute(stmt.order_by(t.c.id))]
        non_finite += null_non_finite(name, rows)
        data[name] = rows
        counts[name] = len(rows)

    for name in MIXED_TENANCY:
        t = md.tables[name]
        own = [safe_row(r._mapping) for r in db.execute(
            select(t).where(t.c.organisation_id == organisation_id).order_by(t.c.id))]
        non_finite += null_non_finite(f"own_{name}", own)
        data[f"own_{name}"] = own
        counts[f"own_{name}"] = len(own)

    org = db.get(Organisation, organisation_id)
    org_row = safe_row(
        {c.name: getattr(org, c.name) for c in md.tables["organisations"].columns}
    ) if org is not None else None

    from .erasure_record import EXPORT_NOTE, redaction_counts

    notes = [
        "Credential columns are omitted ({}): they are secrets, not inventory, and "
        "an export file gets copied and mailed. The plaintext API key was never "
        "stored at all.".format(", ".join(sorted(NEVER_SERIALISE))),
        EXPORT_NOTE,
        "The platform's global emission factor catalogue is NOT included: it is "
        "reference data shared by every tenant. Figures already computed are "
        "reproducible from the frozen `details` on each emission line item.",
        "Platform classification concordances are NOT included either; the tenant's "
        "own chart-of-accounts crosswalks are, under own_crosswalks, with their rows "
        "in crosswalk_mappings.",
    ]
    # The columns are served as recorded, so a grant whose granter was never recorded and
    # an engagement never granted both carry a NULL `access_granted_actor`. Say which.
    from .assurance import GRANTED_BY_UNKNOWN_REASON, grants_with_unrecorded_granter
    unrecorded = (grants_with_unrecorded_granter(db, organisation_id)
                  if "assurance_engagements" in data else 0)
    if unrecorded:
        notes.append(
            f"assurance_engagements: {unrecorded} engagement(s) have an assuror access "
            "grant whose access_granted_actor is NULL. " + GRANTED_BY_UNKNOWN_REASON)
    if non_finite:
        notes.append(_non_finite_note(non_finite))
    if withheld:
        notes.append(
            "This export is PARTIAL. The credential that requested it may not administer "
            "the tenant, so the tenant's access-control state is withheld ({}); each is "
            "listed under `excluded`. An owner's or admin's export includes them."
            .format(", ".join(sorted(withheld))))

    return {
        "export_version": 1,
        "exported_at": now,
        "organisation": org_row,
        "counts": counts,
        **redaction_counts(db, organisation_id),     # redacted_activities, erased_activities
        "excluded": {**EXPORT_EXCLUDED, **withheld},
        "notes": notes,
        "data": data,
    }


def export_json(db: Session, organisation_id: int, now: str, *,
                may_administer: bool) -> str:
    """The export as a JSON string, keys sorted so two exports of unchanged data are
    byte-identical and can be diffed."""
    return json.dumps(export_tenant(db, organisation_id, now,
                                    may_administer=may_administer),
                      sort_keys=True, default=str, indent=2)


# --- read-back --------------------------------------------------------------------------

def paginate(query, limit: int, offset: int) -> dict:
    """One page plus whether more remain.

    Deliberately the same shape as services/pact_host.list_footprints — limit/offset in,
    rows + has_more + next_offset out — so every list endpoint in the platform answers
    the "is there more?" question the same way.

    Counts with COUNT(*) rather than len() on a fetched list: these tables grow to the
    size of an upload, and materialising all of them to serve 50 rows is the bug
    pagination exists to avoid.
    """
    total = query.order_by(None).count()
    rows = query.limit(limit).offset(offset).all()
    return {"rows": rows, "total_matched": total,
            "has_more": (offset + limit) < total,
            "next_offset": offset + limit}

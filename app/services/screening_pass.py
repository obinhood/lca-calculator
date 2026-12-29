"""Screening passes: what each screen looked at, and whether a run's data is what it saw.

Two audit findings of December 2026 had one cause: the register remembered its findings
and nothing about the screens that produced them.

UNC-08. POST /activities/screen takes the preparer's materiality_pct and trivial floor,
used them for its own response, and then every other reader re-evaluated the ledger at
the 5% default: GET /activities/findings and, worse, the statement frozen onto the run,
so an exceedance at 1% vanished from the gate that reports it. The pass records the
thresholds, and screening.summary() and freeze_onto_run read them from it.

UNC-09. A run never screened, or computed after its data changed, froze a statement
identical to a clean screen's: no findings, no blocker, no warning, screened_at NULL
(screened_at was the newest finding's detection time, so a clean screen had none
either). Unknown read as clean. The pass records when it ran and a fingerprint of the
data it read; the run freezes that beside the fingerprint of the data it was computed
from; and screening.completeness() warns when there was no pass, or when they differ.

A warning, as the legacy branch gives for a run that predates screening, not a blocker:
the statement is still assessable, and it now says what it does not know. Statements
frozen before scr-v2 carry none of this and are read exactly as they were.

ONE READ, CHECKED AND HASHED. The pass fingerprinted the table with a second query after
the checks had run, so a row another request committed in between was in the pass and in
no check, and a run computed from it read as screened. The screen now reads its rows once
(screened_rows), checks those and hashes those (digest). The freeze had the same gap the
other way round: it hashed the data as it stood at the freeze, which another request can
have put back to the screened state after the run read it. It reads the data again, in a
session of its own (run_data), and gives a fingerprint only where calc's own rule, the
fingerprint the run froze of its activity set, says that read is the data the run was
computed from; elsewhere none, and the statement says it cannot tell.
"""
import hashlib
import json
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityRecord, ScreeningPass
from .activity_void import live

# Every activity column the screen reads: the checks' signatures and windows, and the
# bound factor its effects are costed with. A change to any of them can change a finding
# or its effect, so it makes the register stale; a change to a column the screen never
# reads (scope, mapping status, series key) does not.
SCREENED_COLUMNS = ("id", "entity_id", "category", "subcategory", "geo", "unit", "date",
                    "description", "quantity", "coverage_start", "coverage_end",
                    "factor_id")


def screened_rows(db: Session, organisation_id: int) -> list:
    """The organisation's activities as the screen reads them: SCREENED_COLUMNS in id
    order, from one column query, so they are the stored values whatever objects the
    session holds. The screen checks these rows and its pass hashes these rows. A voided
    row is in no run, so it is not among them, and a void after a pass changes the data
    from what that pass read."""
    cols = [getattr(ActivityRecord, c) for c in SCREENED_COLUMNS]
    return db.query(*cols).filter(ActivityRecord.organisation_id == organisation_id, live())\
        .order_by(ActivityRecord.id).all()


def digest(rows) -> tuple:
    """(row count, max id or None, sha256) over SCREENED_COLUMNS of `rows`, in id order:
    rows of screened_rows, or activities a session loaded, hashed alike."""
    rows = sorted(rows, key=lambda r: r.id)
    h = hashlib.sha256()
    for r in rows:
        h.update(json.dumps([getattr(r, c) for c in SCREENED_COLUMNS], default=str,
                            separators=(",", ":")).encode())
        h.update(b"\n")
    return len(rows), (rows[-1].id if rows else None), h.hexdigest()


def fingerprint(db: Session, organisation_id: int) -> tuple:
    """digest() of the organisation's activities as they are stored now."""
    return digest(screened_rows(db, organisation_id))


def record(db: Session, organisation_id: int, *, rows, now: str, materiality_pct: float,
           trivial_floor_pct: float) -> ScreeningPass:
    """The pass of a screen that checked `rows`. They are hashed, never a second read of
    the table: a row committed by another request in between would be in the fingerprint
    and in no check."""
    from .screening import SCREENING_VERSION
    count, top, dig = digest(rows)
    p = ScreeningPass(organisation_id=organisation_id, screened_at=now,
                      screening_version=SCREENING_VERSION,
                      materiality_pct=materiality_pct, trivial_floor_pct=trivial_floor_pct,
                      activities_screened=count, max_activity_id=top,
                      activities_fingerprint=dig)
    db.add(p)
    db.flush()
    return p


def run_data(db: Session, run) -> tuple:
    """(count, sha256) of the data `run` was computed from, as digest() gives them for the
    whole organisation; (None, None) where that cannot be told.

    Called at the freeze, inside the run's transaction. The run's session holds the
    activities the run read, with the values it read, so a query there hands those back,
    and a column query reads the data as it is now, which another request can have
    changed since the run read it, or changed back. So the data is read once more by a
    session of its own on the run's connection, which sees what the run's transaction
    wrote and what others committed, and is asked calc's own question: is the run's
    activity set (calc.activities_in_scope) still the one whose fingerprint the run froze?
    If not, the data changed while the run was computed, and nothing read now says which
    data it was. The set is answered from the rows just loaded (the session hands back the
    objects it holds), so the check and the hash are of one read."""
    from ..models import ReportingPeriod
    from . import calc
    db.flush()
    fresh = Session(bind=db.connection())
    try:
        rows = fresh.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == run.organisation_id, live()).order_by(
            ActivityRecord.id).all()
        period = (fresh.get(ReportingPeriod, run.reporting_period_id)
                  if run.reporting_period_id is not None else None)
        in_scope = calc.activities_in_scope(fresh, run.organisation_id, period)
        if calc.activities_fingerprint(in_scope) != run.activities_fingerprint:
            return None, None
        count, _, dig = digest(rows)
        return count, dig
    finally:
        fresh.close()


def latest(db: Session, organisation_id: int) -> Optional[ScreeningPass]:
    return db.query(ScreeningPass).filter(
        ScreeningPass.organisation_id == organisation_id).order_by(
        ScreeningPass.id.desc()).first()


def view(p: Optional[ScreeningPass]) -> Optional[dict]:
    if p is None:
        return None
    return {"id": p.id, "screened_at": p.screened_at,
            "screening_version": p.screening_version,
            "materiality_pct": p.materiality_pct,
            "trivial_floor_pct": p.trivial_floor_pct,
            "activities_screened": p.activities_screened,
            "max_activity_id": p.max_activity_id,
            "activities_fingerprint": p.activities_fingerprint}


def freeze_fields(p: Optional[ScreeningPass], count: Optional[int],
                  dig: Optional[str]) -> dict:
    """The statement columns that say which pass the ledger was judged against, and the
    count and fingerprint of the data the run was computed from (run_data)."""
    return {"screening_pass_id": p.id if p else None,
            "screened_at": p.screened_at if p else None,
            "activities_screened": p.activities_screened if p else None,
            "screened_fingerprint": p.activities_fingerprint if p else None,
            "activities_at_freeze": count, "fingerprint_at_freeze": dig}


def _filed_remedy(period_id: Optional[int]) -> str:
    """What the texts below ended with when runs were filed under them. The evidence pack
    hashes it, so it stays; it is served no longer, since its call names no GWP set (a run
    under AR5 was recomputed under AR6). A reader is given `again`, the shared remedy."""
    run = "POST /calculate/run" + (f"?reporting_period_id={period_id}"
                                   if period_id is not None else "")
    text = ("Screen with POST /activities/screen, then compute a new run with "
            f"{run}; this run's statement stays as it was frozen")
    if period_id is not None:
        text += (f". A frozen reporting period accepts no new run: once period {period_id} "
                 f"is frozen, this statement is the final record for it")
    return text


def statement_checks(db: Session, st, run, again, register) -> tuple:
    """(blockers, warnings, statement keys) a statement frozen from scr-v2 on adds. `again`
    is the run's `remedies.Recompute`."""
    from . import remedies
    remedy = _filed_remedy(run.reporting_period_id)
    blockers, verdict = _materiality(st, again, register, remedy)
    warnings, corrected_counted = remedies.GateTexts(), 0
    if st.uncorrected_unquantifiable:
        warnings.append(
            f"{st.uncorrected_unquantifiable} uncorrected finding(s) have an effect that "
            f"could not be wholly quantified: only the part that could is in the "
            f"accumulated total, so the true uncorrected effect is at least the stated "
            f"figure")

    def unscreened(says: str) -> None:
        warnings.refuse("unscreened", says, lambda: again("unscreened", register.screen()),
                        filed=f". {remedy}")
    if st.screening_pass_id is None:
        screened_against = None
        unscreened(
            "no screening pass was recorded for this organisation before this run was "
            "computed, so nothing states whether the activity data it was computed from "
            "was screened, and the register's findings, or their absence, say nothing "
            "about it")
    elif st.fingerprint_at_freeze is None:
        screened_against = None
        unscreened(
            f"the activity data changed while this run was being computed, so whether it "
            f"is the data the screening pass of {st.screened_at} read "
            f"({st.activities_screened} activities screened) cannot be determined, and the "
            f"register's findings, or their absence, may not describe it")
    elif st.screened_fingerprint != st.fingerprint_at_freeze:
        screened_against = False
        unscreened(
            f"activities were added, changed or deleted after the screening pass of "
            f"{st.screened_at} ({st.activities_screened} activities screened; "
            f"{st.activities_at_freeze} when this run was computed), so the register does "
            f"not describe the data this run was computed from")
    else:
        screened_against = True
        # The ledger counted every finding marked corrected as uncorrected
        # (screening.summary): the data is the data the pass found them in.
        corrected_counted = st.findings_corrected
        if corrected_counted:
            warnings.refuse(
                "corrected_counted",
                f"{corrected_counted} finding(s) marked corrected are counted as "
                f"uncorrected in the accumulated total: this run was computed from the "
                f"data the screening pass of {st.screened_at} found them in, so no "
                f"correction has reached it",
                lambda: again("corrected_counted", register.fix_rows(
                    lambda now: now["corrected_counted_as_uncorrected"],
                    lambda f: f.status == "corrected")),
                filed=f". Correct the activity data. {remedy}")
    return blockers, warnings, {
        "exceeds_materiality": verdict,
        "trivial_floor_pct": st.trivial_floor_pct,
        "screening_pass_id": st.screening_pass_id,
        "activities_screened": st.activities_screened,
        "activities_at_freeze": st.activities_at_freeze,
        # None, not False, when no pass was recorded or the run's data cannot be told:
        # unknown is never a no.
        "screened_against_run_data": screened_against,
        "corrected_counted_as_uncorrected": corrected_counted,
    }


def _materiality(st, again, register, remedy: str) -> tuple:
    """(blockers, verdict) of the materiality gate, from scr-v2: the stored exceedance read
    back through the shared rule. An exceedance is completeness()'s own blocker; one that
    cannot be determined blocks too, since a gate that passes over an unknown figure fails
    open."""
    from . import remedies
    from .screening_rules import materiality_verdict
    blockers = remedies.GateTexts()
    verdict = materiality_verdict(st.exceeds_materiality, st.uncorrected_unquantifiable)
    if verdict is not None:
        return blockers, verdict
    blockers.refuse(
        "materiality_unknown",
        f"whether the accumulated UNCORRECTED misstatement exceeds the "
        f"{st.materiality_pct}% materiality threshold ({st.materiality_kg:.1f} kgCO2e) "
        f"cannot be determined: {st.uncorrected_unquantifiable} uncorrected finding(s) "
        f"have an effect that could not be quantified, and the "
        f"{st.accumulated_uncorrected_effect_kg:.1f} kgCO2e that could does not exceed it "
        f"alone — ISAE 3410 para 51(b)",
        lambda: again("materiality_unknown", register.fix_rows(
            lambda now: now["exceeds_materiality"] is None,
            lambda f: not f.effect_quantifiable, unpriced=True)),
        # Filed naming an erasure, which leaves a row a run froze counted by the next.
        filed=f". GET /activities/findings names their rows: approve "
              f"a row's suggested factor (POST /mappings/{{activity_id}}/approve) or bind one "
              f"(POST /mappings/{{activity_id}}/override?factor_id={{factor_id}}), or erase a "
              f"row whose quantity or unit cannot be priced (DELETE /activities/"
              f"{{activity_id}}) and upload it corrected (POST /activities/upload_csv). "
              f"{remedy}")
    return blockers, None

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
"""
import hashlib
import json
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ActivityRecord, ScreeningPass

# Every activity column the screen reads: the checks' signatures and windows, and the
# bound factor its effects are costed with. A change to any of them can change a finding
# or its effect, so it makes the register stale; a change to a column the screen never
# reads (scope, mapping status, series key) does not.
SCREENED_COLUMNS = ("id", "entity_id", "category", "subcategory", "geo", "unit", "date",
                    "description", "quantity", "coverage_start", "coverage_end",
                    "factor_id")


def fingerprint(db: Session, organisation_id: int) -> tuple:
    """(activity count, max id or None, sha256) over SCREENED_COLUMNS, in id order.

    Read with one column query, so a screen and a later run hash the same stored values
    whatever objects a session happens to hold."""
    cols = [getattr(ActivityRecord, c) for c in SCREENED_COLUMNS]
    rows = db.query(*cols).filter(ActivityRecord.organisation_id == organisation_id)\
        .order_by(ActivityRecord.id).all()
    h = hashlib.sha256()
    for row in rows:
        h.update(json.dumps(list(row), default=str, separators=(",", ":")).encode())
        h.update(b"\n")
    return len(rows), (rows[-1].id if rows else None), h.hexdigest()


def record(db: Session, organisation_id: int, *, now: str, materiality_pct: float,
           trivial_floor_pct: float) -> ScreeningPass:
    from .screening import SCREENING_VERSION
    count, top, digest = fingerprint(db, organisation_id)
    p = ScreeningPass(organisation_id=organisation_id, screened_at=now,
                      screening_version=SCREENING_VERSION,
                      materiality_pct=materiality_pct, trivial_floor_pct=trivial_floor_pct,
                      activities_screened=count, max_activity_id=top,
                      activities_fingerprint=digest)
    db.add(p)
    db.flush()
    return p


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


def freeze_fields(db: Session, organisation_id: int, p: Optional[ScreeningPass]) -> dict:
    """The statement columns that say which pass the ledger was judged against and
    whether the run's data is the data it screened."""
    count, _, digest = fingerprint(db, organisation_id)
    return {"screening_pass_id": p.id if p else None,
            "screened_at": p.screened_at if p else None,
            "activities_screened": p.activities_screened if p else None,
            "screened_fingerprint": p.activities_fingerprint if p else None,
            "activities_at_freeze": count, "fingerprint_at_freeze": digest}


def statement_checks(st) -> tuple:
    """(warnings, statement keys) a statement frozen from scr-v2 on adds."""
    if st.screening_pass_id is None:
        screened_against = None
        warnings = [
            "no screening pass was recorded for this organisation before this run was "
            "computed, so nothing states whether the activity data it was computed from "
            "was screened, and the register's findings, or their absence, say nothing "
            "about it. Screen with POST /activities/screen, then recompute"]
    elif st.screened_fingerprint != st.fingerprint_at_freeze:
        screened_against = False
        warnings = [
            f"activities were added, changed or deleted after the screening pass of "
            f"{st.screened_at} ({st.activities_screened} activities screened; "
            f"{st.activities_at_freeze} when this run was computed), so the register does "
            f"not describe the data this run was computed from. Screen again with POST "
            f"/activities/screen, then recompute"]
    else:
        screened_against, warnings = True, []
    return warnings, {
        "trivial_floor_pct": st.trivial_floor_pct,
        "screening_pass_id": st.screening_pass_id,
        "activities_screened": st.activities_screened,
        "activities_at_freeze": st.activities_at_freeze,
        # None, not False, when no pass was recorded: unknown is never a no.
        "screened_against_run_data": screened_against,
    }

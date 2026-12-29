"""The coverage of a run's activity records: one rule, worded for what it found.

`coverage_pct` is the share of the run's activity records that were priced. Every
renderer refused a run below 100% with "resolve unmapped/errored activities or document
exclusions", re-deriving the rule seven times. No exclusion can be documented, and the
sentence named no activity and no call (`coverage_remedy`). A run over NO activity record published
0 of 0 as 0.0%, and the same sentence told an organisation that holds only financed
positions to resolve activities it does not have.

0 of 0 is not a low coverage; it is no activity data at all, so there is no share to
state: `coverage_pct` is null, and `coverage_pct_reason` says why (`coverage_share`). Every
Scope 1 and 2 figure these reports show (the Scope 3 statement's materiality terms
included) is then the absence of data, not a measured zero, so the run is still refused,
for that reason (`coverage_blocker`). A null read as a pass would be worse than the 0.0.
"""
from typing import Optional

from sqlalchemy.orm import Session

from .finite import apart

COVERAGE_NOT_MEASURED = (
    "the run holds no activity records (0 of 0), so activity-data coverage cannot be "
    "measured")
NO_ACTIVITY_RECORDS = (
    COVERAGE_NOT_MEASURED + " and the Scope 1 and 2 figures it shows are an absence of "
    "data, not a measured zero")


def coverage_share(calculated: int, total: int) -> dict:
    """`coverage_pct` as it is published. The reason is a key of a null share only, so the
    payload of every run that holds an activity record is what it always was.

    To two decimals, or to as many as it takes to be less than 100: a run that left out one
    row of 20,000 was published, and judged, as covering 100.0% of them."""
    if not total:
        return {"coverage_pct": None, "coverage_pct_reason": COVERAGE_NOT_MEASURED}
    return {"coverage_pct": float(apart(100.0 * calculated / total, 100.0, 2)[0])}


def was_rounded_up(pct: Optional[float]) -> bool:
    """Whether a share short of 100% was published as 100.0 before (evidence_pack's evp-v19)."""
    return pct is not None and pct < 100.0 == round(pct, 2)


def coverage_remedy(db: Session, run, memo: Optional[dict] = None) -> dict:
    """What covers every activity record: a key of a share below 100% or null only. The
    refusals below are worded from the payload, so it travels in it. `memo` as for
    `run_staleness`."""
    from .remedy_steps import left_out, no_data
    from .run_integrity import recompute_remedy
    total = run.total_activities or 0
    if total and (run.mapped or 0) >= total:
        return {}
    return {"coverage_remedy": recompute_remedy(
        db, run, select="run_id", memo=memo,
        first=lambda: (left_out if total else no_data)(db, run))}


def coverage_reason(cov: dict) -> dict:
    """The reason of a null share, for a payload that copies the share alone."""
    return {k: cov[k] for k in ("coverage_pct_reason",) if k in cov}


def coverage_shown(cov: dict, measured: str = "{pct}%") -> str:
    """The share in a sentence: `measured` filled in, or that there is none to state.

    `cov` is reports/summary.coverage's payload. A sentence that formatted the share
    itself would print "None%".
    """
    if cov["coverage_pct"] is None:
        return "not measured (0 of 0 activity records)"
    return measured.format(pct=cov["coverage_pct"], basis=cov.get("coverage_basis"))


def coverage_blocker(cov: dict) -> Optional[str]:
    """The refusal for the run's activity-data coverage, or None when it is complete.

    `cov` is reports/summary.coverage's payload.
    """
    if cov["coverage_pct"] is None:
        says = NO_ACTIVITY_RECORDS
    elif cov["coverage_pct"] < 100.0:
        says = (f"coverage is {cov['coverage_pct']}% (count-based): the run left "
                f"unmapped or errored activities out")
    else:
        return None
    return f"{says}. {cov['coverage_remedy']}" if "coverage_remedy" in cov else says

"""The coverage clause of a framework report's gate: one rule, worded for what it found.

`coverage_pct` is the share of the run's activity records that were priced. Every
renderer refused a run below 100% with "resolve unmapped/errored activities or document
exclusions", re-deriving the rule seven times. A run over NO activity record reports
0 of 0 as 0.0% (reports/summary.coverage), and the same sentence told an organisation
that holds only financed positions to resolve activities it does not have.

0 of 0 is not a low coverage; it is no activity data at all. Every Scope 1 and 2 figure
these reports show (the Scope 3 statement's materiality terms included) is then the
absence of data, not a measured zero, so the run is still refused, for that reason.
"""
from typing import Optional

NO_ACTIVITY_RECORDS = (
    "the run holds no activity records (0 of 0), so activity-data coverage cannot be "
    "measured and the Scope 1 and 2 figures it shows are an absence of data, not a "
    "measured zero — upload the period's activity data and recompute the run")


def coverage_blocker(cov: dict) -> Optional[str]:
    """The refusal for the run's activity-data coverage, or None when it is complete.

    `cov` is reports/summary.coverage's payload.
    """
    if cov.get("activities_total") == 0:
        return NO_ACTIVITY_RECORDS
    if cov["coverage_pct"] < 100.0:
        return (f"coverage is {cov['coverage_pct']}% (count-based) — resolve "
                f"unmapped/errored activities or document exclusions")
    return None

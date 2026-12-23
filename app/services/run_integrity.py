"""Run integrity: whether ONE run's total is a sound measurement of its own period.

Every claim the platform makes over a run rests on that run's total being the whole of
what it covers: a trajectory against a target, a neutrality verdict, a removals
statement, and each side of a difference between two runs. There are three ways it is
not, each a different fact with a different remedy:

  * PARTIAL — the run excluded activities it could not compute (no factor, a unit the
    factor cannot take, bad data, a GWP-vintage mismatch). Its total covers less than
    its own period by an amount nothing downstream can recover.
  * EMPTY — the run covered no activities at all. `partial` cannot see it (0 of 0 is not
    fewer than 0), and its 0 kg total is an absence of data, not a measured zero: read
    as a figure it is a 100% reduction, or a neutrality reached with a token credit.
  * STALE — the activity data the run covers changed after it was computed. A frozen
    total stays correct for what it froze; a claim made TODAY over it is not.

THE POINT OF THIS MODULE IS THAT THERE IS ONLY ONE OF IT. Before it, the SBTi trajectory,
SBTi V2 significance, ISO 14068 neutrality and the removals statement asked none of the
three, GRI, ESRS and SECR asked two of them of their own run, ISO 14064-2 asked two
others, the prior-period comparative a fourth combination, and `cross_run_gates` — every
reason two runs cannot be subtracted — asked none, so a partial base run reached a GRI
305-5 reduction unchallenged.

`live` separates the two kinds of question. Partial and empty are FROZEN properties of a
run and can never change. Stale is a comparison with today's data, so it is asked only
where a claim is made now: a frozen counterfactual (an ISO 14064-2 scenario, the earlier
run of a subtraction) is judged on the frozen questions alone.
"""
import math
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import CalculationRun, EmissionLineItem, ReportingPeriod

# The four buckets `compute_co2e` drops an activity into when it could not be computed.
EXCLUSION_BUCKETS = ("unmapped", "unit_errors", "data_errors", "gwp_mismatch")
# The statuses of a run that finished computing. Anything else ('pending') has no total.
FINISHED_STATUSES = ("complete", "complete_with_exclusions")


def excluded_lines(run) -> int:
    """How many of a run's activities landed in an exclusion bucket."""
    return sum(int(getattr(run, b, 0) or 0) for b in EXCLUSION_BUCKETS)


def exclusion_summary(run) -> str:
    """Which buckets, with counts — so a refusal says what to go and fix."""
    return ", ".join(f"{b}={int(getattr(run, b, 0) or 0)}" for b in EXCLUSION_BUCKETS
                     if int(getattr(run, b, 0) or 0))


def run_staleness(db: Session, run) -> dict:
    """Whether the activity data the run covers still matches what it froze.

    The ONE definition: `summary.coverage` publishes it and every gate below asks it, so
    the flag a reader sees and the gate that refuses can never disagree. A period-scoped
    run is compared with the same period-filtered activity set it was computed over. A
    run stamped under an older fingerprint scheme cannot be compared at all, which is
    `assessable: False` — not a pass, and not 'stale' either.
    """
    from .calc import FINGERPRINT_VERSION, activities_fingerprint, activities_in_scope
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id else None)
    acts_now = activities_in_scope(db, run.organisation_id, period)
    stored = run.activities_fingerprint or ""
    assessable = stored.startswith(f"{FINGERPRINT_VERSION}:")
    stale = (activities_fingerprint(acts_now) != stored) if assessable else False
    return {"assessable": assessable, "stale": stale, "activities_now": len(acts_now)}


def completeness_gate(run, *, label: str, quantity: str) -> Optional[str]:
    """Why the run's total does not cover the whole of its own period, or None.

    The status AND the counters, because either alone fails open: a 'pending' run has no
    exclusions yet because it has not finished, and a run whose every line was excluded
    has historically called itself 'complete'. `mapped < total_activities` is the
    summary's own `partial` flag, asked too so the two can never disagree.
    """
    if run.status not in FINISHED_STATUSES:
        return (f"the {label} run has status {run.status!r} — it has not finished "
                f"computing, so it has no total {quantity} can rest on")
    n = excluded_lines(run)
    total = int(run.total_activities or 0)
    if n or run.status != "complete" or int(run.mapped or 0) < total:
        detail = (f"{n} of its {total} activities were EXCLUDED ({exclusion_summary(run)})"
                  if n else f"only {int(run.mapped or 0)} of its {total} activities were "
                            f"computed (status {run.status!r})")
        return (f"the {label} run is PARTIAL — {detail}, so its total covers less than "
                f"its own period and {quantity} would report the missing lines as a "
                f"real figure. Fix the excluded activities and recompute the run")
    return None


def empty_run_gate(run, *, label: str, quantity: str) -> Optional[str]:
    """Why a run that covered no activities cannot carry a figure, or None."""
    if int(run.total_activities or 0) == 0:
        return (f"the {label} run computed over ZERO activities — its 0 kg total is an "
                f"absence of data, not a measured zero, so {quantity} would turn a data "
                f"gap into a result. Upload the period's activity data and recompute")
    return None


def currency_gate(db: Session, run, *, label: str, quantity: str) -> Optional[str]:
    """Why the run no longer describes the activity data it covers, or None."""
    st = run_staleness(db, run)
    if not st["assessable"]:
        return (f"the {label} run predates the current activity-fingerprint scheme, so "
                f"whether it still matches the activity data it covers cannot be "
                f"determined — recompute it (POST /calculate/run) before {quantity} "
                f"relies on it")
    if st["stale"]:
        return (f"the {label} run is STALE — the activity data it covers changed after it "
                f"was computed (now {st['activities_now']} activities against "
                f"{int(run.total_activities or 0)} at run time, or one was edited or "
                f"re-mapped), so {quantity} would rest on superseded figures. Recompute "
                f"the run (POST /calculate/run)")
    return None


def run_integrity_gate(db: Session, run, *, label: str, quantity: str,
                       live: bool = True) -> list:
    """EVERY reason the run's total is not a sound measurement of its own period, or [].

    `label` names the run in the caller's voice ("base", "current", "reporting");
    `quantity` names what would rest on it ("the trajectory"). With `live=False` only
    the frozen questions are asked — see the module docstring.
    """
    reasons = [completeness_gate(run, label=label, quantity=quantity),
               empty_run_gate(run, label=label, quantity=quantity)]
    if live:
        reasons.append(currency_gate(db, run, label=label, quantity=quantity))
    return [r for r in reasons if r]


# --- The base year, recomputed --------------------------------------------------------

def base_period_recomputation(db: Session, base_run) -> Optional[CalculationRun]:
    """The latest SOUND, CURRENT run of the base run's own reporting period computed after
    it, under the same GWP vintage — what the base year says today — or None.

    Sound and current by the gates above, so a recomputation that is itself partial or
    stale is never offered as the corrected base year. The same vintage, so the change it
    measures is the base year's data and not a choice of GWP set made for some other
    report. An unscoped base run has no period to recompute, so it has none.
    """
    if not base_run.reporting_period_id:
        return None
    later = (db.query(CalculationRun)
             .filter(CalculationRun.organisation_id == base_run.organisation_id,
                     CalculationRun.reporting_period_id == base_run.reporting_period_id,
                     CalculationRun.gwp_set == base_run.gwp_set,
                     CalculationRun.id > base_run.id)
             .order_by(CalculationRun.id.desc()).all())
    for r in later:
        if not run_integrity_gate(db, r, label="recomputed", quantity="the base year"):
            return r
    return None


#: The per-scope totals C8.3 tests: Scope 1, Scope 2 on both bases, and Scope 3.
_VARIATION_SCOPES = (("1", "location", "1"), ("2", "location", "2"),
                     ("2_market_based", "market", "2"), ("3", "location", "3"))


def _scope_totals_kg(db: Session, run) -> dict:
    rows = (db.query(EmissionLineItem.method, EmissionLineItem.scope,
                     func.sum(EmissionLineItem.co2e))
            .filter(EmissionLineItem.run_id == run.id)
            .group_by(EmissionLineItem.method, EmissionLineItem.scope).all())
    got = {(m, s): float(v or 0.0) for m, s, v in rows}
    return {key: got.get((method, scope), 0.0) for key, method, scope in _VARIATION_SCOPES}


def scope_variation(db: Session, base_run, recomputed) -> dict:
    """{scope: fractional change} from the base run to its recomputation.

    A scope that was zero and is still zero did not vary (0.0). One that was zero and is
    not has varied without bound: it is reported as `math.inf`, never as None — the C8.3
    trigger skips a None, and a base year that gained a whole scope must trigger.
    """
    a, b = _scope_totals_kg(db, base_run), _scope_totals_kg(db, recomputed)
    out = {}
    for key in a:
        if a[key] == 0.0:
            out[key] = 0.0 if b[key] == 0.0 else math.copysign(math.inf, b[key])
        else:
            out[key] = (b[key] - a[key]) / a[key]
    return out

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
run and can never change. Stale is a comparison with today's data, so it is asked where a
claim is made now — and a difference published today is one, on BOTH its runs: a stale
base or prior run is subtracted as superseded figures. Only a frozen counterfactual (an
ISO 14064-2 scenario) is judged on the frozen questions alone.

Each refusal names the call that clears it (`recompute_remedy`): the run's period and GWP
set, or the sound recomputation already on file and where to pass it. Where computing again
alone would say the same, the rows in the way are put right first (`remedy_steps`).
"""
import math
from typing import Callable, Optional, Union

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import (CalculationRun, EmissionLineItem, ReportingPeriod,
                      Scope3CategoryDeclaration)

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


def run_staleness(db: Session, run, *, memo: Optional[dict] = None) -> dict:
    """Whether the activity data the run covers still matches what it froze.

    The ONE definition: `summary.coverage` publishes it and every gate below asks it, so
    the flag a reader sees and the gate that refuses can never disagree. A period-scoped
    run is compared with the same period-filtered activity set it was computed over. A
    run stamped under an older fingerprint scheme cannot be compared at all, which is
    `assessable: False` — not a pass, and not 'stale' either.

    `memo`, for a caller asking it of many runs at once (a candidate list, a search for
    a recomputation): every run of one period covers the same activity set, so the set
    is read and fingerprinted once per period rather than once per run.
    """
    from .calc import FINGERPRINT_VERSION, activities_fingerprint, activities_in_scope
    key = (run.organisation_id, run.reporting_period_id)
    if memo is not None and key in memo:
        n_now, fp_now = memo[key]
    else:
        period = (db.get(ReportingPeriod, run.reporting_period_id)
                  if run.reporting_period_id else None)
        acts_now = activities_in_scope(db, run.organisation_id, period)
        n_now, fp_now = len(acts_now), activities_fingerprint(acts_now)
        if memo is not None:
            memo[key] = (n_now, fp_now)
    stored = run.activities_fingerprint or ""
    assessable = stored.startswith(f"{FINGERPRINT_VERSION}:")
    stale = (fp_now != stored) if assessable else False
    return {"assessable": assessable, "stale": stale, "activities_now": n_now}


def _unfinished(run) -> Optional[str]:
    """What the run's total leaves out of its own period, or None.

    The status AND the counters, because either alone fails open: a 'pending' run has no
    exclusions yet because it has not finished, and a run whose every line was excluded
    has historically called itself 'complete'. `mapped < total_activities` is the
    summary's own `partial` flag, asked too so the two can never disagree.
    """
    n = excluded_lines(run)
    total = int(run.total_activities or 0)
    if n:
        return f"{n} of its {total} activities were EXCLUDED ({exclusion_summary(run)})"
    if run.status != "complete" or int(run.mapped or 0) < total:
        return (f"only {int(run.mapped or 0)} of its {total} activities were computed "
                f"(status {run.status!r})")
    return None


def _empty(run) -> bool:
    return int(run.total_activities or 0) == 0


def completeness_gate(db: Session, run, *, label: str, quantity: str,
                      select: Optional[str] = None) -> Optional[str]:
    """Why the run's total does not cover the whole of its own period, or None. `select` as
    for `currency_gate`."""
    if run.status not in FINISHED_STATUSES:
        return (f"the {label} run has status {run.status!r} — it has not finished "
                f"computing, so it has no total {quantity} can rest on")
    left = _unfinished(run)
    if left is None:
        return None
    from .remedy_steps import left_out          # it reads the remedies here at load
    return (f"the {label} run is PARTIAL — {left}, so its total covers less than its own "
            f"period and {quantity} would report the missing lines as a real figure. "
            f"{recompute_remedy(db, run, select=select, first=lambda: left_out(db, run))}")


def empty_run_gate(db: Session, run, *, label: str, quantity: str,
                   select: Optional[str] = None) -> Optional[str]:
    """Why a run that covered no activities cannot carry a figure, or None."""
    if not _empty(run):
        return None
    from .remedy_steps import no_data
    return (f"the {label} run computed over ZERO activities — its 0 kg total is an "
            f"absence of data, not a measured zero, so {quantity} would turn a data "
            f"gap into a result. "
            f"{recompute_remedy(db, run, select=select, first=no_data(db, run))}")


def _nothing_measured(db: Session, run) -> bool:
    """Whether every line the run computed recorded a zero quantity.

    A line with no recorded quantity (a run frozen before the field) is not a zero, so it
    never counts as one. Nor does a run that evaluated a PCAF portfolio: its financed
    emissions are measured, outside the activity lines, and in the claim's gross.
    """
    from .frozen import parse_detail
    # A zero quantity computes a zero line, so a run with any non-zero total has a
    # non-zero quantity somewhere: answered without reading every frozen line.
    if any((v or 0.0) != 0.0 for v in (run.total_co2e, run.total_co2e_market,
                                       run.financed_co2e)):
        return False
    rows = (db.query(EmissionLineItem.details)
            .filter(EmissionLineItem.run_id == run.id).all())
    recorded = [parse_detail(d).get("quantity_as_recorded") for (d,) in rows]
    # No computed line is the empty-run gate's answer.
    return bool(rows) and all(isinstance(q, (int, float)) and q == 0 for q in recorded)


def zero_quantity_gate(db: Session, run, *, label: str, quantity: str) -> Optional[str]:
    """Why a run whose EVERY computed line recorded a zero quantity cannot carry a claim.

    Ingest keeps a 0 kWh row and asks for it to be verified as a real zero-consumption
    record (services.qa); the run computes it as 0 kg and counts it as computed, so the
    completeness and empty-run gates both pass. The 0.0 total is still a figure, and is
    published as one. What it cannot carry is a CLAIM — "neutral", a net after removals —
    which would then rest on nothing having been measured. Not part of
    `run_integrity_gate`: a vacant site's genuine zero is a fact about the period, and
    only a claim made over it needs something measured to make.
    """
    if not _nothing_measured(db, run):
        return None
    from .remedy_steps import zeros
    n = int(run.mapped or 0)
    again = recompute_remedy(db, run, select="run_id", first=zeros(db, run),
                             clears=lambda r: not _nothing_measured(db, r))
    return (f"every activity the {label} run computed ({n} of {n}) recorded a ZERO "
            f"quantity — ingest keeps such a row and asks for it to be verified as a real "
            f"zero-consumption record, so the run's 0 kg total is the sum of those zeros, "
            f"not a measured footprint, and {quantity} would rest on nothing having been "
            f"measured. If the zeros are real, the period has no emissions for {quantity} to "
            f"address; if they are not, the quantities are corrected first. {again}")


def _periods_of_its_dates(db: Session, period) -> list:
    """The organisation's reporting periods over exactly the dates of `period`, itself among
    them, by id. Only itself where a date of its own is open or names no day: two periods
    that do not say when they begin and end cannot be told to be one."""
    from .calc import _parse_iso_date

    def days(p):
        return _parse_iso_date(p.start_date or ""), _parse_iso_date(p.end_date or "")
    own = days(period)
    if None in own:
        return [period]
    return [p for p in db.query(ReportingPeriod).filter(
        ReportingPeriod.organisation_id == period.organisation_id).order_by(ReportingPeriod.id)
        if days(p) == own]


def next_period(db: Session, run) -> Optional[ReportingPeriod]:
    """The reporting period the run's next computation goes to: its own while that is open,
    and once it is frozen the latest open one over the same dates. None when there is none
    yet, or the run is of no period."""
    own = (db.get(ReportingPeriod, run.reporting_period_id)
           if run.reporting_period_id is not None else None)
    if own is None or not own.frozen:
        return own
    return next((p for p in reversed(_periods_of_its_dates(db, own)) if not p.frozen), None)


def run_call(params: list) -> str:
    listed = " and ".join([", ".join(params[:-1])] * (len(params) > 1) + params[-1:])
    return "POST /calculate/run" + (f" with {listed}" if listed else "")


def recompute_call(db: Session, run, *, what: str = "run", gwp_set: Optional[str] = None,
                   also: tuple = ()) -> str:
    """The computation that replaces `run`, as a clause naming the call: its reporting period
    and GWP set, and what a caller adds (`also`).

    A frozen period takes no new run (400), and nothing unfreezes one, so naming that call
    over a filed run named one the API refuses: the way there is another period over the same
    dates, which has a Scope 3 screen of its own. Once one is open it is the one named, and
    its screen only while a category is missing from it. The removals of the filed years are
    named while that one lacks them (`restated_removals.carry_steps`), each step a sentence
    of its own, and then the computation begins the last."""
    from .restated_removals import carry_steps
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id else None)
    gwp_set = gwp_set or run.gwp_set
    frozen, there = period is not None and period.frozen, next_period(db, run)
    params = [p for p in (
        f"reporting_period_id={there.id}" if there is not None
        else "its reporting_period_id" if frozen
        else f"reporting_period_id={run.reporting_period_id}" if run.reporting_period_id
        else "", f"gwp_set={gwp_set}" if gwp_set else "", *also) if p]
    call = run_call(params)
    if not frozen:
        return f"recompute the {what} ({call})"
    carry = [s[0].upper() + s[1:] for s in carry_steps(db, period, there)]
    if there is None:
        opened = (f"open another reporting period over the dates of period {period.id}, which "
                  f"is frozen and takes no new run (POST /reporting_periods)")
        screen = "declare its Scope 3 screen (POST /scope3/declarations)"
        if carry:
            return ". ".join([f"{opened}, and {screen}", *carry,
                              f"After that, compute it ({call})"])
        return f"{opened}, {screen} and compute it ({call})"
    declared = db.query(Scope3CategoryDeclaration.category).filter(
        Scope3CategoryDeclaration.organisation_id == run.organisation_id,
        Scope3CategoryDeclaration.reporting_period_id == there.id).count()
    where = (f"reporting period {there.id}, over the dates of period {period.id}, which is "
             f"frozen and takes no new run")
    screen = ["declare the rest of its Scope 3 screen (POST /scope3/declarations)"
              ] * (declared != 15)
    if carry:
        first = screen[0] if screen else carry.pop(0)
        begun = (f"go to {where}. {first}" if first.startswith("If ") else
                 f"in {where}, {first[0].lower()}{first[1:]}")
        return ". ".join([begun, *carry, f"After that, compute a run ({call})"])
    return f"in {where}, " + " and ".join([*screen, f"compute a run ({call})"])


def period_call(run) -> str:
    """For a run of no period, where one is asked for: none of its own can be named."""
    return (f"Compute a run of a period (POST /calculate/run with its reporting_period_id and "
            f"gwp_set={run.gwp_set}; POST /reporting_periods opens one)")


TARGET = "POST /targets"


def recompute_remedy(db: Session, run, *, select: Optional[str] = None,
                     first: Union[str, Callable, None] = None, gwp_set: Optional[str] = None,
                     also: tuple = (), clears=None, memo: Optional[dict] = None) -> str:
    """The step that replaces `run` with a run describing its data today — as a call a
    client can make, never "recompute" alone.

    A bare POST /calculate/run computes an UNSCOPED run under the default GWP set. For a
    run of a reporting period, or one under another GWP set, that is no recomputation of
    it: `base_period_recomputation` passes it over and the refusal comes straight back.
    So the call names the run's period and GWP set. `select` is the request parameter the
    caller chose the run through (base_run_id, comparative_run_id, run_id...). Once a
    sound, current recomputation is on file the remedy is to pass it there — computing
    another would change nothing.

    `TARGET` is for the base run of a target, which keeps the run it was set on.

    `first` is what must be put right before a new run says anything different (a clause:
    "state the missing fact (POST ...)"), or a function that reads it: a run computed again
    since needs none, and reading one can price thousands of rows. `gwp_set` and `clears` as
    for `base_period_recomputation`, `also` as for `recompute_call`, `memo` for a caller
    asking for several remedies of one run.
    """
    fresh = base_period_recomputation(db, run, gwp_set=gwp_set, clears=clears, memo=memo)
    if fresh is not None:
        use = (f"re-base the target on it (POST /targets with base_run_id={fresh.id})"
               if select == TARGET else f"pass {select}={fresh.id}" if select
               else f"use it in place of run #{run.id}")
        of = whose_dates(db, run, fresh)
        what = (f"recomputation of {of}" if gwp_set in (None, run.gwp_set)
                else f"run of {of} under {gwp_set}")
        text = f"Run #{fresh.id} is a sound, current {what} — {use}"
        return text + lacks_removals(db, run, fresh)
    first = first() if callable(first) else first
    said = ((f"{first}, then " if first else "")
            + recompute_call(db, run, gwp_set=gwp_set, also=also)
            + (", then re-base the target on the new run (POST /targets with its base_run_id)"
               if select == TARGET else
               f", then pass the new run as {select}" if select else ""))
    return said[0].upper() + said[1:]


def whose_dates(db: Session, run, fresh) -> str:
    """What `fresh`, the recomputation found for `run`, is a run of: a restatement of a frozen
    period is in another, and its report is under that period's name."""
    if fresh.reporting_period_id == run.reporting_period_id:
        return "the same period"
    return (f"the same dates, in reporting period {fresh.reporting_period_id} (period "
            f"{run.reporting_period_id} is frozen)")


def lacks_removals(db: Session, run, fresh) -> str:
    """What a text that offers `fresh` in place of `run` goes on to say where it is of another
    period and leaves out removals of the filed years: the warning its own reports print, and
    the way to one that counts them. "" where it leaves out none."""
    if fresh.reporting_period_id == run.reporting_period_id:
        return ""
    from .restated_removals import not_carried_warning
    text = not_carried_warning(db, fresh)
    return f". {text[0].upper()}{text[1:]}" if text else ""


def stale_run_blocker(db: Session, run, *, select: str = "run_id") -> str:
    """A report's refusal of its OWN run as stale (`summary.coverage`'s flag), with the
    call that clears it. Every report over one run asks it here: ten wrote "recompute
    first" or less, naming no period, no GWP set and nowhere to pass the result."""
    return ("run is STALE relative to current activity data — "
            + recompute_remedy(db, run, select=select))


def currency_gate(db: Session, run, *, label: str, quantity: str,
                  select: Optional[str] = None) -> Optional[str]:
    """Why the run no longer describes the activity data it covers, or None.

    `select` names the request parameter the run was chosen through, so the remedy can
    say where to pass its recomputation (`recompute_remedy`).
    """
    st = run_staleness(db, run)
    if not st["assessable"]:
        return (f"the {label} run predates the current activity-fingerprint scheme, so "
                f"whether it still matches the activity data it covers cannot be "
                f"determined, and {quantity} cannot rely on it until it is. "
                f"{recompute_remedy(db, run, select=select)}")
    if st["stale"]:
        return (f"the {label} run is STALE — the activity data it covers changed after it "
                f"was computed (now {st['activities_now']} activities against "
                f"{int(run.total_activities or 0)} at run time, or one was edited, "
                f"re-mapped or voided), so {quantity} would rest on superseded figures. "
                f"{recompute_remedy(db, run, select=select)}")
    return None


def boundary_gate(db: Session, run, *, label: str, quantity: str) -> Optional[str]:
    """Why the run's total is not one of the organisational boundary declared now, or None.

    A joint venture corrected from 40% to 90% left the run that had counted 40% of it
    neutral at 1,758.336 kg and its target on track; computed again the period is
    2,582.556 kg, neither neutral nor on track. The test and its words are the one shared
    rule, `boundary.boundary_edited_since_run`; this says which run, and what would rest
    on it. Nor is it a total of that boundary where the run counted an entity inside it on no
    day of the period (`boundary_days.refusal`), edited since or not.

    For a CLAIM made now over a run's total. Not part of `run_integrity_gate`, whose other
    callers have the question answered already: a disclosure asks it through
    `boundary.boundary_completeness`, and a pair of runs is asked whether the two froze one
    boundary (`boundary_comparable`). That pair test is silent when both froze the same
    outdated one, so a claim over two runs asks this of each.

    None also for a run that froze no boundary fingerprint. No claim passes on that: every
    such run is older than the current activity fingerprint, and `currency_gate` refuses it.
    """
    from .boundary import boundary_edited_since_run     # it reads the remedies here at load
    from .boundary_days import refusal
    why = [w for w in (boundary_edited_since_run(db, run), refusal(db, run)) if w]
    if not why:
        return None
    return f"the {label} run #{run.id} cannot carry {quantity}: {'; and '.join(why)}"


def run_integrity_gate(db: Session, run, *, label: str, quantity: str,
                       live: bool = True, select: Optional[str] = None) -> list:
    """EVERY reason the run's total is not a sound measurement of its own period, or [].

    `label` names the run in the caller's voice ("base", "current", "reporting");
    `quantity` names what would rest on it ("the trajectory"); `select` the request
    parameter it was chosen through ("base_run_id"), for the remedies. With
    `live=False` only the frozen questions are asked — see the module docstring.
    """
    reasons = [gate(db, run, label=label, quantity=quantity, select=select)
               for gate in (completeness_gate, empty_run_gate)]
    if live:
        reasons.append(currency_gate(db, run, label=label, quantity=quantity,
                                     select=select))
    return [r for r in reasons if r]


def sound_and_current(db: Session, run, *, memo: Optional[dict] = None) -> bool:
    """`run_integrity_gate(...) == []`, without composing a single refusal.

    For a caller asking it of many runs: `base_period_recomputation` asks it of every
    later run of a period, and the refusal text of a stale run names ITS recomputation,
    so asking the gate itself there would recurse over every later run once per stale
    one — exponentially in their number. `memo` as for `run_staleness`.
    """
    if run.status not in FINISHED_STATUSES or _unfinished(run) or _empty(run):
        return False
    st = run_staleness(db, run, memo=memo)
    return st["assessable"] and not st["stale"]


def of_this_boundary(db: Session, run, *, memo: dict) -> bool:
    """Whether a sound run froze the boundary declared now, for a caller asking it of many
    runs. `memo` as for `run_staleness`: many of one period differ in nothing this reads."""
    from .boundary import boundary_matches, live_boundary_fingerprint
    if "boundary" not in memo:
        memo["boundary"] = live_boundary_fingerprint(db, run.organisation_id)
    key = ("boundary", run.consolidation_fingerprint, run.activities_fingerprint,
           run.removals_fingerprint, run.reporting_period_id)
    if key not in memo:
        memo[key] = boundary_matches(db, run, live=memo["boundary"]) is not False
    return memo[key]


# --- The base year, recomputed --------------------------------------------------------

def base_period_recomputation(db: Session, base_run, *, gwp_set: Optional[str] = None,
                              clears=None, memo: Optional[dict] = None
                              ) -> Optional[CalculationRun]:
    """The latest SOUND, CURRENT run of the base run's own reporting period computed after
    it, under the same GWP vintage — what the base year says today — or None. Asked of
    any run whose currency is refused, not only a base year (`recompute_remedy`).

    Once that period is frozen, a run of another of the organisation's periods over exactly
    the same dates counts too: a frozen one takes no new run, so its recomputation can only
    be there, and looked for by the period's id it was never found, however often the year
    was restated. While the period is open it does not: the period's own run is one call away.

    A run that froze another organisational boundary than is declared now is passed over:
    offered in place of a run refused for exactly that, it was refused for it in turn.
    `gwp_set` asks for another vintage than the base run's (a report that needs AR6), and
    `clears` whether that run answers what the base run is refused for. Asked of the latest
    only: it is what the data says now, and asking reads every line of the run it is asked of.

    Sound and current by the gates above, so a recomputation that is itself partial or
    stale is never offered as the corrected base year. The same vintage, so the change it
    measures is the base year's data and not a choice of GWP set made for some other
    report. An unscoped base run has no period to recompute, so it has none.
    """
    if not base_run.reporting_period_id:
        return None
    period = db.get(ReportingPeriod, base_run.reporting_period_id)
    periods = [base_run.reporting_period_id]
    if period is not None and period.frozen:
        periods = [p.id for p in _periods_of_its_dates(db, period)]
    later = (db.query(CalculationRun)
             .filter(CalculationRun.organisation_id == base_run.organisation_id,
                     CalculationRun.reporting_period_id.in_(periods),
                     CalculationRun.gwp_set == (gwp_set or base_run.gwp_set),
                     CalculationRun.id > base_run.id)
             .order_by(CalculationRun.id.desc()).all())
    memo = {} if memo is None else memo
    for r in later:
        if sound_and_current(db, r, memo=memo) and of_this_boundary(db, r, memo=memo):
            return r if clears is None or clears(r) else None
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

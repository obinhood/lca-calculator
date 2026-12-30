"""The computation that replaces a run, as the call a client can make.

Every refusal that says to compute a run again names the call here, so what the call has to
say is one rule: the period the next run goes to (a frozen one takes none), the GWP set, and
the cut-off of its financed positions where the run was asked for one of its own. Whether a
recomputation is on file already, and which refusals a run gives, is `run_integrity`.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ReportingPeriod, Scope3CategoryDeclaration

#: What POST /calculate/run computes under when the call names no GWP set.
DEFAULT_SET = "AR6"


def set_of(run) -> str:
    """The GWP set a text names for `run`: its own, or for a run that kept none the one the API
    computes under unless told. "gwp_set=None" was printed for such a run, and is refused (400)."""
    return run.gwp_set or DEFAULT_SET


def own_cut_off(db: Session, run) -> Optional[str]:
    """The day the call that made `run` counted its financed positions up to, where it is not
    the period's end: the next computation is to be asked for it too."""
    from .dates import stored_day
    if run.financed_co2e is None:
        return None
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id is not None else None)
    whole = stored_day(period.end_date) if period is not None else None
    return run.financed_as_of if run.financed_as_of != whole else None


def asked_with(db: Session, run) -> list:
    """What the call that made `run` said of its financed positions, where that is not what a
    call that says nothing means. A run computed as of 30 June had 1,500 kg of them, and
    computed again without the day 3,000 kg: the positions up to the period's end. Nothing of a
    run that evaluated none: what kept them out is not to be asked for again."""
    if run.financed_co2e is None:
        return []
    day = own_cut_off(db, run)
    return ([f"financed_as_of={day}"] if day else []) + (
        ["financed_include_scope3=false"] if run.financed_include_scope3 is False else [])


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


def next_dates(db: Session, run) -> Optional[ReportingPeriod]:
    """The period whose dates the run's next computation covers. Over a frozen one with no
    other open yet they are the frozen one's; None for a run of no period."""
    return next_period(db, run) or (
        db.get(ReportingPeriod, run.reporting_period_id)
        if run.reporting_period_id is not None else None)


def run_call(params: list) -> str:
    listed = " and ".join([", ".join(params[:-1])] * (len(params) > 1) + params[-1:])
    return "POST /calculate/run" + (f" with {listed}" if listed else "")


def recompute_call(db: Session, run, *, what: str = "run",
                   gwp_set: Optional[str] = None) -> str:
    """The computation that replaces `run`, as a clause naming the call: its reporting period
    and GWP set, and what else it was asked with.

    A frozen period takes no new run (400), and nothing unfreezes one, so naming that call
    over a filed run named one the API refuses: the way there is another period over the same
    dates, which has a Scope 3 screen of its own. Once one is open it is the one named, and
    its screen only while a category is missing from it. The removals of the filed years are
    named while that one lacks them (`restated_removals.carry_steps`), each step a sentence
    of its own, and then the computation begins the last. A run of no period is computed so
    again, for a report that takes one."""
    from .restated_removals import carry_steps
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id else None)
    frozen, there = period is not None and period.frozen, next_period(db, run)
    params = [p for p in (
        f"reporting_period_id={there.id}" if there is not None
        else "its reporting_period_id" if frozen
        else f"reporting_period_id={run.reporting_period_id}" if run.reporting_period_id
        else "", f"gwp_set={gwp_set or set_of(run)}", *asked_with(db, run)) if p]
    call = run_call(params)
    if period is None:
        # Computed as it was, it is refused by every report of one period.
        call += ", and with a reporting_period_id where the report is of one period"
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
            f"gwp_set={set_of(run)}; POST /reporting_periods opens one)")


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

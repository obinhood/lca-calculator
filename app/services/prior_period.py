"""Whether the period a run is compared WITH lies before the one it is compared from, and for a
comparative whether it is the one IMMEDIATELY preceding it.

A prior-period comparative (ESRS 1 para 78 for E1-6, the SECR prior-year figures) states
the PRECEDING period beside the current one and publishes the difference as a
year-on-year change. `reports.comparative._pairing_problem` refused a pair that was the
same run, the same period or the wrong way round, and accepted any earlier period: FY24
supplied for an FY26 report computed as "the prior year" with FY25 on file, so a
two-year change was published as one year's. The candidate list built on the same check
offered FY24 and said nothing about FY25 when FY25's run was stale or partial.

A period is ON FILE here when it holds a finished run of the organisation. A period that
was defined but never computed is not counted: whether it holds an inventory is not
known from its definition alone.

It LIES BETWEEN two others by most of its days (`_lies_between`). Asked for all of them, FY2023
did not lie between FY2022 and FY2024 of a filer whose years run from 31 March to 31 March, and
the two-year change was published as one year's again.

One of comparable length that ends the day before the later begins IS the one before it, however
many of its days the older one holds (`_nearer`): beside the year from July 2023, 2022 was taken
with the year from July 2022 on file.
"""
from datetime import timedelta
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun, ReportingPeriod
from .calc import _parse_iso_date
from .comparability import comparable_lengths, run_period
from .run_calls import set_of
from .run_integrity import FINISHED_STATUSES


def _named(label: str, period: ReportingPeriod) -> str:
    return f"the {label} period {period.label!r} ({period.start_date}..{period.end_date})"


def _window(period: ReportingPeriod) -> tuple:
    return tuple(_parse_iso_date(d or "") for d in (period.start_date, period.end_date))


def _in_both(p_a: ReportingPeriod, p_b: ReportingPeriod) -> Optional[tuple]:
    """(first, last, how many) of the days the two periods have in common; None where they
    have none, or where the days of either are not known."""
    if p_a is None or p_b is None or None in (days := (*_window(p_a), *_window(p_b))):
        return None
    first, last = max(days[0], days[2]), min(days[1], days[3])
    return (first, last, (last - first).days + 1) if first <= last else None


def not_a_baseline(baseline: ReportingPeriod, current: ReportingPeriod) -> Optional[str]:
    """Why a period of known days is not one that `current` is a change from, or None. A
    baseline begins and ends before it, and may run into it, as a base year may (`not_earlier`)."""
    (a_start, a_end), (b_start, b_end) = _window(baseline), _window(current)
    if a_start < b_start and a_end < b_end:
        return None
    a, b = _named("baseline", baseline), _named("current", current)
    if a_start > b_start and a_end > b_end:
        return (f"{a} is later than {b}, so a rise from the earlier to the later would be stated "
                f"as a fall. Send current_period_id={baseline.id} and "
                f"baseline_period_id={current.id}")
    return (f"{a} and {b} are the same days, or a part of a time and the whole of it, so a ratio "
            f"of the two is no change from one to the other. Name as the baseline a period that "
            f"begins and ends before the current one does")


def _lies_between(p: ReportingPeriod, earlier: Optional[ReportingPeriod],
                  later: ReportingPeriod) -> bool:
    """Whether `p` lies after `earlier` (None: whatever is before `later` does) and before
    `later`, but for days it shares with them: more of its days are between the two than not,
    and it ends before `later` does. With no last day of `later` it ends before `later` begins.

    More than half, and not "all but a few": a stub of 15 days that shares its first and its
    last has 13 left, and a year before a year end that was moved has nine months."""
    (start, end), (b_start, b_end) = _window(p), _window(later)
    a_end = _window(earlier)[1] if earlier is not None else None
    if None in (start, end, b_start) or end >= (b_end or b_start) or (earlier and not a_end):
        return False
    first = max(start.toordinal(), a_end.toordinal() + 1 if a_end else 0)
    last = min(end.toordinal(), b_start.toordinal() - 1)
    return 2 * (last - first + 1) > (end - start).days + 1


def _alike(p: ReportingPeriod, later: ReportingPeriod) -> bool:
    """Whether `p` is of comparable length to `later`; True where the last day of that is not
    known, which `period_comparable` refuses whatever is beside it."""
    (start, end), (b_start, b_end) = _window(p), _window(later)
    return b_end is None or comparable_lengths((end - start).days + 1, (b_end - b_start).days + 1)


def _nearer(p: ReportingPeriod, earlier: ReportingPeriod, later: ReportingPeriod) -> bool:
    """Whether `p` is nearer to the year before `later` than `earlier`, which begins before it."""
    if _lies_between(p, earlier, later):
        return True
    (start, end), (a_start, a_end), (b_start, _) = map(_window, (p, earlier, later))
    if None in (start, end, a_start, a_end, b_start):
        return False
    return a_start < start and a_end < end == b_start - timedelta(days=1) and _alike(p, later)


def _nearness(p: ReportingPeriod, later: ReportingPeriod) -> tuple:
    """Sorts periods with days of `later` in them by how near each is to the one before it: of
    comparable length first, then by the fewest days in both."""
    return not _alike(p, later), _in_both(p, later)[2]


def shared_days(db: Session, earlier: CalculationRun, run: CalculationRun, *, label_a: str,
                label_b: str) -> Optional[str]:
    """That the periods of the two runs have days in common, and which, in words, or None."""
    p_a, p_b = run_period(db, earlier), run_period(db, run)
    if (both := _in_both(p_a, p_b)) is None:
        return None
    first, last, n = both
    which, them = (f"{first}", "it") if n == 1 else (f"the {n} days {first}..{last}", "them")
    return (f"{_named(label_a, p_a)} and {_named(label_b, p_b)} both hold {which}: what was "
            f"emitted on {them} is counted in both totals")


def runs_of_other_periods(db: Session, organisation_id: int, run: CalculationRun) -> list:
    """Every finished run of a period that is not `run`'s, newest first."""
    if run is None or not run.reporting_period_id:
        # Nothing can be "prior" to a run that covers no stated window. The absence of
        # candidates here is a consequence of the current run being unscoped, which is
        # itself gated; it is not a claim that the organisation has no history.
        return []
    return db.query(CalculationRun).filter(
        CalculationRun.organisation_id == organisation_id,
        CalculationRun.id != run.id,
        CalculationRun.status.in_(FINISHED_STATUSES),
        CalculationRun.reporting_period_id.isnot(None),
        CalculationRun.reporting_period_id != run.reporting_period_id,
    ).order_by(CalculationRun.id.desc()).all()


def latest_of_each(runs: list) -> list:
    """The latest run of each period, of runs that come newest first."""
    latest = {}
    for r in runs:
        latest.setdefault(r.reporting_period_id, r)
    return list(latest.values())


def nearest_sharing_days(db: Session, organisation_id: int, run: CalculationRun) -> list:
    """The latest run of each period that would be the one before `run`'s but for the days it
    shares with it, the nearest to that first.

    More of its days lie before than in both. One entered a day early, or a quarter that is for
    the most part of this year, is no year before, and a filer whose first year this is has none
    on file for it."""
    of = run_period(db, run)
    return sorted((r for r in latest_of_each(runs_of_other_periods(db, organisation_id, run))
                   if _in_both(p := run_period(db, r), of) and _lies_between(p, None, of)),
                  key=lambda r: (*_nearness(run_period(db, r), of), -r.id))


def the_period_before(supplied, start, end) -> tuple:
    """(first, last) day of a period to state beside start..end. It ends the day before, and is
    of comparable length: it begins a year earlier, or where the one supplied did, or as many
    days earlier as the reporting period has, the first of these that is."""
    length = (end - start).days + 1
    try:
        a_year_before = start.replace(year=start.year - 1)
    except ValueError:                                          # 29 February
        a_year_before = start.replace(year=start.year - 1, day=28)
    first = next((d for d in (a_year_before, supplied)
                  if comparable_lengths((start - d).days, length)),
                 start - timedelta(days=length))
    return first, start - timedelta(days=1)


def _open_the_year_before(run: CalculationRun, supplied, start, end, comparative: str,
                          on_file: list, one_that: str = "does") -> str:
    """The way out where no period on file can be stated beside start..end: the run of `one_that`
    was opened as this says, or the calls that open and compute it."""
    first, last = map(str, the_period_before(supplied, start, end))
    there = [r["run_id"] for r in on_file if r["gwp_set"] == run.gwp_set and first == (
        r["reporting_period"]["start_date"]) and last == r["reporting_period"]["end_date"]]
    return (f"Run #{there[0]} is of one that {one_that}: supply it as {comparative}" if there else
            f"Open one that {one_that} (POST /reporting_periods with a label, start_date={first} "
            f"and end_date={last}; no call changes the days of one that exists), compute it "
            f"(POST /calculate/run with its reporting_period_id and gwp_set={set_of(run)}) "
            f"and supply the new run as {comparative}")


def not_earlier(db: Session, earlier: CalculationRun, run: CalculationRun, *, label_a: str,
                label_b: str, measures: str, published: str, unchanged: str = "no change",
                comparative: Optional[str] = None, on_file: list = ()) -> Optional[str]:
    """Why `earlier` is not a run of an earlier time than `run`, or None.

    NOT a re-derivation of any gate in `cross_run_gates`, and deliberately kept out of it:
    that function answers "can these two totals be subtracted?", which is SYMMETRIC — swap
    the arguments and every one of its answers is unchanged. A change over time is
    DIRECTIONAL.

    A base year is earlier that begins before the reporting period begins and ends before it
    ends. It may lie years back, and may run into the reporting year: every filer's does whose
    year runs from 31 March to 31 March, and refused for that one day, a rise of 0.36632 t was
    said to be a rise reported as a fall. The report names the days instead (`shared_days`).

    `comparative` names the parameter a COMPARATIVE was chosen through. That one is the year
    before, stated beside this one as a year of its own, so it ends before this one begins.
    `on_file` holds the runs that could be (`comparative.prior_period_candidates`), so that a
    period opened as the refusal says is not asked for again.

    The answer is the one reason that is true of the pair: one run or one period, whose zero
    would be published as a claim that emissions did not change; the same days; a part and the
    whole; a later period, whose rise is published as a fall; or days in both. None where the
    days are not known (a run of no period, dates that are not ISO, a side left open):
    `period_comparable` refuses such a pair, and gives that reason.

    `measures` is what the difference is said to be, `published` how it is taken, and
    `unchanged` how a zero would read.
    """
    if earlier.id == run.id:
        return (f"the {label_a} run and the {label_b} run are the same run "
                f"(#{run.id}) — subtracting a run from itself yields a zero that would "
                f"be published as '{unchanged}'")
    if (earlier.reporting_period_id is not None
            and earlier.reporting_period_id == run.reporting_period_id):
        return (f"the {label_a} run (#{earlier.id}) and the {label_b} run (#{run.id}) are "
                f"scoped to the SAME reporting period "
                f"(id {run.reporting_period_id}) — the two cover one window, not a "
                f"current and a prior one, so their difference measures recomputation "
                f"rather than {measures}")
    p_a, p_b = run_period(db, earlier), run_period(db, run)
    if p_a is None or p_b is None:
        return None
    (a_start, a_end), (b_start, b_end) = _window(p_a), _window(p_b)
    a, b, no_prior = _named(label_a, p_a), _named(label_b, p_b), "it is not a PRIOR period"
    # With a side left open the length is not known either, so a base is refused for that. A
    # comparative is asked by its last day alone, and what is offered as one by nothing else.
    if None in (a_start, a_end, b_start, b_end):
        return (f"{a} does not end before {b} begins — {no_prior}"
                if comparative and a_end and b_start and a_end >= b_start else None)
    if (a_start, a_end) == (b_start, b_end):
        return (f"{a} covers the same days as {b} — {no_prior}: the two cover one window, so "
                f"their difference measures recomputation rather than {measures}")
    if (a_start <= b_start and a_end >= b_end) or (a_start >= b_start and a_end <= b_end):
        return (f"{a} and {b} are a part of a time and the whole of it — {no_prior}: their "
                f"difference is the rest of that time, not {measures}")
    if a_start > b_start:
        return (f"{a} is later than {b} — {no_prior}. The change is published as {published}, "
                f"so its sign would be backwards: a rise from the earlier period to the later "
                f"would be stated as a fall")
    if comparative is None or a_end < b_start:
        return None
    return (f"{shared_days(db, earlier, run, label_a=label_a, label_b=label_b)}. The first is "
            f"not a PRIOR period, which ends before the other begins. "
            f"{_open_the_year_before(run, a_start, b_start, b_end, comparative, on_file)}")


def why_not_taken(db: Session, r: CalculationRun, run: CalculationRun,
                  on_file: list = ()) -> Optional[str]:
    """What the run `r` of an earlier period is refused for as the comparative of `run`, with
    the way out, said of it where nobody named it."""
    return not_earlier(db, r, run, label_a="earlier", label_b="reporting",
                       measures="a year-on-year change", published="current minus comparative",
                       comparative="comparative_run_id", on_file=on_file)


def periods_between(db: Session, organisation_id: int, earlier: ReportingPeriod,
                    later: ReportingPeriod) -> list:
    """The organisation's periods on file that lie between the two (`_nearer`), earliest first. []
    when either window cannot be read: their order is then `period_comparable`'s answer."""
    rows = (db.query(ReportingPeriod)
            .join(CalculationRun, CalculationRun.reporting_period_id == ReportingPeriod.id)
            .filter(ReportingPeriod.organisation_id == organisation_id,
                    CalculationRun.organisation_id == organisation_id,
                    CalculationRun.status.in_(FINISHED_STATUSES),
                    ReportingPeriod.id.notin_((earlier.id, later.id)))
            .distinct().all())
    return sorted((p for p in rows if _nearer(p, earlier, later)),
                  key=lambda p: (_window(p)[0], p.id))


def intervening_period_problem(db: Session, prior: CalculationRun, run: CalculationRun,
                               on_file: list = ()) -> Optional[str]:
    """Why the period of `prior` is not the one immediately preceding that of `run`, or None.

    It names a run to supply only where that one is taken: of a period of comparable length
    that ends before the reporting period begins, with none between the two. A quarter that
    ends the day before was named, and then refused for its 92 days. Where the nearest is not
    taken, it says why with the way out of that."""
    a, b = run_period(db, prior), run_period(db, run)
    between = periods_between(db, run.organisation_id, a, b)
    if not between:
        return None
    spans, reached = 1, a
    for p in between:                   # a year entered again, to restate it, is one year
        if _lies_between(p, reached, b):
            spans, reached = spans + 1, p
    taken = [p for p in between if _in_both(p, b) is None and _alike(p, b)
             and not any(_nearer(q, p, b) for q in between)]
    sharing = [p for p in between if _in_both(p, b)]
    last = taken[-1] if taken else between[-1] if not sharing else min(
        sharing, key=lambda p: (*_nearness(p, b), -p.id))
    latest = (db.query(CalculationRun)
              .filter(CalculationRun.organisation_id == run.organisation_id,
                      CalculationRun.reporting_period_id == last.id,
                      CalculationRun.status.in_(FINISHED_STATUSES))
              .order_by(CalculationRun.id.desc()).first())
    names = ", ".join(f"{p.label!r} ({p.start_date}..{p.end_date})" for p in between)
    if taken:
        way_out = (f"Supply a run of {last.label!r} as comparative_run_id (its latest completed "
                   f"run is #{latest.id})")
    elif sharing:
        way_out = f"Nor is {last.label!r} taken: {why_not_taken(db, latest, run, on_file)}"
    else:
        (start, end), of = _window(last), _window(b)
        way_out = (f"Nor is {last.label!r} taken: its {(end - start).days + 1} days are not of "
                   f"comparable length to the {(of[1] - of[0]).days + 1} of the reporting "
                   f"period. " + _open_the_year_before(run, start, *of, "comparative_run_id",
                                                       on_file, "is")
                   + ". It counts the activities on file for its days, so upload any that are "
                     "missing first")
    if spans > 1:
        why = (f"lies between them with a completed run on file, so the change would be "
               f"published as year on year while it spans {spans} periods")
    else:
        left_out = (_window(b)[0] - _window(a)[1]).days - 1
        why = (f"ends the day before it begins, with a completed run on file, so the change would "
               f"be published as year on year and pass over the {left_out} days between the two")
    return (f"the comparative period {a.label!r} ({a.start_date}..{a.end_date}) is not the "
            f"period immediately preceding the reporting period {b.label!r}: {names} {why}. "
            f"{way_out}")

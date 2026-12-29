"""What a restated year keeps of the filed year it restates.

A frozen reporting period takes no new run, so a filed year is restated in another period
over exactly the same dates (`run_integrity.recompute_call`). Its activities are there, by
their dates. What was recorded against the filed period itself was not.

CREDITS FOLLOW. 18.316 t with 10 t retired against it was 8.316 t short as filed and 18.316 t
short restated, and nothing could be done about it: a retired credit is not retired again and
its serial is not registered twice (409 both). A restatement is the same claim for the same
days, as a recomputation within one period is, so it counts the credits retired for the year
it restates (`restated_periods`, asked by `neutrality.claim_credits`). The other way round it
does not: what is retired for the restatement leaves the filed year's claim as it was filed.

HOURLY CERTIFICATES FOLLOW, by the same rule (`hourly_inputs._certificates_by_hour`). A day of
2,600 kWh with 100 kWh of certificates retired for it was 3.8462% matched as filed and 0%
restated, and retiring, withdrawing and registering them again were each 409.

REMOVALS ARE CARRIED, by a call (POST /removals/carry) and never on their own. The restated
year's statement was ready with none of the filed year's removals in it, until each was typed
in again; and since some may have been, a rule that counted the filed year's removals too would
count those twice. `carry_removals` copies the live records of a frozen period into an open one
over exactly the same dates, all or none, each stating what the record states. A copy is the
same removal in another year's books: one sold as a credit is refused as sold in both, and no
second sale. What the period holds already is left as it is and listed (`_compare`), one voided
there included, so the call sent again changes nothing. `carry_step` names the call to a reader
who is sent to the new period, while there is anything to carry, and `removals_not_carried`
warns of what a restated year lacks beside each removals figure that is printed of it. Both
name the records recorded there that are none of those: one that puts a filed removal right is
that removal, and equal to it in no comparison of fields (`_unless`).
"""
import logging
import math
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import CalculationRun, RemovalRecord, ReportingPeriod
from . import calc
from .calc import _parse_iso_date
from .carbon_register import RegisterRefused
from .credit_identity import (REMOVAL_IDENTITY_FIELDS, REMOVAL_PROSE_FIELDS, removal_hash_of,
                              removal_submission_hash)
from .run_integrity import _periods_of_its_dates, recompute_call

log = logging.getLogger("app.removals")

_STATED = REMOVAL_IDENTITY_FIELDS + REMOVAL_PROSE_FIELDS
# How often a carry is begun again after a removal it was about to copy was typed in.
_TRIES = 5
# How many records a text names one by one.
_NAMED = 10


def freeze(db: Session, period) -> dict:
    """File the period: it takes no new run from now on, and `frozen_at` says since when. A
    second freeze changes nothing, and gives no time to one frozen before times were recorded.

    Which of two filed years restates the other is read from the two times, and must never
    change once both are filed. So the time is taken with the organisation's lock held, which
    puts two freezes in one order, and is later than that of every period filed over the same
    dates, whatever the clock says."""
    from ..database import lock_organisation
    lock_organisation(db, period.organisation_id)
    db.refresh(period)                        # as another freeze may have left it meanwhile
    if not period.frozen:
        now = _instant(calc.utcnow())
        last = max((p.frozen_at for p in _periods_of_its_dates(db, period) if p.frozen_at),
                   default="")
        if now <= last:
            now = _instant(datetime.fromisoformat(last) + timedelta(microseconds=1))
        period.frozen, period.frozen_at = True, now
    db.commit()
    return {"id": period.id, "frozen": True, "frozen_at": period.frozen_at}


def _instant(when: datetime) -> str:
    """One spelling, to the microsecond, so that the order of two as text is that in time."""
    return when.isoformat(timespec="microseconds")


def restated_periods(db: Session, period_id: Optional[int]) -> list:
    """The ids of the frozen periods that period `period_id` restates, the latest filed first:
    those of its organisation over exactly its dates that were frozen before it was, and all of
    them while it is open.

    So what a filed year answers is settled when it is filed: whatever is frozen later comes
    after it, and it counts nothing of that. Two frozen at one moment go by id. Those frozen
    before the time was recorded (`frozen_at` NULL) come before any whose time is known, and
    between two of them the one whose last run is the later restates the other, as was the rule
    for all: a frozen period takes no run, so that never changes either. Where one of the two
    has no run neither does: nothing says which was first."""
    own = db.get(ReportingPeriod, period_id) if period_id is not None else None
    if own is None:
        return []
    frozen = [p for p in _periods_of_its_dates(db, own) if p.frozen and p.id != own.id]
    if not frozen:
        return []
    last = dict(db.query(CalculationRun.reporting_period_id, func.max(CalculationRun.id)).filter(
        CalculationRun.reporting_period_id.in_([own.id, *(p.id for p in frozen)])).group_by(
        CalculationRun.reporting_period_id).all())

    def filed(p):
        return (1, p.frozen_at, p.id) if p.frozen_at else (0, "", last.get(p.id, 0))
    if own.frozen:
        frozen = [p for p in frozen
                  if filed(p) < filed(own) and (own.frozen_at or p.id in last)]
    return [p.id for p in sorted(frozen, key=lambda p: (filed(p), p.id), reverse=True)]


def counts_there_too(db: Session, held_for: Optional[int], period_id: Optional[int],
                     how: str) -> str:
    """What the refusal to retire again, for period `period_id`, what is retired for period
    `held_for` goes on to say when the first restates the second: that it counts there already,
    `how`. "" otherwise: it does not."""
    if held_for not in restated_periods(db, period_id):
        return ""
    return (f". Reporting period {period_id} restates period {held_for}, which is frozen, so "
            f"{how}: there is nothing to do")


def credits_from_restated_periods(db: Session, run, credits: list) -> list:
    """Of the credits a claim over `run` counts, those retired against a run of a period it
    restates: by period, with the runs and the credits, so a reader can find them there."""
    period_of = dict(db.query(CalculationRun.id, CalculationRun.reporting_period_id).filter(
        CalculationRun.id.in_({c.applied_to_run_id for c in credits})).all())
    theirs = {}
    for c in credits:
        if period_of[c.applied_to_run_id] != run.reporting_period_id:
            theirs.setdefault(period_of[c.applied_to_run_id], []).append(c)
    return [{"reporting_period_id": p,
             "run_ids": sorted({c.applied_to_run_id for c in cs}),
             "credit_ids": [c.id for c in cs],
             "quantity_tco2e": round(sum(c.quantity_tco2e for c in cs), 6)}
            for p, cs in sorted(theirs.items())]


# --- removals -------------------------------------------------------------------------------

def _removals(db: Session, period):
    return db.query(RemovalRecord).filter(
        RemovalRecord.organisation_id == period.organisation_id,
        RemovalRecord.reporting_period_id == period.id).order_by(RemovalRecord.id)


def _live(db: Session, period) -> list:
    return _removals(db, period).filter(RemovalRecord.voided_at.is_(None)).all()


def _compare(db: Session, source, target) -> tuple:
    """(missing, there, gone) for the live removals of `source`, oldest first: the records
    `target` does not hold; {id: its record} for those it does; {id: its voided record} for
    those voided there, and for a reversal of one, which has nothing there to re-emit.

    One is there when a record of `target` has the submission it would have there
    (credit_identity), each record standing for one, so two alike are two. A reversal names the
    removal it re-emits: one typed in again may name the filed year's record or the new
    period's, and either is that reversal. A voided record is one somebody took out of the
    period, saying why, and is not put back. `target` None: a period not opened yet."""
    records = _live(db, source)
    held, missing, there, gone = {}, [], {}, {}
    for r in _removals(db, target).all() if target is not None else ():
        held.setdefault(removal_hash_of(r), []).append(r)
    if not held:
        return records, there, gone
    for r in records:
        fields = {n: getattr(r, n) for n in REMOVAL_IDENTITY_FIELDS}
        reversed_there = there.get(r.reverses_record_id) or gone.get(r.reverses_record_id)
        alike = [x for link in {r.reverses_record_id,
                                getattr(reversed_there, "id", r.reverses_record_id)}
                 for x in held.get(removal_submission_hash(r.organisation_id, {
                     **fields, "reverses_record_id": link,
                     "reporting_period_id": getattr(target, "id", None)}), ())]
        found = min(alike, key=lambda x: (x.voided_at is not None, x.id), default=None)
        if found is not None:
            held[removal_hash_of(found)].remove(found)
            (there if found.voided_at is None else gone)[r.id] = found
        elif r.reverses_record_id in gone:
            gone[r.id] = gone[r.reverses_record_id]
        else:
            missing.append(r)
    return missing, there, gone


def _days(period) -> tuple:
    return _parse_iso_date(period.start_date or ""), _parse_iso_date(period.end_date or "")


def _call(source_id: int, target_id: Optional[int]) -> str:
    return (f"POST /removals/carry?from_reporting_period_id={source_id}&reporting_period_id="
            + (" the new period's id" if target_id is None else str(target_id)))


def _with_those_it_restates(db: Session, period) -> list:
    return [period] + [db.get(ReportingPeriod, i) for i in restated_periods(db, period.id)]


def _lacking(db: Session, sources: list, target) -> list:
    """[(period, its live removals that `target` does not hold)] for the frozen periods
    `sources`, the latest first, where there are any. What a later one of them holds, or had
    voided, is judged there: a removal carried from year to year is named once, and one taken
    out of a restatement is not asked for again in the next."""
    out = []
    for n, source in enumerate(sources):
        missing = _compare(db, source, target)[0]
        for later in sources[:n]:
            not_there = {r.id for r in _compare(db, source, later)[0]}
            missing = [r for r in missing if r.id in not_there]
        if missing:
            out.append((source, missing))
    return out


def _unless(db: Session, source, missing: list, others: list) -> str:
    """The condition on carrying `missing`, the live removals of `source`: that no record of
    `others`, [(period, its live records)], stands for them already. "" where each of those is
    one of `source`'s, field for field. 5 t put right as 4 t in the restated year was told to
    be carried like any other, and followed word for word that gave 9 t. Only the reader knows
    whether one puts another right, so the text names it and says what to do in either case."""
    named, last = [], []
    for period, records in others:
        same = {r.id for r in _compare(db, source, period)[1].values()}
        if ids := [str(r.id) for r in records if r.id not in same]:
            more = f" and {len(ids) - _NAMED} more" if len(ids) > _NAMED else ""
            named.append(f"record{'s' * (len(ids) > 1)} {', '.join(ids[:_NAMED])}{more} of "
                         f"period {period.id}")
            last = ids
    if not named:
        return ""
    some = " (if for some only, void the copies of those: POST /removals/{id}/void)"
    return (f", unless {' or '.join(named)} {'stand' if len(last) > 1 else 'stands'} for them"
            + some * (len(missing) > 1))


def _steps(db: Session, lacking: list, target) -> str:
    """The calls that carry `lacking` (`_lacking`) into `target`, None for a period not opened
    yet, each with its condition: a record of `target`, or one of a later filed year that is
    carried with it, may stand for what is carried. It ends with a comma where a condition is
    last, for what the caller says next."""
    own = [] if target is None else [(target, _live(db, target))]
    said, unless = [], ""
    for n, (source, missing) in enumerate(lacking):
        unless = _unless(db, source, missing, own + lacking[:n])
        said.append(f"carry over the removals of period {source.id} ("
                    f"{_call(source.id, getattr(target, 'id', None))}){unless}")
    return ", ".join(said) + ("," if unless else "")


def carry_step(db: Session, source, target) -> Optional[str]:
    """The step that carries what the frozen period `source`, and those it restates, hold and
    the open period `target`, None for one not opened yet, does not; None when there is
    nothing to carry, or `source` says no dates another could be opened over (the call would
    be refused)."""
    if target is None and None in _days(source):
        return None
    return _steps(db, _lacking(db, _with_those_it_restates(db, source), target), target) or None


def removals_not_carried(db: Session, run) -> Optional[str]:
    """The warning over a run of a restated year that does not hold live removals of the frozen
    year it restates; None when it lacks none. A warning and no blocker: a restated year may
    really have none, and the filed year's records then stay as they were filed.

    Asked of the ledgers as they stand, of the run's own period: while that is open the call
    carries them into it, and once it is frozen too, into the next (`recompute_call`)."""
    own = db.get(ReportingPeriod, run.reporting_period_id) if run.reporting_period_id else None
    lacking = [] if own is None else _lacking(db, _with_those_it_restates(db, own)[1:], own)
    if not lacking:
        return None

    def held(records):
        said = []
        for kind in ("removal", "reversal"):
            of = [r.quantity_tco2e for r in records if r.record_kind == kind]
            if of:
                said.append(f"{len(of)} {kind}{'s' * (len(of) > 1)} of "
                            f"{round(math.fsum(of), 6):,} t")
        return " and ".join(said)
    years = "; and ".join(f"period {source.id}, which is frozen and holds {held(missing)} that "
                          f"period {own.id} does not" for source, missing in lacking)
    then = recompute_call(db, run) if own.frozen else (
        f"{_steps(db, lacking, own)} and {recompute_call(db, run)}")
    return (f"reporting period {own.id} restates {years}: no figure of this run counts them. If "
            f"they belong in the restated year, {then}")


def not_carried_entry(db: Session, run) -> dict:
    """`removals_not_carried` as the entry of a report that prints a removals figure: a key
    only where there is something to say."""
    text = removals_not_carried(db, run)
    return {"removals_not_carried": text} if text else {}


def _refuse_unless_restated(db: Session, source, target) -> None:
    """RegisterRefused (409) unless `target` is where `source`, a filed year, is restated."""
    if not source.frozen:
        raise RegisterRefused(409, (
            f"reporting period {source.id} is not frozen, so nothing was carried: it takes a "
            f"new run itself, with the removals it holds (POST /calculate/run with "
            f"reporting_period_id={source.id})"))
    same = _periods_of_its_dates(db, source)
    if target.id not in [p.id for p in same]:
        undated = None in _days(source) + _days(target)
        raise RegisterRefused(409, (
            f"reporting period {target.id} ({target.start_date} to {target.end_date}) "
            + ("cannot be told to be" if undated else "is not")
            + f" over the same dates as period {source.id} ({source.start_date} to "
              f"{source.end_date}), so nothing was carried: only a restatement of the same days "
              f"holds the same removals. One of other days is recorded by its own call (POST "
              f"/removals)"))
    if target.frozen:
        there = next((p for p in reversed(same) if not p.frozen), None)
        raise RegisterRefused(409, (
            f"reporting period {target.id} is frozen and takes no new run, so a removal carried "
            f"into it would be in none: nothing was carried. "
            + ("Open another over the same dates (POST /reporting_periods) and carry them there"
               if there is None else
               f"Period {there.id}, over the same dates, is open: carry them there")
            + f" ({_call(source.id, there and there.id)})"
            + ("" if there is None else _unless(
                db, source, _compare(db, source, there)[0], [(there, _live(db, there))]))))


def carry_removals(db: Session, org_id: int, source_id: int, target_id: int, *, actor: str,
                   actor_user_id: Optional[int], now: str) -> dict:
    """Copy into the open period `target_id` the live removals of the frozen period
    `source_id`, both the organisation's own, that it does not hold. All or none.

    It looks, then writes, so it holds the organisation's lock, and the target period's row
    against a freeze: a run could never count what is copied into a period frozen meanwhile.
    That lock is FOR NO KEY UPDATE, which the insert of a row referencing the period does not
    wait for: held FOR UPDATE, it deadlocked with a removal typed in at the same moment, which
    had its submission hash and wanted the period. POST /removals takes neither lock: what it
    records meets the unique hash here, and the carry begins again and finds it there. No
    entity is asked for: none is withdrawn while a live removal is attributed to it."""
    from ..database import lock_organisation
    for _ in range(_TRIES):
        lock_organisation(db, org_id)
        source, target = (db.query(ReportingPeriod).filter(ReportingPeriod.id == i)
                          .populate_existing().with_for_update(key_share=True).one()
                          for i in (source_id, target_id))
        _refuse_unless_restated(db, source, target)
        missing, there, gone = _compare(db, source, target)
        own = {r.id for r in there.values()}
        live = _live(db, target)
        others = [r.id for r in live if r.id not in own]
        taken, copies = {removal_hash_of(r) for r in live}, []
        now_there = {i: r.id for i, r in there.items()}
        try:
            for r in missing:
                c = RemovalRecord(organisation_id=org_id, created_at=now,
                                  **{n: getattr(r, n) for n in _STATED})
                c.reporting_period_id = target.id
                c.reverses_record_id = now_there.get(r.reverses_record_id, r.reverses_record_id)
                # The later of two alike has no hash, as the migration that keyed them left it
                # (6a0c3e1d9b42): both count, and the gate warns of them, as in the filed year.
                h = removal_hash_of(c)
                c.submission_hash = None if h in taken else h
                taken.add(h)
                db.add(c)
                db.flush()
                now_there[r.id] = c.id
                copies.append({"id": c.id, "filed_id": r.id, "record_kind": c.record_kind,
                               "quantity_tco2e": c.quantity_tco2e,
                               "reverses_record_id": c.reverses_record_id})
            db.commit()
            break
        except IntegrityError:
            db.rollback()
    else:
        raise RegisterRefused(409, (
            f"removals were being recorded in reporting period {target_id} at the same moment, "
            f"so nothing was carried: send the call again"))
    log.info("removals carried", extra={"fields": {
        "organisation_id": org_id, "from_reporting_period_id": source_id,
        "reporting_period_id": target_id, "removals": len(copies), "actor": actor,
        "actor_user_id": actor_user_id}})

    note = ["Compute the period to freeze them into its inventory (POST /calculate/run with "
            f"reporting_period_id={target_id})."] if copies else ["Nothing was left to carry."]
    if gone:
        note.append("What was voided in the period is not put back, nor a reversal of it: if a "
                    "removal is real after all, record it again (POST /removals).")
    if others:
        note.append(
            f"Removals {', '.join(map(str, others))} of the period are none of period "
            f"{source_id}'s, field for field, and count beside them: where one is the same "
            f"removal, void the wrong one of the two, with a reason: it ("
            + ", ".join(f"POST /removals/{i}/void" for i in others)
            + ") or its copy (POST /removals/{id}/void, by the copy's id in this answer).")
    return {"from_reporting_period_id": source_id, "reporting_period_id": target_id,
            "carried": copies,
            "already_there": [{"filed_id": i, "id": r.id} for i, r in there.items()],
            "voided_there": [{"filed_id": i, "voided_id": r.id} for i, r in gone.items()],
            "others_there": others, "note": " ".join(note)}

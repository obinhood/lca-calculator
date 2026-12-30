"""The removals of a filed year, carried into the period that restates it.

A removal belongs to one reporting period, and a filed year is restated in another over the
same dates (services/restatement.py). The restated year's statement was ready with none of the
filed year's removals in it until each was typed in again; and since some may have been, a rule
that counted the filed year's removals too would count those twice. So they are carried by a
call (POST /removals/carry) and never on their own.

WHAT IS CARRIED. `carry_removals` copies what the open period lacks of a filed one, all or
none, each copy stating what the record states and naming it (`stands_for_record_id`). A copy
is the same removal in another year's books: one sold as a credit is refused as sold in both,
and no second sale. What the period lacks is one rule (`removal_years.Years`), asked of all the
filed years it restates whichever is named: what a later one of them holds or had voided is
judged there. What it holds already is left as it is and listed, one voided there included, so
the call sent again changes nothing.

WHAT WAS PUT RIGHT is told by the caller: a filed 5 t recorded as 4 t in the new period equals
it in no comparison of fields. `stands_for=5:7` says that record 7 is record 5 put right; the
5 t is left out, its reversal re-emits the 4 t, and no report asks again. An answer that was
wrong is taken back by the right one, sent with `instead` (services/removal_answers.py).

`carry_steps` is what a reader who is sent to the new period is told, while there is anything
to carry, and `not_carried_warning` what stands beside each removals figure that is printed of
a restated year: what the year lacks, or holds and the run was computed without.
"""
import logging
import math
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import RemovalRecord, ReportingPeriod, RunRemovalLine
from .calc import _parse_iso_date
from .carbon_register import RegisterRefused, void_stamp
from .credit_identity import REMOVAL_IDENTITY_FIELDS, REMOVAL_PROSE_FIELDS, removal_hash_of
from .dates import stored_day
from .removal_answers import joined_notes, pairs_of, say_standing
from .removal_years import Years
from .restatement import filed_periods, restated_periods
from .run_integrity import _periods_of_its_dates, recompute_call, recompute_remedy

log = logging.getLogger("app.removals")

_STATED = REMOVAL_IDENTITY_FIELDS + REMOVAL_PROSE_FIELDS
_MOVED = ("copied as a reversal of another removal's record, which an answer said was the same "
          "removal, and which was taken back")
# How often a carry is begun again after a removal it was about to copy was typed in.
_TRIES = 5
# How many records a text names one by one.
_NAMED = 10


def _years(db: Session, period, target) -> Years:
    """The filed years over the dates of `period`, and `target`, the period that restates
    them: None for one not opened yet, which will restate them all."""
    return Years(db, filed_periods(db, period) if target is None else
                 [db.get(ReportingPeriod, i) for i in restated_periods(db, target.id)], target)


# --- what a text says ------------------------------------------------------------------------

def _listed(records: list) -> str:
    ids = [str(r.id) for r in records]
    more = f" and {len(ids) - _NAMED} more" if len(ids) > _NAMED else ""
    return f"record{'s' * (len(ids) > 1)} {', '.join(ids[:_NAMED])}{more}"


def _held(records: list) -> str:
    said = []
    for kind in ("removal", "reversal"):
        of = [r.quantity_tco2e for r in records if r.record_kind == kind]
        if of:
            said.append(f"{len(of)} {kind}{'s' * (len(of) > 1)} of "
                        f"{round(math.fsum(of), 6):,} t")
    return " and ".join(said)


def _call(years: Years, source, wanted: list) -> str:
    """The call that carries `wanted`, records of `source`, and the answer it takes where a
    record of a later year may be one of them put right."""
    call = (f"POST /removals/carry?from_reporting_period_id={source.id}&reporting_period_id="
            + (" the new period's id" if years.target is None else str(years.target.id)))
    asked, later = years.may_be_put_right(source, wanted)
    if not asked:
        return call
    a, b = asked[0].id, later[0].id
    of = ", ".join(f"{_listed(rs)} of period {p}" for p in years.at
                   if (rs := [r for r in later if r.reporting_period_id == p]))
    if len(later) == 1:
        which = f"{of} is " + (f"record {a}" if len(asked) == 1 else
                               f"one of its {_listed(asked)}") + " put right"
        call += f", with &stands_for={a if len(asked) == 1 else '<its id>'}:{b} if {which}"
    elif len(asked) == 1:
        call += (f", with &stands_for={a}:<the other's id> if one of these is record {a} put "
                 f"right: {of}")
    else:
        call += (f", with &stands_for=<its id>:<the other's id> for each of its "
                 f"{_listed(asked)} that one of these puts right: {of}")
    return call + _or_the_other_way(years, source, asked, later)


def _or_the_other_way(years: Years, source, asked: list, later: list) -> str:
    """What to do where a record `asked` about is the one that puts right: an older year was
    carried first, so what the new period holds beside it is a copy of what was wrong. Asked
    one way only, 5 t and the 4 t it should have been counted as 9 t, and no answer was taken.
    """
    copies = [(r, was) for r in later if years.target is not None
              and r.reporting_period_id == years.target.id and (was := years.copied_from(r))
              and years.at[was.reporting_period_id] < years.at[source.id]]
    # A year filed after these has the last word on what it copied too: 5 t, said to be the
    # 4 t, went on as 5 t, and was none once the copy was voided. The 4 t is carried by itself.
    first, by_itself = [], []
    for r, was in copies:
        last = years.latest[years.first[r.id]]
        if years.at[last.reporting_period_id] <= years.at[source.id]:
            first.append((r, was))
        elif years._stated(last) == years._stated(r):
            by_itself.append((r, was))
    return (_copied_first(years, asked, first, lambda was, a: f"send &stands_for={was}:{a}")
            + _copied_first(years, asked, by_itself, lambda was, a: "send this without "
                            "stands_for"))


def _copied_first(years: Years, asked: list, copies: list, then) -> str:
    """`_or_the_other_way` for `copies`, [(a copy, the filed record it is of)], with what to
    send once the copy is voided."""
    if not copies:
        return ""
    if len(asked) == len(copies) == 1:
        ((r, was),), a = copies, asked[0]
        return (f"; if instead record {a.id} is record {was.id} of period "
                f"{was.reporting_period_id} put right, of which record {r.id} is a copy, "
                + (f"void that copy first by {years.voids(r)}, and "
                   if years._stated(a) != years._stated(r) else "") + then(was.id, a.id))
    of = ", ".join(f"{r.id} of record {was.id}" for r, was in copies[:_NAMED])
    more = f" and {len(copies) - _NAMED} more" if len(copies) > _NAMED else ""
    return (f"; if instead one of its records puts right what one of these is only a copy of, "
            f"record {of}{more}, void that copy first, with its reversals, by POST "
            f"/removals/{{id}}/void?with_reversals=true, and "
            + then("<the copied record's id>", "<its id>"))


def _enter_again(years: Years, source, wanted: list) -> Optional[str]:
    """The call that takes `wanted`, records of `source`, where a copy of none of them would
    count: each is dated after the last day of the year, or on no day that can be read. None
    where one would. A run counts the removals up to that day, so a year whose removals were
    all dated later was refused as filed, and refused again with each of them copied."""
    from .removals import counted_by_as_of
    end = stored_day(source.end_date)
    if counted_by_as_of(wanted, end)[0]:
        return None
    there = "the new period's id" if years.target is None else years.target.id
    its = f"={wanted[0].id}" if len(wanted) == 1 else "=<its id>"
    after = (", a reversal after what it reverses and with that one's new id as "
             "reverses_record_id" if any(r.record_kind == "reversal" for r in wanted) else "")
    return (f"POST /removals with reporting_period_id={there}, stands_for_record_id{its} and an "
            f"as_of_date up to {end}{after}")


def _steps(years: Years, lacking: list, asked: bool = False) -> list:
    """The sentences that carry `lacking` (`Years.lacking`), one instruction to each, the
    latest filed year first. What an older year holds that the last was filed without may have
    been left out of that on purpose, so it is asked whether it belongs, unless the caller
    just did (`asked`)."""
    said = []
    for source, wanted in lacking:
        again = _enter_again(years, source, wanted)
        if again:
            one = len(wanted) == 1
            said.append(f"enter {_listed(wanted)} of period {source.id} there again, "
                        f"{'' if one else 'each '}with the day it was made ({again})")
            continue
        call = _call(years, source, wanted)
        if source.id == years.filed[0].id:
            said.append(f"carry over the removals of period {source.id} ({call})")
            continue
        what = (f"{_listed(wanted)} of period {source.id}, which period {years.filed[0].id} "
                f"was filed without,")
        one, more = len(wanted) == 1, " too" * bool(said)
        said.append(f"carry over {what[:-1]} ({call})" if asked and not said else
                    f"if {what} belong{'s' * one} in the year, carry {'it' if one else 'them'} "
                    f"over{more} ({call})")
    return said


def carry_steps(db: Session, filed, target) -> list:
    """The sentences, each to be begun with a capital, that carry what `target`, the open
    period that restates the frozen period `filed`, lacks of the filed years over its dates;
    [] when there is nothing to carry. `target` None is a period not opened yet, and then none
    either where `filed` says no dates another could be opened over: the call is refused."""
    if target is None and None in _days(filed):
        return []
    years = _years(db, filed, target)
    return _steps(years, years.lacking())


def not_carried_warning(db: Session, run) -> Optional[str]:
    """The warning over a run of a restated year whose removals figures leave out live removals
    of the frozen years it restates: ones its period does not hold, or holds since the run was
    computed. None when they leave out none. A warning and no blocker: a restated year may
    really have none, and the filed year's records then stay as they were filed.

    Asked of the ledgers as they stand, of the run's own period: while that is open the call
    carries them into it, and once it is frozen too, into the next (`recompute_call`)."""
    own = db.get(ReportingPeriod, run.reporting_period_id) if run.reporting_period_id else None
    filed = [] if own is None else restated_periods(db, own.id)
    if not filed:
        return None
    years = Years(db, [db.get(ReportingPeriod, i) for i in filed], own)
    lacking, since = years.lacking(), _held_since(db, run, years)
    if not lacking and not since:
        return None
    said = [f"period {p.id}, which is frozen and holds {_held(records)} that period {own.id} "
            f"does not" for p, records in lacking] or [
                f"period {', '.join(map(str, filed))}, which is frozen,"]
    text = (f"reporting period {own.id} restates {'; and '.join(said)}"
            + (f"{' and' if not lacking else '; and'} period {own.id} holds {_held(since)} of "
               f"the restated year that run #{run.id} was computed without" if since else "")
            + f": no figure of run #{run.id} counts them. ")
    if not lacking or own.frozen:
        then = recompute_remedy(db, run, clears=lambda r: not_carried_warning(db, r) is None)
        if not lacking:
            return text + then
        then = then[0].lower() + then[1:]
    else:
        steps = _steps(years, lacking, asked=True)
        then = ". ".join([steps[0], *(s[0].upper() + s[1:] for s in steps[1:]),
                          f"After that, {recompute_call(db, run)}"])
    return f"{text}If they belong in the restated year, {then}"


def _held_since(db: Session, run, years: Years) -> list:
    """The live records of the run's own period that are of a removal a filed year holds, and
    that the run froze no line for: it was computed before they were there. One dated after
    the day the run counts to is left out by any run (`removals.counted_by_as_of`)."""
    from .removals import counted_by_as_of
    theirs = [r for r in years.of(years.target)
              if (last := years.latest.get(years.first[r.id])) and not last.voided_at]
    counted = counted_by_as_of(
        theirs, run.removals_as_of or stored_day(years.target.end_date))[0]
    froze = {i for (i,) in db.query(RunRemovalLine.removal_record_id).filter(
        RunRemovalLine.run_id == run.id)} if counted else ()
    return [r for r in counted if r.id not in froze]


def not_carried_entry(db: Session, run) -> dict:
    """The warning as an entry of the object that prints a removals figure: a key only where
    there is something to say. Its last word is what puts it in the Warnings of a PDF
    (reports/export.py) and in those of the app's report page."""
    text = not_carried_warning(db, run)
    return {"removals_not_carried_warning": text} if text else {}


# --- the call ------------------------------------------------------------------------------------

def _days(period) -> tuple:
    return _parse_iso_date(period.start_date or ""), _parse_iso_date(period.end_date or "")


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
        steps = carry_steps(db, source, there)
        where = ("Open another over the same dates (POST /reporting_periods)" if there is None
                 else f"Period {there.id}, over the same dates, is open")
        raise RegisterRefused(409, ". ".join([
            f"reporting period {target.id} is frozen and takes no new run, so a removal carried "
            f"into it would be in none: nothing was carried", where,
            *(s[0].upper() + s[1:] for s in steps or [
                "it lacks none of the filed years' removals"])]))


def carry_removals(db: Session, org_id: int, source_id: int, target_id: int, *,
                   stands_for: list, instead: bool = False, actor: str,
                   actor_user_id: Optional[int], now: str) -> dict:
    """Copy into the open period `target_id` what it lacks of the removals of the frozen period
    `source_id`, both the organisation's own, once it is written which records stand for
    which (`stands_for`, "<filed id>:<id>" each; `instead` of what was said before). All or
    none.

    It looks, then writes, so it holds the organisation's lock, and the target period's row
    against a freeze: a run could never count what is copied into a period frozen meanwhile.
    That lock is FOR NO KEY UPDATE, which the insert of a row referencing the period does not
    wait for: held FOR UPDATE, it deadlocked with a removal typed in at the same moment, which
    had its submission hash and wanted the period. POST /removals takes neither lock: what it
    records meets the unique hash here, and the carry begins again and finds it there. No
    entity is asked for: none is withdrawn while a live removal is attributed to it."""
    from ..database import lock_organisation
    pairs = pairs_of(stands_for)
    if instead and not pairs:
        raise RegisterRefused(400, "instead takes back what was said of the records that "
                                   "stands_for names, and none was sent. Nothing was changed")
    voided = void_stamp(RemovalRecord, {}, _MOVED, actor, actor_user_id, now)
    for _ in range(_TRIES):
        lock_organisation(db, org_id)
        source, target = (db.query(ReportingPeriod).filter(ReportingPeriod.id == i)
                          .populate_existing().with_for_update(key_share=True).one()
                          for i in (source_id, target_id))
        _refuse_unless_restated(db, source, target)
        try:
            years, told = _years(db, source, target), ([], [], [], [])
            if pairs:
                told = say_standing(db, years.filed, target, pairs,
                                    instead={k.key: v for k, v in voided.items()}
                                    if instead else None)
                years = _years(db, source, target)
            copies = _copy(db, years, source, now)
            db.commit()
            break
        except IntegrityError:
            db.rollback()
    else:
        raise RegisterRefused(409, (
            f"removals were being recorded in reporting period {target_id} at the same moment, "
            f"so nothing was carried: send the call again"))
    answered = [{"filed_id": was, "id": here} for was, here in pairs if was != here]
    log.info("removals carried", extra={"fields": {
        "organisation_id": org_id, "from_reporting_period_id": source_id,
        "reporting_period_id": target_id, "removals": len(copies), "stands_for": answered,
        "instead": instead,
        "actor": actor, "actor_user_id": actor_user_id}})
    over = _over_reversed(db, _years(db, source, target), copies) if copies else []
    out = _answer(years, source, target, copies, answered, told, over)
    # Not frozen, it is no year that this one restates, and no text here speaks of it. Filed
    # with the 4 t that puts 5 t right, it left the copy of the 5 t in this one, unsaid.
    also = [p.id for p in _periods_of_its_dates(db, source)
            if not p.frozen and p.id != target.id]
    if copies and also:
        out["note"] += (
            f" Period {' and period '.join(map(str, also))}, over the same dates, "
            f"{'is' if len(also) == 1 else 'are'} open too. If one is frozen before this one, "
            f"what it puts right or voids stays here as it was copied: void that copy, with its "
            f"reversals (POST /removals/{{id}}/void?with_reversals=true), and carry over the "
            f"removals of that period.")
    return out


def _copy(db: Session, years: Years, source, now: str) -> list:
    """The copies, in `years.target`, of what it lacks and `source` is the last to hold."""
    target, copies, new = years.target, [], {}
    taken = {removal_hash_of(r) for r in years.of(target)}
    for r in dict((p.id, records) for p, records in years.lacking()).get(source.id, ()):
        c = RemovalRecord(organisation_id=r.organisation_id, created_at=now, carried=True,
                          stands_for_record_id=r.id, **{n: getattr(r, n) for n in _STATED})
        c.reporting_period_id = target.id
        # What the new period holds of the removal reversed: copied now, put right or typed in.
        named = years.own_word(r).reverses_record_id
        there = new.get(years.first.get(named)) or years.there(named)
        c.reverses_record_id = there.id if there is not None else named
        # The later of two alike has no hash, as the migration that keyed them left it
        # (6a0c3e1d9b42): both count, and the gate warns of them, as in the filed year.
        h = removal_hash_of(c)
        c.submission_hash = None if h in taken else h
        taken.add(h)
        db.add(c)
        db.flush()
        new[years.first[r.id]] = c
        copies.append({"id": c.id, "filed_id": r.id, "record_kind": c.record_kind,
                       "quantity_tco2e": c.quantity_tco2e,
                       "reverses_record_id": c.reverses_record_id})
    return copies


def _over_reversed(db: Session, years: Years, copies: list) -> list:
    """[(a removal, the t its live reversals re-emit)] of those that `copies` left with more
    lost than was removed: 4.5 t of a filed 5 t that is 4 t since. As the target's own books
    have it: the filed years' reversals are the same losses, and 2 t of an older year's removal
    came to 6 t over three filings."""
    lost = {}
    for r in years.of(years.target):
        if r.record_kind == "reversal":
            lost.setdefault(years.first.get(r.reverses_record_id, r.reverses_record_id),
                            []).append(r.quantity_tco2e)
    out = {}
    for i in (c["reverses_record_id"] for c in copies if c["reverses_record_id"]):
        r = years.there(i) or db.get(RemovalRecord, i)
        t = math.fsum(lost[years.first.get(i, i)])
        if t > r.quantity_tco2e and not math.isclose(t, r.quantity_tco2e):
            out[r.id] = (r, t)
    return list(out.values())


def _answer(years: Years, source, target, copies: list, answered: list, told: tuple,
            over: list) -> dict:
    """What the call did, `years` as they stood before the copies: what of `source` the period
    holds, what was voided there, what a later filed year judged, what the answers `told`
    besides (`say_standing`), and what of the copies is `over` (`_over_reversed`)."""
    (joined, back, moved, kept), there, voided, later = told, [], [], []
    for r in years.of(source):
        state, record = years.where(r)
        if record.reporting_period_id == target.id:
            (there if state == "there" else voided).append(
                {"filed_id": r.id, "id" if state == "there" else "voided_id": record.id})
        elif record.reporting_period_id != source.id:
            later.append({"filed_id": r.id, "id": record.id, "voided": state == "voided",
                          "reporting_period_id": record.reporting_period_id})
    own = {years.first[r.id] for r in years.of(source)}
    others = [r for r in years.of(target) if years.first[r.id] not in own]
    carried = [years.records[c["filed_id"]] for c in copies]
    beside = [r.id for r in years.may_be_put_right(source, carried)[1] if r in others]

    note = [f"Compute the period to freeze them into its inventory (POST /calculate/run with "
            f"reporting_period_id={target.id})." if copies else "Nothing was left to carry."]
    if back:
        more = f" and {len(back) - _NAMED} more" if len(back) > _NAMED else ""
        note.append("Taken back: that " + ", that ".join(
            f"record {r.id} is record {was}" for r, was in back[:_NAMED]) + more
            + ". Each is a removal of its own until it is said which it is.")
    if moved:
        note.append(f"Voided, as copied of another removal's record: {_listed(moved)}. What that "
                    f"was lost of is asked for again where it is lacking.")
    if voided:
        note.append("What was voided in the period is not put back, nor a reversal of it: if "
                    "one is real after all, record it again (POST /removals).")
    for p in dict.fromkeys(x["reporting_period_id"] for x in later):
        of = [x for x in later if x["reporting_period_id"] == p]
        for gone in (False, True):
            if ids := [str(x["filed_id"]) for x in of if x["voided"] == gone]:
                note.append(
                    f"Not copied from here: {', '.join(ids)}, which period {p}, filed later, "
                    + ("had voided." if gone else
                       f"holds: they are carried from there (POST /removals/carry?"
                       f"from_reporting_period_id={p}&reporting_period_id={target.id})."))
    if beside:
        note.append(
            f"Removals {', '.join(map(str, beside))} of the period count beside the copies. "
            f"Where one is a removal copied now, put right, void the copy with its reversals "
            f"(POST /removals/{{id}}/void?with_reversals=true, by its id in this answer), and "
            f"send this again with &stands_for=<the copy's filed_id>:<the other's id>.")
    # Told so by nobody, that is: of one that an answer led to, it said what the reader had not.
    if alike := [x for x in there if x["id"] in years.guessed and all(
            r.carried or r.id in years.guessed for r in years.between(
                *(years.records[i] for i in x.values())))]:
        more = f" and {len(alike) - _NAMED} more" if len(alike) > _NAMED else ""
        note.append(
            "By their fields alone, "
            + ", ".join(f"record {x['id']} is taken for record {x['filed_id']}"
                        for x in alike[:_NAMED]) + more
            + ". Where one is another removal, void it (POST /removals/{id}/void) and record it "
              "with what tells the two apart (its as_of_date, entity_id or storage_medium), and "
              "send this again.")
    note += joined_notes(joined, "send this again with &instead=true")
    note += [f"Record {a.id} of the period stays and states {a.quantity_tco2e} t, as record "
             f"{last.id} of period {last.reporting_period_id} does, which was filed after record "
             f"{here.id}. If that is not what it should be, void it ({years.voids(a)}) and "
             f"record it there as it is (POST /removals)." for a, last, here in kept]
    note += [f"Record {r.id} removed {r.quantity_tco2e} t and is reversed by {lost:g} t: more "
             f"than was removed cannot be re-emitted, so put right which of them is wrong."
             for r, lost in over]
    return {"from_reporting_period_id": source.id, "reporting_period_id": target.id,
            "carried": copies, "stands_for": answered, "already_there": there,
            "voided_there": voided, "judged_later": later,
            "others_there": [r.id for r in others], "note": " ".join(note)}

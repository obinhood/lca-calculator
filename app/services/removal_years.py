"""Which removal of one year is which of another's, and what a restated year lacks of the
filed years it restates.

A year restated in another reporting period has its removals in two books, and in one more
each time it is restated again. Which record is which was told by comparing fields, and that
cannot know that 4 t was typed in to put 5 t right. Measured on a7d08f05: every text asked the
reader, the answer was stored nowhere, and the next report asked again; the reversal of the
5 t was counted beside the 4 t's own year or lost; and a removal put right in one restatement,
found there to be none at all and voided, was asked for again in the next.

THE RECORD SAYS IT: `removal_records.stands_for_record_id`, the filed record it stands for.
The carry writes it on each copy (services/restated_removals.py), and the reader states it of
what was typed in (`say_standing`). A record that says nothing stands for the filed one that
has the submission it would have there (credit_identity), each for one, so two alike are two.
A reversal is told by the removal it re-emits, by whichever year's record of it is named.

THE LATEST YEAR JUDGES. A removal is followed from the first year that recorded it, voided
records included, and a new period lacks it as the last of the filed years to record it left
it: put right there, it is wanted as it was put right; voided there, it is not wanted, and nor
is a reversal of it, which has nothing left to re-emit. `Years.where` alone decides that, for
the texts, the tonnes they give and what the carry copies. Each had its own answer: a warning
over 5 t named a call that copied 15 t.

A VOID SETTLES WHAT IT WAS ABOUT, and no more (`Years._settles`). A copy taken out because
another record is the removal, and the copy of its reversal that had to go first, say nothing of
either: 4 t less 1 t was stated as 4 t, ready and without a word, for having obeyed that.
"""
import re
from typing import Optional

from sqlalchemy.orm import Session

from ..models import RemovalRecord, ReportingPeriod
from . import tenant_ids
from .carbon_register import RegisterRefused
from .credit_identity import REMOVAL_IDENTITY_FIELDS, removal_submission_hash
from .restatement import restated_periods


class Years:
    """The removals of the frozen periods `filed`, the latest filed first, and of `target`, a
    period that restates them; None while that is not opened yet."""

    def __init__(self, db: Session, filed: list, target: Optional[ReportingPeriod]):
        self.filed, self.target = filed, target
        periods = [*reversed(filed), *([] if target is None else [target])]
        self.at = {p.id: n for n, p in enumerate(periods)}
        rows = [] if not periods else db.query(RemovalRecord).filter(
            RemovalRecord.organisation_id == periods[0].organisation_id,
            RemovalRecord.reporting_period_id.in_(list(self.at))).order_by(
            RemovalRecord.id).populate_existing().all()
        self.records = {r.id: r for r in rows}
        # {a record's id: the id of the first record of the removal it is of}
        self.first = {}
        # By period, the oldest first: {that first id: its record there, the live one if any}
        self.held = [{} for _ in periods]
        for kind in ("removal", "reversal"):      # a reversal is told by what it re-emits
            self._tell([[r for r in rows if r.record_kind == kind and self.at[
                r.reporting_period_id] == n] for n in range(len(periods))])
        # What the last of the filed years to record each removal holds of it.
        self.latest = {}
        for held in self.held[:len(filed)]:
            self.latest.update(held)

    def _tell(self, by_period: list) -> None:
        earlier = {}                              # {a submission: the removals that had it}
        before = {}                               # {a removal: the last year's record of it}
        for held, records in zip(self.held, by_period):
            records = sorted(records, key=lambda r: (r.voided_at is not None, r.id))
            for r in records:
                if r.stands_for_record_id in self.first:
                    self._hold(held, self.first[r.stands_for_record_id], r)
            for r in records:
                if r.id not in self.first:
                    self._hold(held, next(
                        (k for k in earlier.get(self._stated(r), ())
                         if k not in held or (held[k].voided_at and not r.voided_at)), r.id), r)
            live = {self._stated(r, of=None) for r in records if not r.voided_at}
            voided = {}
            for r in records:
                if held[self.first[r.id]].voided_at:
                    voided.setdefault(self.first[r.id], []).append(r)
            for removal, rs in voided.items():
                del held[removal]
                if settled := [r for r in rs if self._settles(
                        r, held, before.get(removal), earlier, live)]:
                    held[removal] = settled[0]
            before.update({k: held[k] for r in records if (k := self.first[r.id]) in held})
            for r in records:
                same = earlier.setdefault(self._stated(r), [])
                if self.first[r.id] not in same:
                    same.append(self.first[r.id])

    def _settles(self, r, held: dict, before, earlier: dict, live: set) -> bool:
        """Whether the voided `r` says that the removal it is of is none. `held` and `live` are
        of its own period, `before` is what the last year before it holds of that removal and
        `earlier` the submissions of all those years. It does not where

        - it is a reversal voided with the record it named, and that settles nothing itself or
          is not the removal's any more;
        - it states what an older year did, and a later one puts that right: a copy of the 5 t
          that is 4 t since;
        - it was recorded again as it was, live in its period as another removal: the answer
          that said which one it stands for was wrong, not the record. Nor a reversal recorded
          again of the record that replaced the removal, whichever that is said to be."""
        if before is None:
            return True
        named = self.records.get(r.reverses_record_id)
        if (named is not None and named.voided_at
                and named.reporting_period_id == r.reporting_period_id
                and held.get(self.first[named.id]) is not named):
            return False
        stated = self._stated(r)
        return stated == self._stated(before) or (
            self._stated(r, of=None) not in live
            and self.first[r.id] not in earlier.get(stated, ()))

    def _hold(self, held: dict, removal: int, r) -> None:
        self.first[r.id] = removal
        if removal not in held or (held[removal].voided_at and not r.voided_at):
            held[removal] = r

    def _stated(self, r, of="its removal") -> str:
        """The submission of `r` whichever period it is of, and whichever year's record it
        names of the removal it reverses; whichever removal that is, with `of` None."""
        named = of and self.first.get(r.reverses_record_id, r.reverses_record_id)
        return removal_submission_hash(r.organisation_id, {
            **{n: getattr(r, n) for n in REMOVAL_IDENTITY_FIELDS}, "reporting_period_id": None,
            "reverses_record_id": named})

    def there(self, record_id: Optional[int]) -> Optional[RemovalRecord]:
        """The record of `target` that is of the same removal as this one, a live one if any."""
        return (self.held[-1].get(self.first.get(record_id)) if self.target is not None
                else None)

    def where(self, r) -> tuple:
        """What `target` has of the removal that `r`, a record of a filed year, is of:
        ("there", its record), ("voided", the record taken out, there or in the last filed year
        to record it) or ("lacking", the record of that last filed year, which is wanted)."""
        there = self.there(r.id)
        last = there or self.latest[self.first[r.id]]
        if last.voided_at:
            return "voided", last
        if there is not None:
            return "there", there
        reversed_ = self.records.get(r.reverses_record_id)
        if r.record_kind == "reversal" and reversed_ is not None:
            state, record = self.where(reversed_)
            # Not one that a year filed beside the void: it counted that loss of what it holds.
            if state == "voided" and (self.at[record.reporting_period_id]
                                      > self.at[last.reporting_period_id]):
                return state, record
        return "lacking", last

    def copied_from(self, r) -> Optional[RemovalRecord]:
        """The first filed record of its removal that `r`, one of `target`, states the same as;
        None for one that states something of its own."""
        for held in self.held[:self.at[r.reporting_period_id]]:
            was = held.get(self.first[r.id])
            if was is not None and self._stated(was) == self._stated(r):
                return was
        return None

    def voids(self, r) -> str:
        """The calls that void `r`: those of its live reversals first, without which its own is
        refused."""
        ids = [x.id for x in self.records.values()
               if x.reverses_record_id == r.id and not x.voided_at]
        return ", then ".join(f"POST /removals/{i}/void" for i in [*sorted(ids), r.id])

    def of(self, period) -> list:
        """The live records of `period`, a removal before what reverses it."""
        return sorted((r for r in self.records.values() if not r.voided_at
                       and r.reporting_period_id == period.id),
                      key=lambda r: (r.record_kind == "reversal", r.id))

    def lacking(self) -> list:
        """[(period, its records that are wanted in `target`)] for the filed periods with any,
        the latest filed first: each removal once, as the last of them to record it has it."""
        out = [(p, [r for r in self.of(p) if self.where(r) == ("lacking", r)])
               for p in self.filed]
        return [(p, records) for p, records in out if records]

    def may_be_put_right(self, period, wanted: list) -> tuple:
        """(those of `wanted`, records of `period`; the later records) where one of the second
        may be one of the first put right, which only the reader knows: live, of its kind, and
        of a removal that no year holds beside it."""
        last, years = {}, {}
        for n, held in enumerate(self.held):
            last.update(held)
            for k, r in held.items():
                if not r.voided_at:
                    years.setdefault(k, set()).add(n)
        later = [r for r in last.values()
                 if not r.voided_at and self.at[r.reporting_period_id] > self.at[period.id]]

        def may(a, b):
            return (a.record_kind == b.record_kind
                    and not years[self.first[a.id]] & years[self.first[b.id]])
        return ([r for r in wanted if any(may(r, x) for x in later)],
                sorted((x for x in later if any(may(r, x) for r in wanted)),
                       key=lambda x: (self.at[x.reporting_period_id], x.id)))


# --- what the reader states ---------------------------------------------------------------------

_PAIR = re.compile(r"\s*(\d{1,18})\s*:\s*(\d{1,18})\s*")


def pairs_of(stands_for) -> list:
    """[(filed id, id of what stands for it)] of the `stands_for` a caller sent; 400 for one
    that does not read."""
    out = []
    for text in stands_for or ():
        found = _PAIR.fullmatch(text)
        if found is None:
            raise RegisterRefused(400, (
                f"stands_for={text[:50]!r} does not read: give the id of the filed removal "
                f"record, a colon and the id of the record that stands for it, as in "
                f"stands_for=5:7. Nothing was changed"))
        out.append((int(found[1]), int(found[2])))
    return out


def say_standing(db: Session, filed: list, target, pairs: list) -> list:
    """Write that the second record of each pair stands for the first: `filed` are the periods
    that `target` restates, the latest filed first. Returns [{"filed_id", "id"}]; the caller
    holds the organisation's lock and commits. 404 for an id that is not the organisation's
    own, 409 with the reason where one record cannot stand for the other.

    What stands for a filed record is of `target`, or of a year filed in between. That record
    is in a filed run whose figures stay; what is written is which earlier removal it is, so
    the reports of its own year stop asking as well. Of a copy it is known already, so what is
    said of one is written on the first record of its removal: each names one, and the chain
    leads to the filed record."""
    for pair in pairs:
        for i in pair:
            tenant_ids.own(db, target.organisation_id, (RemovalRecord, i))
        years = Years(db, filed, target)
        was, here = (years.records.get(i) or db.get(RemovalRecord, i) for i in pair)
        _refuse_unless_it_may(years, was, here)
        first, mine = (years.records[years.first[r.id]] for r in (was, here))
        begun = years.at[first.reporting_period_id]
        if first is mine:
            if here.stands_for_record_id is None:
                here.stands_for_record_id = was.id        # told by its fields until now
        elif years.at[mine.reporting_period_id] < begun:
            first.stands_for_record_id = mine.id
        else:
            later = next(held[mine.id] for held in years.held[begun + 1:] if mine.id in held)
            before = years.at[was.reporting_period_id] < years.at[later.reporting_period_id]
            later.stands_for_record_id = (was if before else first).id
        db.flush()
    return [{"filed_id": f, "id": i} for f, i in pairs]


def _refuse_unless_it_may(years: Years, was, here) -> None:
    """RegisterRefused (409) unless `here` may be said to stand for `was`."""
    target, at = years.target, years.at

    def of(r):
        return ("no reporting period" if r.reporting_period_id is None
                else f"reporting period {r.reporting_period_id}")

    def refused(why: str, **context):
        return RegisterRefused(409, f"{why}. Nothing was changed", **context)
    if was.reporting_period_id not in [p.id for p in years.filed]:
        raise refused(
            f"removal record {was.id} is of {of(was)}, which period {target.id} does not "
            f"restate: what a record stands for is one of a frozen period over the same dates, "
            f"filed before its own")
    if at.get(here.reporting_period_id, -1) <= at[was.reporting_period_id]:
        raise refused(
            f"removal record {here.id} is of {of(here)}: what stands for record {was.id} is of "
            f"reporting period {target.id}, or of one it restates that was filed after period "
            f"{was.reporting_period_id}")
    for r, why in ((was, "it counts nowhere, so nothing stands for it"),
                   (here, "it counts nowhere, so it stands for nothing")):
        if r.voided_at:
            raise refused(f"removal record {r.id} was voided at {r.voided_at}: {why}",
                          voided_at=r.voided_at)
    if was.record_kind != here.record_kind:
        raise refused(f"removal record {was.id} is a {was.record_kind} and record {here.id} a "
                      f"{here.record_kind}: one does not stand for the other")
    mine, theirs = years.first[was.id], years.first[here.id]
    for held in years.held if mine != theirs else ():
        a, b = held.get(mine), held.get(theirs)
        if (held is years.held[-1] and a is not None and not a.voided_at
                and here.reporting_period_id != target.id and (first := years.copied_from(a))):
            # What the period holds is what was put right: it would count in place of `here`.
            raise refused(
                f"removal record {a.id} of {of(a)} is a copy of record {first.id}, and counts "
                f"there: if record {here.id} is that removal put right, void the copy "
                f"({years.voids(a)}) and send this again", removal_id=a.id)
        if a is None or b is None or a.voided_at or b.voided_at:
            continue
        if a.reporting_period_id == here.reporting_period_id:
            raise refused(
                f"removal record {a.id} of {of(a)} stands for record {was.id} already, and one "
                f"does. If it is the wrong one of the two, void it ({years.voids(a)}) and send "
                f"this again", removal_id=a.id)
        raise refused(
            f"removal records {a.id} and {b.id} of {of(a)} are two removals, and record "
            f"{here.id} is record {b.id} there: it stands for one", removal_id=b.id)


# --- what is voided in a filed year ---------------------------------------------------------------

def stood_for(db: Session, r) -> Optional[RemovalRecord]:
    """The filed record that the period of `r`, open and restating that one's, is asked for no
    more since `r` was voided; None where that settles none (`Years._settles`)."""
    period = r.reporting_period_id and db.get(ReportingPeriod, r.reporting_period_id)
    if not period or period.frozen:
        return None
    years = Years(db, [db.get(ReportingPeriod, i) for i in restated_periods(db, period.id)],
                  period)
    was = years.latest.get(years.first[r.id])
    return was if was is not None and not was.voided_at and years.there(r.id) is r else None


def still_counted(db: Session, r) -> list:
    """The live records of the periods that restate the period of `r` that are of the same
    removal, by period: what voiding `r` alone leaves counted."""
    from .run_integrity import _periods_of_its_dates
    period = r.reporting_period_id and db.get(ReportingPeriod, r.reporting_period_id)
    out = []
    for p in _periods_of_its_dates(db, period) if period else ():
        restated = restated_periods(db, p.id)
        if period.id in restated:
            there = Years(db, [db.get(ReportingPeriod, i) for i in restated], p).there(r.id)
            if there is not None and not there.voided_at:
                out.append(there)
    return out

"""Which removal of one year is which of another's, and what a restated year lacks of the
filed years it restates.

A year restated in another reporting period has its removals in two books, and in one more
each time it is restated again. Which record is which was told by comparing fields, and that
cannot know that 4 t was typed in to put 5 t right. Measured on a7d08f05: every text asked the
reader, the answer was stored nowhere, and the next report asked again; the reversal of the
5 t was counted beside the 4 t's own year or lost; and a removal put right in one restatement,
found there to be none at all and voided, was asked for again in the next.

THE RECORD SAYS IT: `removal_records.stands_for_record_id`, the record it stands for. The
carry writes it on each copy (services/restated_removals.py), and the reader states it of what
was typed in (services/removal_answers.py), or that it is a removal of its own: that one names
itself. What the reader says goes before what the fields say. A record that says nothing stands
for the one that states the same in the last year before to record it (credit_identity), each
for one, so two alike are two. Not for what a later year put right, nor for a typo voided where
it was made: a new 5 t was taken for the filed 5 t that is 4 t since, and the 4 t was lost. A
reversal is told by the removal it re-emits, by whichever year's record of it is named.

THE LATEST YEAR JUDGES. A removal is followed from the first year that recorded it, voided
records included, and a new period lacks it as the last of the filed years to record it left
it: put right there, it is wanted as it was put right; voided there, it is not wanted, and nor
is a reversal of it, which has nothing left to re-emit. `Years.where` alone decides that, for
the texts, the tonnes they give and what the carry copies. Each had its own answer: a warning
over 5 t named a call that copied 15 t.

A VOID SETTLES WHAT IT WAS ABOUT, and no more (`Years._settles`). A removal is voided with its
reversals (carbon_register.void_removal), and those say nothing of their own: 4 t less 1 t was
stated as 4 t, ready and without a word, for having obeyed that. A reversal voided by itself,
before or after, was never lost. One that nobody said was the filed one, and that no filed run
counted as it, settles nothing of that: a new 4 t, recorded again with what tells it from the
filed 4 t as its answer asked, had taken the filed one with it, 6 t for 10.
"""
from functools import cache
from operator import ne
from typing import Optional

from sqlalchemy.orm import Session

from ..models import RemovalRecord, ReportingPeriod
from .carbon_register import void_calls
from .credit_identity import REMOVAL_IDENTITY_FIELDS, removal_submission_hash
from .restatement import restated_periods


class Years:
    """The removals of the frozen periods `filed`, the latest filed first, and of `target`, a
    period that restates them; None while that is not opened yet."""

    def __init__(self, db: Session, filed: list, target: Optional[ReportingPeriod],
                 apart: frozenset = frozenset()):
        """`apart` are ids of records that are not told by their fields."""
        self.filed, self.target, self.apart = filed, target, apart
        periods = [*reversed(filed), *([] if target is None else [target])]
        self.at = {p.id: n for n, p in enumerate(periods)}
        rows = [] if not periods else db.query(RemovalRecord).filter(
            RemovalRecord.organisation_id == periods[0].organisation_id,
            RemovalRecord.reporting_period_id.in_(list(self.at))).order_by(
            RemovalRecord.id).populate_existing().all()
        self.db, self.records = db, {r.id: r for r in rows}
        # Each call that voided a removal, by its period and moment.
        self.voids_at = {(r.reporting_period_id, r.voided_at) for r in rows
                         if r.voided_at and r.record_kind == "removal"}
        self.filed_at = {p.id: p.frozen_at for p in periods}
        # {a record's id: the id of the first record of the removal it is of}
        self.first = {}
        # {the id of a record told by its fields alone: the one before it that states the same}
        self.guessed = {}
        # By period, the oldest first: {that first id: what the period holds of the removal, a
        # live record, or a voided one that says it is none}
        self.held = [{} for _ in periods]
        for kind in ("removal", "reversal"):      # a reversal is told by what it re-emits
            self._tell([[r for r in rows if r.record_kind == kind and self.at[
                r.reporting_period_id] == n] for n in range(len(periods))])
        # What the last of the filed years to record each removal holds of it.
        self.latest = {}
        for held in self.held[:len(filed)]:
            self.latest.update(held)

    def _tell(self, by_period: list) -> None:
        before = {}                               # {a removal: the last year's record of it}
        stated = {}                               # {a removal: what the years before stated}
        real = set()                              # the removals that a year before counted
        for held, records in zip(self.held, by_period):
            records = sorted(records, key=lambda r: (r.voided_at is not None, r.id))
            by = self._of_which(records, [r for k, r in before.items() if k in real])
            live = [r for r in records if not r.voided_at]
            replaced = {r.stands_for_record_id for r in live}     # one of the same year too
            new = [r for r in live if (was := before.get(self.first[r.id])) is None
                   or self._stated(was) != self._stated(r)]
            told = {}
            for removal, rs in by.items():
                now = [r for r in rs if not r.voided_at]
                none = [r for r in rs if not now and self._settles(
                    r, before.get(removal), stated.get(removal, ()), new)]
                if now:
                    told[removal] = next((r for r in now if r.id not in replaced), now[0])
                elif none:
                    told[removal] = max(none, key=lambda r: (r.voided_at, r.id))
            held.update(told)
            before.update(told)
            real.update(k for k, r in told.items() if not r.voided_at)
            for removal, rs in by.items():
                stated.setdefault(removal, set()).update(self._stated(r) for r in rs)

    def _of_which(self, records: list, before: list) -> dict:
        """{a removal: the `records`, of one period and the live ones first, that are of it}.
        `before` are those that one may be told to stand for by its fields."""
        by, mine, alike = {}, {r.id for r in records}, {}
        for was in before:
            alike.setdefault(self._stated(was), []).append(was)

        def tell(r, removal):
            self.first[r.id] = removal
            by.setdefault(removal, []).append(r)
        for r in records:
            if r.stands_for_record_id == r.id:            # said to be a removal of its own
                tell(r, r.id)
            elif r.stands_for_record_id in self.first and r.stands_for_record_id not in mine:
                tell(r, self.first[r.stands_for_record_id])
        for r in records:
            if r.id in self.first or r.stands_for_record_id in mine:
                continue
            # What was voided before its year was filed was counted as none of these.
            # A copy that says nothing any more was of what an answer said, and took back.
            was = None if r.id in self.apart or r.carried or r.voided_at and r.voided_at <= (
                self.filed_at[r.reporting_period_id] or r.voided_at) else next(
                (w for w in alike.get(self._stated(r), ()) if all(
                    x.voided_at and not r.voided_at for x in by.get(self.first[w.id], ()))), None)
            if was is not None:
                self.guessed[r.id] = was
            tell(r, r.id if was is None else self.first[was.id])
        # What puts right a record of its own year, once that one is told.
        left = [r for r in records if r.id not in self.first]
        while left:
            r = next((r for r in left if r.stands_for_record_id in self.first), left[0])
            tell(r, self.first.get(r.stands_for_record_id, r.id))
            left.remove(r)
        return by

    def _settles(self, r, before, stated, new: list) -> bool:
        """Whether the voided `r` says that the removal it is of is none. `before` is what the
        last year before its own holds of that removal, `stated` the submissions of all those
        years, and `new` the live records of its own year that state what no year did before of
        their removals. It does not where

        - it is a reversal voided with its removal, in one call: it had to go too, whichever
          record of that it names and whatever was said of the two since;
        - it states what an older year did, and a later one puts that right: a copy of the 5 t
          that is 4 t since;
        - it was recorded again as it was, once it was voided, as another removal: the answer
          that said which one it stands for was wrong, not the record."""
        if before is None:
            return True
        if r.record_kind == "reversal" and (r.reporting_period_id, r.voided_at) in self.voids_at:
            return False
        mine = self._stated(r)
        return mine == self._stated(before) or (mine not in stated and not any(
            (x.created_at is None or x.created_at >= r.voided_at)
            and self._stated(x, of=None) == self._stated(r, of=None) for x in new))

    def between(self, a, b) -> list:
        """The records whose word for what they stand for makes `a` and `b` one removal."""
        def up(r):
            out = []
            while r is not None and r not in out:
                out.append(r)
                r = self.records.get(r.stands_for_record_id) or self.guessed.get(r.id)
            return out
        a, b = up(a), up(b)
        return [r for r in a if r not in b] + [r for r in b if r not in a]

    def own_word(self, r) -> RemovalRecord:
        """The record that says for itself what `r` re-emits: `r`, or the one it was carried
        from. A copy names the record of what its removal was said to be, rightly or not."""
        while r.carried and (was := self.records.get(r.stands_for_record_id)) is not None:
            r = was
        return r

    def _stated(self, r, of="its removal") -> str:
        """The submission of `r` whichever period it is of, and whichever year's record it
        names of the removal it reverses; whichever removal that is, with `of` None."""
        named = self.own_word(r).reverses_record_id
        named = of and self.first.get(named, named)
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
        reversed_ = self.records.get(self.own_word(last).reverses_record_id)
        if r.record_kind == "reversal" and reversed_ is not None:
            state, record = self.where(reversed_)
            # Not one that a year filed beside the void: it counted that loss of what it holds.
            if state == "voided" and (self.at[record.reporting_period_id]
                                      > self.at[last.reporting_period_id]):
                return state, record
        return "lacking", last

    def copied_from(self, r) -> Optional[RemovalRecord]:
        """The first live filed record of its removal that `r`, one of `target`, states the same
        as; None for one that states something of its own, or only what was voided."""
        for held in self.held[:self.at[r.reporting_period_id]]:
            was = held.get(self.first[r.id])
            if (was is not None and not was.voided_at
                    and self._stated(was) == self._stated(r)):
                return was
        return None

    def voids(self, r) -> str:
        """The calls that void `r` (`carbon_register.void_calls`)."""
        return void_calls(self.db, r)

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
        of a removal that no year holds beside it. Where two filed removals are alike but for
        one field, one typed in like the second may still be the first put right: 4 t for the
        filed 4 t, or for the 5 t."""
        last, years = {}, {}
        for n, held in enumerate(self.held):
            last.update(held)
            for k, r in held.items():
                if not r.voided_at:
                    years.setdefault(k, set()).add(n)
        later = [r for r in last.values()
                 if not r.voided_at and self.at[r.reporting_period_id] > self.at[period.id]]

        @cache
        def fields(r):
            return tuple(self.first.get(v, v) if n == "reverses_record_id" else v
                         for n in REMOVAL_IDENTITY_FIELDS if n != "reporting_period_id"
                         for v in [getattr(r, n)])

        def may(a, b):
            if a.record_kind != b.record_kind or a.reporting_period_id == b.reporting_period_id:
                return False
            return (not years[self.first[a.id]] & years[self.first[b.id]] or (
                b.id in self.guessed and self.at[b.reporting_period_id] not in years[
                    self.first[a.id]] and sum(map(ne, fields(a), fields(b))) == 1))
        return ([r for r in wanted if any(may(r, x) for x in later)],
                sorted((x for x in later if any(may(r, x) for r in wanted)),
                       key=lambda x: (self.at[x.reporting_period_id], x.id)))


# --- what a record is taken for, and a void leaves ----------------------------------------------

def _restating(db: Session, r) -> Optional[Years]:
    """The years that the period of `r`, open, restates, with it; None where it is not open or
    restates none."""
    period = r.reporting_period_id and db.get(ReportingPeriod, r.reporting_period_id)
    filed = restated_periods(db, period.id) if period and not period.frozen else []
    return Years(db, [db.get(ReportingPeriod, i) for i in filed], period) if filed else None


def told_by_their_fields(db: Session, r, *along) -> dict:
    """{the id of `r`, and of each of `along`, records of its period: the live filed record it is
    taken for by its fields alone}, without those that are taken for none."""
    years = _restating(db, r)
    return {} if years is None else {
        x.id: was for x in (r, *along)
        if (was := years.guessed.get(x.id)) is not None and not was.voided_at}


def stood_for(db: Session, r, along: list, taken: dict) -> tuple:
    """(the filed record that `r`, voided, stood for in its period, open and restating that
    one's, None for none; the live record that is taken for that one now, by its fields alone,
    None where the period is asked for it no more; [(x, the filed record it put right, None for
    none)] for each of `along`, the reversals voided with it, that no carry brings back as it
    was). `taken` is what they were taken for before (`told_by_their_fields`)."""
    years = _restating(db, r)
    if years is None:
        return None, None, [(x, None) for x in along]

    def filed(x):
        was = years.latest.get(years.first[x.id])
        return was if was is not None and not was.voided_at else None
    there = years.there(r.id)
    now = there if there is not None and not there.voided_at else None
    return (filed(r) if there is not None and (now is None or now.id in years.guessed) else None,
            now,
            [(x, was) for x in along if x.id not in taken and (
                (was := filed(x)) is None or years._stated(was) != years._stated(x))])


def tied_to(db: Session, r, taken: Optional[RemovalRecord]) -> list:
    """[(a live filed record, the one it was said to be)] of the removal of `r`, voided in the
    period, open, that restates theirs, or of the record it was only `taken` for. The void
    leaves that answer, and says of both that they are none: 2 t less 1 t went with a 4 t that
    was once said to be it."""
    years = _restating(db, r)
    return [] if years is None else [
        (x, was) for p in reversed(years.filed) for x in years.of(p)
        if years.first[x.id] == years.first[(taken or r).id] and not x.carried
        and (was := years.records.get(x.stands_for_record_id)) not in (None, x)]


def lost_of(db: Session, r) -> list:
    """The live reversals of the period of `r` that name another year's record of its removal,
    where no other live record of that period is of it: they re-emit `r`. A loss carried before
    its removal was names the filed year's, and stayed when that was voided with its reversals:
    1 t was lost of nothing."""
    period = r.reporting_period_id and db.get(ReportingPeriod, r.reporting_period_id)
    filed = restated_periods(db, period.id) if period else []
    if not filed:
        return []
    years = Years(db, [db.get(ReportingPeriod, i) for i in filed], period)
    of, own = years.first.get(r.id), years.of(period)
    if any(x is not r and x.record_kind == r.record_kind and years.first[x.id] == of
           for x in own):
        return []
    return [x for x in own if x.record_kind == "reversal" and x.reverses_record_id != r.id
            and years.first.get(x.reverses_record_id) == of]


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

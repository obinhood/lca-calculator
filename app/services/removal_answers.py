"""What the reader says of two records of a removal: `stands_for` of POST /removals/carry, and
`stands_for_record_id` of POST /removals.

The answer is written on the record (services/removal_years.py), so that every year knows it.

ANSWERS ADD UP. Each filed year is asked about by its own record, and the 4 t that is the first
year's 5 t and the second's 4.5 t makes those one removal; so it does the 5 t and the 4 t that
one year was filed with for one. Whether a second answer corrects the first instead, no field
says. Replaced without a word, a first that was right lost what had been re-emitted of it, 4 t
for 3.5 t; added without a word, a first that was wrong lost a removal, 10 t for 15 t. So it is
added, the caller is told which filed records are one from then on, and `instead` takes back
what was said before, and whatever followed from it, which is asked for again. A pair of one
record twice does only that: a void leaves the answers about the filed records, and names them.

WHAT A RECORD WAS ONLY TAKEN FOR, by its fields, nobody had said, so it gives way to what is
said of that record, and to an answer by which a filed year would hold a removal twice. Written
as if it had been said, the guess about a 4 t that is the second year's 5 t put right made that
5 t the first year's 4 t, on a filed record: 4 t for 8. A guess about the removal spoken of
that an answer took back stays taken back: the record names itself. In the period restated that
is asked, as there the record would go on counting beside the one said to be that removal.
"""
import re
from typing import Optional

from sqlalchemy.orm import Session

from ..models import RemovalRecord
from . import tenant_ids
from .carbon_register import RegisterRefused
from .removal_years import Years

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


def say_standing(db: Session, filed: list, target, pairs: list, *, made=None,
                 instead: Optional[dict] = None) -> tuple:
    """Write that the second record of each pair stands for the first: `filed` are the periods
    that `target` restates, the latest filed first. The caller holds the organisation's lock and
    commits. 404 for an id that is not the organisation's own, 409 with the reason where one
    record cannot stand for the other. `made` is a record that the call itself makes, whose id
    no reader has seen. `instead`, the fields that void a record, takes back what was said
    before (`_said_of`), and a pair of one record twice says nothing more than that.

    Returns ([(filed records, the first of a pair, the second)] where the answer makes those and
    the first one removal, which it does not say (`_joined`), [(a record, the id of the one it
    was, as said or by its fields)] for what was taken back and not given again, [the reversals
    voided, as copied of a record that is not of their removal], [(a copy of `target`, the filed
    record it goes on stating, the second of a pair)] where a year filed since has the last word
    and says other than that second one (`_overruled`)).

    What stands for a filed record is of `target`, or of a year filed since, or was filed beside
    it: a year that held the 5 t and the 4 t it should have been. That record is in a filed run
    whose figures stay; what is written is which removal it is, so the reports of its own year
    stop asking as well."""
    for pair in pairs:
        for i in pair:
            tenant_ids.own(db, target.organisation_id, (RemovalRecord, i))
    years = Years(db, filed, target)
    said = [tuple(years.records.get(i) or db.get(RemovalRecord, i) for i in p) for p in pairs]
    # What is said of a record goes before what its fields say, where that is an older year's:
    # 4 t is the 5 t of the second year put right, and maybe not the first year's 4 t.
    apart = {here.id for was, here in said if (like := years.guessed.get(here.id))
             and years.first[here.id] != years.first.get(was.id)
             and years.at[like.reporting_period_id] < years.at.get(was.reporting_period_id, 0)}
    years = Years(db, filed, target, apart)
    back: dict = {}
    if instead:
        for records in (_said_of, _in_its_place):
            found = records(years, said)
            for r in found:
                was = r.stands_for_record_id or getattr(years.guessed.get(r.id), "id", r.id)
                if not r.voided_at and was != r.id:
                    back.setdefault(r, was)
                r.stands_for_record_id = None
            apart |= {r.id for r in found}
            db.flush()
            years = Years(db, filed, target, apart)
    while alike := _only_alike(years, said):
        apart |= alike
        years = Years(db, filed, target, apart)
    joined, kept = [], []
    for was, here in said:
        _refuse_unless_it_may(years, was, here, made, instead)
        if was is here:
            continue                     # what was said of it is taken back, and nothing new said
        if others := [r for r in _joined(years, was, here) if (r, here) not in said]:
            joined.append((others, was, here))
        if one := _overruled(years, was, here):
            kept.append((*one, here))
        _write(years, was, here)
        db.flush()
        years = Years(db, filed, target, apart)
    moved = _misplaced(years) if instead else []
    for c in moved:
        c.stands_for_record_id = None
        for name, value in instead.items():
            setattr(c, name, value)
    db.flush()
    now = _stay_apart(years, apart, {years.first[here.id] for _, here in said},
                      {r.id: was for r, was in back.items()})
    return joined, [(r, was) for r, was in back.items()
                    if r.stands_for_record_id in (None, r.id)
                    and getattr(now.guessed.get(r.id), "id", None) != was], moved, kept


def _stay_apart(years: Years, apart: set, said: set, back: dict) -> Years:
    """Write on each record of `apart` that its fields would make one with another again that it
    names itself, and return how the years read then. One that was taken for the same record
    before (`back`), where neither is of the removals `said`, is left to its fields: that the
    4.5 t is the 4 t says nothing of the two years' 5 t, which would be asked for twice."""
    while True:
        now = Years(years.db, years.filed, years.target)
        again = [i for i in apart & now.guessed.keys()
                 if back.get(i) != now.guessed[i].id
                 or {years.first[i], years.first[now.guessed[i].id]} & said]
        if not again:
            return now
        for i in again:
            years.records[i].stands_for_record_id = i
        years.db.flush()


def _only_alike(years: Years, said: list) -> set:
    """The ids of the records told by their fields alone that would make a filed year hold one of
    the removals of a pair twice."""
    first, out = years.first, set()
    live = [r for r in years.records.values() if not r.voided_at
            and r.reporting_period_id != years.target.id]
    for was, here in said:
        if {was.id, here.id} <= first.keys() and (a := first[was.id]) != (b := first[here.id]):
            theirs = {r.reporting_period_id: r for r in live if first[r.id] == a}
            for r in live:
                if first[r.id] == b and r.reporting_period_id in theirs:
                    out |= {x.id for x in [*years.between(here, r), *years.between(
                        was, theirs[r.reporting_period_id])] if x.id in years.guessed}
    return out


def _joined(years: Years, was, here) -> list:
    """The filed records that no carry made and that are the same removal as `was` once `here`
    stands for that, where nobody has said so: what `here` was said to be before or is taken
    for, what is only taken for `was`, and what stands for it in the year `here` is of."""
    a, b = years.first[was.id], years.first[here.id]
    return [] if a == b else [
        r for r in years.records.values() if r not in (was, here) and not r.voided_at
        and not r.carried and r.reporting_period_id != years.target.id
        and (years.first[r.id] == b or years.first[r.id] == a and (
            r.id in years.guessed or r.reporting_period_id == here.reporting_period_id))]


def _overruled(years: Years, was, here) -> Optional[tuple]:
    """(the copy that `years.target` holds of the removal of `was`, the filed record it states
    the same as) where that record was filed after `here` and says other than it does. The copy
    is what the year last filed has, so it stays, and the caller is told."""
    a = years.held[-1].get(years.first[was.id])
    if a is None or a.voided_at or here.reporting_period_id == years.target.id:
        return None
    last = _last_word(years, was, here)
    return (a, last) if (years.at[last.reporting_period_id] > years.at[here.reporting_period_id]
                         and years._stated(a) == years._stated(last) != years._stated(here)
                         ) else None


def _last_word(years: Years, was, here):
    """What the filed years hold last of the removal of both, once `here`, filed, stands for
    `was`: of two of one year the one of `here`."""
    a, b = (years.latest[years.first[r.id]] for r in (was, here))
    return a if years.at[a.reporting_period_id] > years.at[b.reporting_period_id] else b


def joined_notes(joined: list, again: str) -> list:
    """The sentences that name what an answer makes one removal and does not say (`_joined`);
    `again` is the call that says it with `instead`, its first pair left out."""
    return ["Record " + str(here.id) + " is " + " and ".join(
        f"record {a.id} of period {a.reporting_period_id}" for a in others)
        + f" as well, so {'that' if len(others) == 1 else 'those'} and record {b.id} of period "
          f"{b.reporting_period_id} are one removal from now on. If record {here.id} is only the "
          f"last of these, {again.format(was=b, here=here)}, which takes back what was said of "
          f"it before; if it is only another of them, with that one's id in place of {b.id} too."
        for others, b, here in joined]


# --- what is taken back -------------------------------------------------------------------------

def _answers(years: Years, of: set) -> list:
    """The records whose word, or whose fields, make the removals `of` what they are: every
    answer, for one about a record may be kept on another (`_write`), and no copy, which is what
    its record is."""
    return [r for r in years.records.values() if years.first[r.id] in of and not r.carried
            and (r.stands_for_record_id or r.id in years.guessed)]


def _said_of(years: Years, said: list) -> list:
    """The answers that make the second record of a pair one with others."""
    return [r for _, here in said if here.id in years.first
            for r in [*_answers(years, {years.first[here.id]}), *_voided_for(years, here)]]


def _voided_for(years: Years, here) -> list:
    """The copies of the removal of `here` that were voided in its own period or a later one.
    That says nothing any more once the answers are taken back, for it was done because `here`
    was that removal: 0.5 t lost of a filed 2 t was asked for no more."""
    return [r for r in years.records.values() if r.voided_at and r.carried
            and years.first[r.id] == years.first[here.id]
            and years.at[r.reporting_period_id] >= years.at[here.reporting_period_id]]


def _in_its_place(years: Years, said: list) -> list:
    """The answers that make a record typed in stand for the first of a pair where the second
    does: in the period of the second, or in the target."""
    out, voided = set(), []
    for was, here in said:
        for n in {years.at.get(here.reporting_period_id), len(years.held) - 1} - {None}:
            r = years.held[n].get(years.first.get(was.id))
            if r not in (None, was, here) and not r.voided_at and not r.carried:
                out.add(years.first[r.id])
                voided += _voided_for(years, r)
    return [*_answers(years, out), *voided]


def _misplaced(years: Years) -> list:
    """The reversals that a carry copied into the target against a record that is not, or no
    more, of the removal they re-emit."""
    def of(r):
        return years.first.get(r.reverses_record_id, r.reverses_record_id)
    return [c for c in years.of(years.target) if c.record_kind == "reversal" and c.carried
            and of(c) != of(years.own_word(c))]


# --- what is written ----------------------------------------------------------------------------

def _write(years: Years, was, here) -> None:
    """The later of the first records of the two removals names the earlier. Of two of one
    period `here` names `was`: which of them counts from then on is told by that."""
    a, b = (years.records[years.first[r.id]] for r in (was, here))
    beside = was.reporting_period_id == here.reporting_period_id
    named = here.stands_for_record_id or getattr(years.guessed.get(here.id), "id", None)
    if named == here.id:                       # said to be a removal of its own until now
        named = None
    if a is b:
        if beside and was.stands_for_record_id == here.id:
            was.stands_for_record_id = None
            years.db.flush()              # one live record of a period names each, at any moment
            here.stands_for_record_id = was.id
            years.db.flush()
            was.stands_for_record_id = named
        elif here.id in years.guessed:
            here.stands_for_record_id = was.id            # told by its fields until now
        return
    if beside and named:
        here.stands_for_record_id = was.id
        years.db.flush()
        if was is a:
            was.stands_for_record_id = named
            return
    at = {r.id: years.at[r.reporting_period_id] for r in (was, a, b)}
    later, earlier = (a, b) if at[b.id] < at[a.id] else (b, a)
    # One live record of a period names each: one filed beside it names that one.
    there = years.held[at[later.id]].get(earlier.id)
    if there is not None and not there.voided_at:
        earlier = there
    elif later is b and at[was.id] < at[b.id]:
        earlier = was
    later.stands_for_record_id = earlier.id


def _refuse_unless_it_may(years: Years, was, here, made, instead) -> None:
    """RegisterRefused (409) unless `here` may be said to stand for `was`, or, with `instead`, to
    be a removal of its own where they are one record."""
    target, at = years.target, years.at

    def of(r):
        return ("no reporting period" if r.reporting_period_id is None
                else f"reporting period {r.reporting_period_id}")

    def refused(why: str, **context):
        return RegisterRefused(409, f"{why}. Nothing was changed", **context)
    it = "the removal sent" if here is made else f"removal record {here.id}"
    if was.reporting_period_id not in [p.id for p in years.filed]:
        raise refused(
            f"removal record {was.id} is of {of(was)}, which period {target.id} does not "
            f"restate: what a record stands for is one of a frozen period over the same dates, "
            f"filed before its own")
    own = was is here and bool(instead)
    if not own and (was is here or at.get(here.reporting_period_id, -1)
                    < at[was.reporting_period_id]):
        raise refused(
            f"{it} is of {of(here)}: what stands for record {was.id} is another record of "
            f"reporting period {target.id}, or of one it restates that was not filed before "
            f"period {was.reporting_period_id}")
    for r, why in ((was, "it counts nowhere, so nothing stands for it"),
                   (here, "it counts nowhere, so it stands for nothing")):
        if r.voided_at:
            raise refused(f"removal record {r.id} was voided at {r.voided_at}: {why}",
                          voided_at=r.voided_at)
    if was.record_kind != here.record_kind:
        raise refused(f"removal record {was.id} is a {was.record_kind} and "
                      f"{it.removeprefix('removal ')} a {here.record_kind}: one does not stand "
                      f"for the other")
    if own:
        return
    a = years.held[-1].get(years.first[was.id])
    b = here if here.reporting_period_id == target.id else years.held[-1].get(
        years.first[here.id])
    if a is None or a.voided_at or a is b and not (
            a.carried and a.stands_for_record_id == was.id
            and years._stated(a) != years._stated(here)):
        return
    # What the period holds of the one would count in place of `here`, or beside it.
    if b is not here and (first := years.copied_from(a)):
        if (b is None or b.voided_at) and years._stated(a) == years._stated(
                _last_word(years, was, here)):
            return                   # it states what the filed years hold last of the removal
        why = (f"removal record {a.id} of {of(a)} "
               + (f"states what record {first.id} does" if a.id in years.guessed else
                  f"is a copy of record {first.id}")
               + f", and counts there: if {it.removeprefix('removal ')} is that removal put "
                 f"right, void {'that one' if a.id in years.guessed else 'the copy'} "
                 f"({years.voids(a)}) and send this again")
    elif b is not None and not b.voided_at:
        why = (f"removal record {a.id} of {of(a)} "
               + (f"states what record {years.guessed[a.id].id} does, and is taken for it"
                  if a.id in years.guessed else f"stands for record {was.id} already")
               + ("" if b is here else f", and record {b.id} for record {here.id}")
               + f": one does. If it is the wrong one of the two, void it ({years.voids(a)})"
               + ("" if b is here else f", or if record {b.id} is, that ({years.voids(b)}),")
               + " and send this again")
    else:
        return
    if not a.carried:
        why += "; if it is another removal, " + (
            f"record this one without stands_for_record_id and say which it is by POST "
            f"/removals/carry?from_reporting_period_id={was.reporting_period_id}&"
            f"reporting_period_id={target.id}&stands_for={was.id}:<its id>&instead=true"
            if here is made else
            "send this again with &instead=true, which takes back what was said of it")
    raise refused(why, removal_id=a.id)

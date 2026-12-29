"""What a gate says as filed, and the call that clears it.

One sentence did two jobs. A gate's text is EVIDENCE: the evidence pack's content_hash
covers the blockers and warnings of its sections 7, 9 and 11, so a better sentence would
move the stamp of every run already filed. It is also what a reader is told to do, and
there it failed: "recompute", "assert the missing fact" and "fix the activity attribution"
name no call, and "DELETE the row and upload it corrected" names one that leaves a row a run
froze in every later run (it erases its text only).

So a gate keeps the two apart. `GateTexts` holds each text AS FILED, which is all the pack
hashes, and beside it the call that clears it, which the reports print in place of the old
ending and the pack states under current_state.remedies. The call is worked out only when it
is asked for, because it reads the data as it is now: whether a recomputation that clears the
refusal is on file, and which facts are still missing.

A step below names a call the API accepts, with the ids it needs, and returns None once there
is nothing left to do but compute the run again.
"""
from functools import cached_property
from typing import Callable, Iterable, List, Optional

from sqlalchemy.orm import Session

from .run_integrity import next_period, recompute_remedy

# Characters of ids one call carries. A server is asked to take a URI of 8,000 octets
# (RFC 9110, 4.1), and a call has a path, a host and other parameters beside its ids.
_IDS_LENGTH = 6000
# Entities one text says how to correct, a call each, before it counts the rest.
_CORRECTED = 20
VOID = "POST /activities/{activity_id}/void, with a reason"
VOID_REMOVAL = "POST /removals/{removal_id}/void, with a reason"
SCREEN = "screen the activities (POST /activities/screen)"
BIND_ONE = "POST /mappings/{activity_id}/override?factor_id="
BIND = ("approve a row's suggested factor (POST /mappings/{activity_id}/approve) or bind one "
        f"({BIND_ONE})")


class GateTexts(list):
    """A gate's blockers, or its warnings: a list of the texts as filed."""

    def __init__(self):
        super().__init__()
        self._fixes = {}            # position -> (key, what is served first, remedy or None)

    def refuse(self, key: str, says: str, remedy: Optional[Callable[[], str]] = None, *,
               was: Optional[str] = None, filed: str = ""):
        """Add `says`, which `remedy()` clears. Runs were filed under `was` (None: `says`) and
        what it ended with, `filed`: hashed, and served no longer."""
        self._fixes[len(self)] = (key, says, remedy)
        self.append((says if was is None else was) + filed)

    def take(self, other: "GateTexts") -> None:
        for i, text in enumerate(other):
            if i in other._fixes:
                self._fixes[len(self)] = other._fixes[i]
            self.append(text)

    def raises(self, key: str) -> bool:
        return any(k == key for k, _, _ in self._fixes.values())

    def served(self) -> List[str]:
        """The texts a reader is given: each with the call that clears it."""
        now = [self._fixes.get(i, (None, text, None)) for i, text in enumerate(self)]
        return [f"{says}. {remedy()}" if remedy else says for _, says, remedy in now]

    def remedies(self) -> List[dict]:
        """Each text that has a call, as filed, beside it."""
        return [{"says": self[i], "remedy": fix()}
                for i, (_, _, fix) in self._fixes.items() if fix]


def served(gate: dict) -> dict:
    """`gate` as a report prints it. No key is added: only the texts name their calls."""
    return {**gate, "blockers": gate["blockers"].served(),
            "warnings": gate["warnings"].served()}


class Recompute:
    """`recompute_remedy` for the refusals of one `gate`, asked about one run.

    A later run is offered in place of this one only when the gate does not raise the same
    refusal over it: sound and current is not enough, since a recomputation made before the
    missing fact was stated repeats the refusal it is offered against."""

    def __init__(self, db: Session, run, gate: Callable[[Session, object], dict]):
        self.db, self.run, self.gate = db, run, gate
        self._memo, self._later = {}, {}

    def __call__(self, key: str, first: Optional[str] = None, **kw) -> str:
        return recompute_remedy(self.db, self.run, first=first, memo=self._memo,
                                clears=lambda r: not self._raised(r, key), **kw)

    def _raised(self, r, key: str) -> bool:
        if r.id not in self._later:
            self._later[r.id] = self.gate(self.db, r)
        return any(self._later[r.id][k].raises(key) for k in ("blockers", "warnings"))


def _first(ids: Iterable) -> tuple:
    """(those of `ids`, in their order, that one call carries; how many are left). Twenty were
    named of any number, so a call sent as printed left the refusal standing for the rest."""
    ids, room = [str(i) for i in ids], _IDS_LENGTH
    for n, i in enumerate(ids):
        room -= len(i) + 1
        if room < 0:
            return ids[:n], len(ids) - n
    return ids, 0


def _rest(left: int, joined: str = " ", unread: int = 0) -> str:
    """A remedy reads the data as it is now, so what is left is named once the rest is done.
    `unread`: more it did not look at, some of which may need nothing."""
    return (f"{joined}and {'up to ' if unread else ''}{left + unread} more, named here once "
            f"these are done") if left + unread else ""


def named(ids: Iterable, unread: int = 0) -> str:
    shown, left = _first(sorted(set(ids)))
    return ", ".join(shown) + _rest(left, unread=unread)


def steps(*parts: Optional[str]) -> Optional[str]:
    """The steps there is something left for, one after another."""
    return "; ".join(p for p in parts if p) or None


def period_of(db: Session, run) -> str:
    """The `reporting_period_id=` a declaration for the run's next computation goes to: a
    frozen period takes no new run, so there it is the new period's."""
    p = next_period(db, run)
    return ("reporting_period_id= the new period's id" if p is None
            else f"reporting_period_id={p.id}")


# --- the organisational boundary --------------------------------------------------------

#: `boundary.entity_weight`'s unresolved basis -> the fact that settles it. A sole control
#: denied is settled only when joint control is stated too.
_MISSING_FACT = {
    "unresolved_no_equity_share_pct": "equity_share_pct",
    "unresolved_joint_fc_no_equity_pct": "equity_share_pct",
    "unresolved_financial_control_not_asserted":
        "financial_control (and joint_financial_control if that is false)",
    "unresolved_joint_financial_control_not_asserted": "joint_financial_control",
    "unresolved_operational_control_not_asserted": "operational_control",
}


def _entities(db: Session, run, ids: Iterable) -> list:
    """Those of `ids` that can be corrected: one withdrawn since takes no correction (409),
    and is in no run computed from now on."""
    from ..models import ReportingEntity
    from .boundary import live_entities
    return live_entities(db, run.organisation_id).filter(
        ReportingEntity.id.in_([i for i in ids if i is not None])).all()


def _correct(facts: list) -> Optional[str]:
    if not facts:
        return None
    calls = "; ".join(f"POST /entities/{i}/correct with {fact}"
                      for i, fact in facts[:_CORRECTED])
    more = _rest(max(len(facts) - _CORRECTED, 0), "; ")
    return f"state the missing fact, in JSON with a reason ({calls}{more})"


def approach_now(db: Session, run) -> tuple:
    """(approach, reason) the next run is computed under, as compute_co2e reads them."""
    from ..models import Organisation
    org = db.get(Organisation, run.organisation_id)
    return (org.consolidation_approach or "operational_control",
            org.consolidation_approach_reason)


def state_share(db: Session, run, entity_ids: Iterable) -> Optional[str]:
    """The facts still missing for a share under the approach declared now."""
    from .boundary import entity_weight
    approach, facts = approach_now(db, run)[0], []
    for e in _entities(db, run, entity_ids):
        _, basis, resolved = entity_weight(approach, e)
        if not resolved and basis in _MISSING_FACT:
            facts.append((e.id, _MISSING_FACT[basis]))
    return _correct(facts)


def state_group(db: Session, run, entity_ids: Iterable) -> Optional[str]:
    from .boundary import group_class
    return _correct([(e.id, "in_consolidated_accounting_group")
                     for e in _entities(db, run, entity_ids)
                     if group_class(e) == "unclassified"])


def _whose(records: Iterable, entity_ids: Iterable) -> str:
    """The `entity_id=` of what is recorded again for those of `records` that are of
    `entity_ids`; "" for none."""
    ids = sorted({r.entity_id for r in records} & set(entity_ids))
    return "" if not ids else f"entity_id={ids[0]}" if len(ids) == 1 else (
        f"entity_id= that of the entity it is of ({named(ids)})")


def correct_days(entity_ids: Iterable) -> str:
    """The calls that change the days stated for them."""
    ids = list(entity_ids)
    calls = "; ".join(f"POST /entities/{i}/correct" for i in ids[:_CORRECTED])
    return (f"({calls}{_rest(max(len(ids) - _CORRECTED, 0), '; ')} with effective_from or "
            f"effective_to, in JSON with a reason; null leaves it open)")


def place_in_time(db: Session, run, entity_ids: Iterable) -> Optional[str]:
    """For entities a run counted outside their days: which of their activities and removals
    are of other days than theirs still, of those it counted and those entered since that a
    new run would. Unnamed, those made every new run refused in its turn."""
    from ..models import (ActivityRecord, EmissionLineItem, RemovalRecord, ReportingPeriod,
                          RunRemovalLine)
    from .activity_void import live
    from .boundary_days import consumed, days_inside, off_days, period_days
    from .calc import _parse_iso_date, covered_by
    from .removals import counted_by_as_of
    from .entity_withdrawal import void_order
    days = period_days(db, run)
    theirs = {e.id: e for e in _entities(db, run, entity_ids)}

    def off(r, span) -> bool:
        e = theirs[r.entity_id]
        return days_inside(e, *days) is None or bool(off_days(e, span, *days))
    period = (db.get(ReportingPeriod, run.reporting_period_id)
              if run.reporting_period_id is not None else None)
    acts = db.query(ActivityRecord).filter(
        ActivityRecord.entity_id.in_(list(theirs)), live()).order_by(ActivityRecord.id).all()
    counted = {i for (i,) in db.query(EmissionLineItem.activity_id).filter(
        EmissionLineItem.run_id == run.id)}
    # One with no factor, or no day that can be read, is in no run: another refusal names it.
    counted |= {a.id for a in covered_by(acts, period) if a.factor_id and all(consumed(a))}
    emitted = [a for a in acts if a.id in counted and off(a, consumed(a))]
    records = db.query(RemovalRecord).filter(
        RemovalRecord.entity_id.in_(list(theirs)),
        RemovalRecord.voided_at.is_(None)).order_by(RemovalRecord.id).all()
    held = {i for (i,) in db.query(RunRemovalLine.removal_record_id).filter(
        RunRemovalLine.run_id == run.id)}
    there = next_period(db, run)        # none yet over a frozen one: it starts with none
    held |= {r.id for r in counted_by_as_of(
        [r for r in records if period is None or there and r.reporting_period_id == there.id],
        there and there.end_date)[0]}
    removed = [r for r in records
               if r.id in held and off(r, (_parse_iso_date(r.as_of_date),) * 2)]
    if not (emitted or removed):
        return None
    whose = sorted({r.entity_id for r in (*emitted, *removed)})
    what = [f"activities {named(r.id for r in emitted)}: {VOID}"] if emitted else []
    if removed:
        # A record that reverses one may be of another period or of another entity.
        ids, order = void_order(db, run.organisation_id, [r.id for r in removed],
                                others_are="not counted of theirs in this run")
        shown, left = _first(ids)
        what.append(f"removals {', '.join(shown)}{_rest(left)}: {VOID_REMOVAL}{order or ''}")
    # Of one that was inside for part of the period, some of it may be the organisation's.
    part = [i for i in whose if days_inside(theirs[i], *days) is not None]
    dated = (f"state the days an activity covers, if its date is the bill's and not the "
             f"consumption's (POST /activities/coverage_window?activity_ids=&coverage_start="
             f"&coverage_end=), " if part and emitted else "")
    # What is recorded is the organisation's own, whole, and of no period, unless it is said.
    again = "; ".join(
        [f"POST /activities/upload_csv, then POST /activities/entity with {_whose(emitted, part)}"
         f" and activity_ids= the new ones"] * bool(_whose(emitted, part))
        + [f"POST /removals with as_of_date and {_whose(removed, part)}"
           + (f" and {period_of(db, run)}" if period else "")] * bool(_whose(removed, part)))
    again = again and f", and record again the part that is, with its own days ({again})"
    return (f"correct their days, if those are wrong {correct_days(whose)}, {dated}or void "
            f"what is counted of theirs, if it is not the organisation's to report "
            f"({'; '.join(what)}){again}")


def attribute(db: Session, run) -> Optional[str]:
    """The activities the run counted that name no entity of this organisation still. One of
    another period is not this refusal's, and named here it kept the step after the run's
    own were attributed."""
    from ..models import ActivityRecord, EmissionLineItem, ReportingEntity
    from .activity_void import live
    own = db.query(ReportingEntity.id).filter(
        ReportingEntity.organisation_id == run.organisation_id)
    lines = db.query(EmissionLineItem.activity_id).filter(EmissionLineItem.run_id == run.id)
    ids = sorted(i for (i,) in db.query(ActivityRecord.id).filter(
        ActivityRecord.organisation_id == run.organisation_id, live(),
        ActivityRecord.id.in_(lines),
        ActivityRecord.entity_id.isnot(None), ActivityRecord.entity_id.notin_(own)))
    if not ids:
        return None
    return (f"attribute activities {named(ids)} to an entity of this organisation (POST "
            f"/activities/entity?entity_id=&activity_ids={','.join(_first(ids)[0])}), "
            f"or to the organisation itself (to_organisation=true in place of entity_id)")


def state_approach(db: Session, run) -> Optional[str]:
    from .boundary import APPROACHES
    from .ghgp import is_boilerplate
    approach, reason = approach_now(db, run)
    known = approach in APPROACHES
    if known and not is_boilerplate(reason):
        return None
    which = approach if known else f"one of {', '.join(APPROACHES)}"
    return (f"declare the approach and why it was chosen (POST "
            f"/organisations/consolidation?approach={which}, with JSON reason)")


# --- the Scope 3 statement --------------------------------------------------------------

def _counted(db: Session, ids: Iterable) -> list:
    """Those of the activities `ids` still counted, not voided, as they are stored now."""
    from ..models import ActivityRecord
    from .activity_void import live
    ids, out = sorted({i for i in ids if i is not None}), []
    for i in range(0, len(ids), 500):       # under SQLite's oldest variable limit
        out += db.query(*(getattr(ActivityRecord, c) for c in (
            "id", "scope", "category", "ghgp_category", "quantity", "unit", "factor_id"))).filter(
            ActivityRecord.id.in_(ids[i:i + 500]), live()).order_by(ActivityRecord.id)
    return out


def _ghgp_now(a) -> tuple:
    """(GHGP category, its source) a run would give the activity `a` as it is now."""
    from .calc import scope_of
    from .ghgp import derive_ghgp_category
    return derive_ghgp_category(scope_of(a.scope, a.category)[0], a.category,
                                a.ghgp_category)[:2]


def categorise(db: Session, by_source: dict) -> Optional[str]:
    """`by_source`: source -> [(activity id, activity category)] of the lines a run could
    attribute to none of the fifteen categories.

    Each is read as it is now, and named by its id. A call that named their activity category
    wrote the lines that had a GHGP category too (480 kg of Cat 12 became Cat 5), and put one
    on a Scope 2 line, which no call takes off again."""
    from .ghgp import UNASSIGNED_SOURCES
    free, clash = [], []
    for a in _counted(db, (i for rows in by_source.values() for i, _ in rows)):
        source = _ghgp_now(a)[1]
        if source == "conflict_non_scope3":
            clash.append(a.id)
        elif source in UNASSIGNED_SOURCES:
            free.append((a.category or "", a.id))
    free.sort()
    shown, left = _first(i for _, i in free)
    calls, give, declare = {}, None, None
    for (category, _), i in zip(free, shown):
        calls.setdefault(category, []).append(i)
    if calls:
        give = ("give each activity the category it belongs to, in a call for each category ("
                + "; ".join(f"POST /activities/ghgp-categories?ghgp_category=&activity_ids="
                            f"{','.join(ids)} for {category!r}" for category, ids in calls.items())
                + _rest(left, "; ") + ")")
    if clash:
        declare = (
            f"for activities {named(clash)}, which carry a Scope 3 category in Scope 1 or 2, "
            f"declare the scope if they are Scope 3 (POST /activities/scope?scope=3"
            f"&activity_ids={','.join(_first(clash)[0])}), or void each "
            f"({VOID}) and upload it without one (POST /activities/upload_csv)")
    return steps(give, declare)


def redeclare_basis(db: Session, run, category: int, status: str, *,
                    or_gap: bool = False) -> Optional[str]:
    """A temporal basis the category's own standard accepts, unless the screen of the period
    the next run goes to has one now, or claims no figure for the category. `or_gap`: a figure on no such basis has another way
    out, to say it was not measured; that is honest, and refused as the gap it is."""
    from ..models import Scope3CategoryDeclaration as Declared
    from .ghgp import temporal_bases_for
    vocab, period = temporal_bases_for(category), next_period(db, run)
    now = db.query(Declared.status, Declared.temporal_basis).filter(
        Declared.organisation_id == run.organisation_id, Declared.category == category,
        Declared.reporting_period_id == (period.id if period is not None else None)).first()
    if now and (now.status not in ("included", "not_material")
                or vocab.get(now.temporal_basis, (False,))[0]):
        return None
    meets = sorted(t for t, v in vocab.items() if v[0])
    entails = [t for t in meets if vocab[t][1]]
    return (f"declare category {category} again with temporal_basis {' or '.join(meets)} "
            + (f"({entails[0]} also takes basis_units_sold, basis_lifetime_years and "
               f"basis_per_unit_annual_co2e_kg) " if entails else "")
            + f"and all else it states, which the call replaces (POST /scope3/declarations"
              f"?{period_of(db, run)}&category={category}&status={status})"
            + (", or, if its quantity is on no such basis, with status=not_measured and a "
               "justification (an honest gap, and refused as one)" if or_gap else ""))


def state_sector(db: Session, run) -> Optional[str]:
    from ..models import Organisation
    from .sectors import is_valid
    now = db.get(Organisation, run.organisation_id).sector
    if is_valid(now) and now != "other":
        return None
    return "state the sector (POST /organisations/profile?sector=, one of GET /sectors)"


def one_cat15(db: Session, activity_ids: Iterable) -> Optional[str]:
    """Cat 15 from activities AND positions: a position has no route that removes it, so the
    activities go, those still in Cat 15."""
    ids = [a.id for a in _counted(db, activity_ids) if _ghgp_now(a)[0] == 15]
    if not ids:
        return None
    return (f"record any holding that has no position (POST /finance/positions) and void the "
            f"activity-derived lines ({VOID}: activities {named(ids)})")


def period_end(db: Session, run) -> Optional[str]:
    """The cut-off compute_co2e gives a run's financed positions when the call names none."""
    from ..models import ReportingPeriod
    from .dates import stored_day
    p = (db.get(ReportingPeriod, run.reporting_period_id)
         if run.reporting_period_id is not None else None)
    return stored_day(p.end_date) if p is not None else None


def positions_in_reach(positions: list, cutoff: Optional[str]) -> tuple:
    """(first step, extra run parameters) that leave a run with a position to evaluate: the
    run's cutoff is its period's end unless the call names one, and leaves out an undated
    position and one dated later."""
    from .calc import _parse_iso_date, financed_included_positions
    if financed_included_positions(positions, cutoff):
        return None, ()
    days = sorted(d for d in (_parse_iso_date(p.as_of_date) for p in positions) if d)
    if not days:
        return ("record the positions again with their as_of_date (POST /finance/positions): "
                "none has one"), ()
    return None, (f"financed_as_of={days[0].isoformat()} or later",)


# --- the screening register -------------------------------------------------------------

class Register:
    """The screening register as it stands now, read once for the remedies of one gate, about
    one run.

    A finding stands until the next screen, so it is no sign that something is left to do: a
    row is bound to a factor and its finding still says it cannot be priced. What the next run
    is refused for is the ledger, read as that run's freeze reads it (screening.summary)."""

    def __init__(self, db: Session, run):
        self.db, self.run = db, run

    @cached_property
    def _data(self) -> tuple:
        """(the latest pass, the fingerprint of the activities as they are stored now)."""
        from . import screening_pass
        org = self.run.organisation_id
        return screening_pass.latest(self.db, org), screening_pass.fingerprint(self.db, org)[2]

    @cached_property
    def current(self) -> bool:
        last, now = self._data
        return last is not None and last.activities_fingerprint == now

    @cached_property
    def ledger(self) -> dict:
        from .screening import summary
        last, now = self._data
        s = summary(self.db, self.run.organisation_id, data_digest=now, judged_against=last)
        return {**s["misstatement_ledger"], "open_blocking": s["open_blocking"]}

    def screen(self) -> Optional[str]:
        """The latest pass must have read the data the next run is computed from."""
        return None if self.current else SCREEN

    def _rows(self, wanted: Callable) -> tuple:
        """(activities, finding ids) of the live findings `wanted` accepts. One marked
        corrected counts while the data is what the screen found it in, and not after."""
        import json
        from ..models import ActivityFinding
        acts, found = set(), []
        for f in self.db.query(ActivityFinding).filter(
                ActivityFinding.organisation_id == self.run.organisation_id,
                ActivityFinding.status != "superseded"):
            if wanted(f) and (f.status != "corrected" or self.current):
                found.append(f.id)
                acts.update(json.loads(f.related_activity_ids or "[]") or [f.activity_id])
        return _counted(self.db, acts), found

    def fix_rows(self, refused: Callable, wanted: Callable, *, dispose: bool = False,
                 unpriced: bool = False) -> Optional[str]:
        """Take the wrong rows out and screen what is left, while the ledger is still one a
        run is `refused` for. `dispose`: accepting the finding clears the refusal too;
        `unpriced`: so does a factor, for the rows that cannot be priced now."""
        if not refused(self.ledger):
            return self.screen()
        rows, found = self._rows(wanted)
        if unpriced:
            from .screening import _effect_kg
            rows = [a for a in rows if _effect_kg(self.db, a) is None]
        if not rows:
            return SCREEN
        ways = []
        if unpriced:
            ways.append(BIND)
        ways.append(f"void {'a row that cannot be priced' if unpriced else 'each wrong row'} "
                    f"({VOID}) and upload the right one, unless it is there already (POST "
                    f"/activities/upload_csv)")
        if dispose:
            ways.append(f"accept what was found (POST /activities/findings/{{finding_id}}"
                        f"/dispose?status=accepted&reason_code=, with JSON note, for findings "
                        f"{named(found)})")
        return (f"for activities {named(a.id for a in rows)} (GET /activities/findings says "
                f"what was found), {', or '.join(ways)}; {SCREEN}")

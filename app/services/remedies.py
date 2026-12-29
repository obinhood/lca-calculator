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
from typing import Callable, Iterable, List, Optional

from sqlalchemy.orm import Session

from .run_integrity import recompute_remedy

# Ids a text names before it counts the rest.
_NAMED = 20
VOID = "POST /activities/{activity_id}/void, with a reason"
VOID_REMOVAL = "POST /removals/{removal_id}/void, with a reason"
SCREEN = "screen the activities (POST /activities/screen)"


class GateTexts(list):
    """A gate's blockers, or its warnings: a list of the texts as filed."""

    def __init__(self):
        super().__init__()
        self._fixes = {}                    # position -> (key, what is served first, remedy)

    def refuse(self, key: str, says: str, remedy: Callable[[], str], *, filed: str = ""):
        """Add `says`, which `remedy()` clears. `filed` is what the text ended with when runs
        were filed under it: hashed, and served no longer."""
        self._fixes[len(self)] = (key, says, remedy)
        self.append(says + filed)

    def take(self, other: "GateTexts") -> None:
        for i, text in enumerate(other):
            if i in other._fixes:
                self._fixes[len(self)] = other._fixes[i]
            self.append(text)

    def raises(self, key: str) -> bool:
        return any(k == key for k, _, _ in self._fixes.values())

    def served(self) -> List[str]:
        """The texts a reader is given: each with the call that clears it."""
        return [f"{self._fixes[i][1]}. {self._fixes[i][2]()}" if i in self._fixes else text
                for i, text in enumerate(self)]

    def remedies(self) -> List[dict]:
        """Each text that has a call, as filed, beside it."""
        return [{"says": self[i], "remedy": fix()} for i, (_, _, fix) in self._fixes.items()]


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


def named(ids: Iterable) -> str:
    ids = sorted(set(ids))
    more = f" and {len(ids) - _NAMED} more" if len(ids) > _NAMED else ""
    return ", ".join(str(i) for i in ids[:_NAMED]) + more


def period_of(db: Session, run) -> str:
    """The `reporting_period_id=` a declaration for the run's next computation goes to: a
    frozen period takes no new run, so there it is the new period's."""
    from ..models import ReportingPeriod
    p = (db.get(ReportingPeriod, run.reporting_period_id)
         if run.reporting_period_id is not None else None)
    return ("reporting_period_id= the new period's id" if p is None or p.frozen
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
    calls = "; ".join(f"POST /entities/{i}/correct with {fact}" for i, fact in facts[:_NAMED])
    more = f"; and {len(facts) - _NAMED} more" if len(facts) > _NAMED else ""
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


def place_in_time(db: Session, run, entity_ids: Iterable) -> Optional[str]:
    """For entities a run counted outside their days: those that still are, and which of the
    activities and removals it counted are still theirs."""
    from ..models import ActivityRecord, EmissionLineItem, RemovalRecord, RunRemovalLine
    from .activity_void import live
    from .boundary_days import days_inside, period_days
    still = [e.id for e in _entities(db, run, entity_ids)
             if days_inside(e, *period_days(db, run)) is None]
    emitted = db.query(ActivityRecord.id, ActivityRecord.entity_id).join(
        EmissionLineItem, EmissionLineItem.activity_id == ActivityRecord.id).filter(
        EmissionLineItem.run_id == run.id, ActivityRecord.entity_id.in_(still), live()).all()
    removed = db.query(RemovalRecord.id, RemovalRecord.entity_id, RemovalRecord.record_kind).join(
        RunRemovalLine, RunRemovalLine.removal_record_id == RemovalRecord.id).filter(
        RunRemovalLine.run_id == run.id, RemovalRecord.entity_id.in_(still),
        RemovalRecord.voided_at.is_(None)).all()
    if not (emitted or removed):
        return None
    calls = "; ".join(f"POST /entities/{i}/correct" for i in sorted(
        {r.entity_id for r in (*emitted, *removed)})[:_NAMED])
    what = [f"activities {named(r.id for r in emitted)}: {VOID}"] if emitted else []
    if removed:
        first = (", a reversal before what it reverses"
                 if any(r.record_kind == "reversal" for r in removed) else "")
        what.append(f"removals {named(r.id for r in removed)}: {VOID_REMOVAL}{first}")
    return (f"correct their days, if those are wrong ({calls} with effective_from or "
            f"effective_to, in JSON with a reason; null leaves it open), or void what is "
            f"counted of theirs, if it is not the organisation's to report "
            f"({'; '.join(what)})")


def attribute(db: Session, run) -> Optional[str]:
    """The counted activities that name no entity of this organisation."""
    from ..models import ActivityRecord, ReportingEntity
    from .activity_void import live
    own = db.query(ReportingEntity.id).filter(
        ReportingEntity.organisation_id == run.organisation_id)
    ids = sorted(i for (i,) in db.query(ActivityRecord.id).filter(
        ActivityRecord.organisation_id == run.organisation_id, live(),
        ActivityRecord.entity_id.isnot(None), ActivityRecord.entity_id.notin_(own)))
    if not ids:
        return None
    return (f"attribute activities {named(ids)} to an entity of this organisation (POST "
            f"/activities/entity?entity_id=&activity_ids={','.join(map(str, ids[:_NAMED]))}), "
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
    """Those of `ids` still counted: not voided."""
    from ..models import ActivityRecord
    from .activity_void import live
    ids, out = sorted(set(ids)), []
    for i in range(0, len(ids), 500):       # under SQLite's oldest variable limit
        out += [a for (a,) in db.query(ActivityRecord.id).filter(
            ActivityRecord.id.in_(ids[i:i + 500]), live())]
    return out


def categorise(db: Session, by_source: dict) -> Optional[str]:
    """`by_source`: source -> [(activity id, activity category)] of the lines a run could
    attribute to none of the fifteen categories."""
    steps = []
    free = sorted({repr(c) for s, rows in by_source.items() if s != "conflict_non_scope3"
                   for _, c in rows if c})
    if free:
        steps.append(f"give them one (POST /activities/ghgp-categories?category="
                     f"&ghgp_category=, for category {' and '.join(free)})")
    clash = _counted(db, (i for i, _ in by_source.get("conflict_non_scope3", ())))
    if clash:
        steps.append(
            f"for activities {named(clash)}, which carry a Scope 3 category in Scope 1 or 2, "
            f"declare the scope if they are Scope 3 (POST /activities/scope?scope=3"
            f"&activity_ids={','.join(str(i) for i in sorted(clash)[:_NAMED])}), or void each "
            f"({VOID}) and upload it without one (POST /activities/upload_csv)")
    return "; ".join(steps) or None


def redeclare_basis(db: Session, run, category: int, status: str, *,
                    or_gap: bool = False) -> Optional[str]:
    """A temporal basis the category's own standard accepts, unless the screen has one now,
    or claims no figure for the category. `or_gap`: a figure on no such basis has another way
    out, to say it was not measured; that is honest, and refused as the gap it is."""
    from ..models import Scope3CategoryDeclaration as Declared
    from .ghgp import temporal_bases_for
    vocab = temporal_bases_for(category)
    now = db.query(Declared.status, Declared.temporal_basis).filter(
        Declared.organisation_id == run.organisation_id, Declared.category == category,
        Declared.reporting_period_id == run.reporting_period_id).first()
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
    activities go."""
    ids = _counted(db, activity_ids)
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

def _finding_rows(db: Session, run, wanted: Callable) -> tuple:
    """(activity ids, finding ids) of the live findings `wanted` accepts."""
    import json
    from ..models import ActivityFinding
    acts, found = set(), []
    for f in db.query(ActivityFinding).filter(
            ActivityFinding.organisation_id == run.organisation_id,
            ActivityFinding.status != "superseded"):
        if wanted(f):
            found.append(f.id)
            acts.update(json.loads(f.related_activity_ids or "[]") or [f.activity_id])
    return _counted(db, acts), found


def fix_rows(db: Session, run, wanted: Callable, *, dispose: bool = False,
             unpriced: bool = False) -> str:
    """Take the wrong rows out and screen what is left. `dispose`: accepting the finding
    clears the refusal too; `unpriced`: so does a factor the row can be priced with."""
    acts, found = _finding_rows(db, run, wanted)
    if not acts:
        return SCREEN
    ways = []
    if unpriced:
        ways.append("approve a row's suggested factor (POST /mappings/{activity_id}/approve) "
                    "or bind one (POST /mappings/{activity_id}/override?factor_id=)")
    ways.append(f"void {'a row that cannot be priced' if unpriced else 'each wrong row'} "
                f"({VOID}) and upload the right one, unless it is there already (POST "
                f"/activities/upload_csv)")
    if dispose:
        ways.append(f"accept what was found (POST /activities/findings/{{finding_id}}/dispose"
                    f"?status=accepted&reason_code=, with JSON note, for findings "
                    f"{named(found)})")
    return (f"for activities {named(acts)} (GET /activities/findings says what was found), "
            f"{', or '.join(ways)}; {SCREEN}")

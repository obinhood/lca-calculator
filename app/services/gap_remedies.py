"""The calls that close the evidence pack's measured gaps.

`evidence_gaps[].what_would_close_it` says "Recompute the run", "Re-declare those activity
declarations ... and recompute" and "Re-run automatic mapping", and names no call. It is
inside content_hash, so its words are the ones every run already filed is stamped over, and
they stay. The pack states the calls beside them under current_state.remedies, where the
calls of the frozen sections' texts are and where moving is expected.

Only for a gap the run left open that a run computed again would close: the ones no run can
(financial coding, a ledger) name no call. Each step is read off the records as they are NOW,
so what has been put right since the run is not asked for again.
"""
from typing import Optional

from sqlalchemy.orm import Session

from .attribution import (ACTIVITY_RECORDS, NAMED_PERSON, _run_activity_ids,
                          _run_declaration_rows, actor_kind, run_statement)
from .attribution_crosswalk import (_answered_by_own_table, _line_chains,
                                    _unresolved_chart_hops, on_lines)
from .remedies import BIND_ONE, named, steps
from .remedy_steps import _named, _still
from .run_integrity import recompute_remedy

SECTION = "evidence_gaps"
_CLOSED = ("Already closed.", "Not applicable.")
_CHAIN = "POST /activities/crosswalk_chain?activity_ids=, the hops as a JSON body"
_REGISTER = ("POST /crosswalks/own?from_scheme=CHART_OF_ACCOUNTS&to_scheme=&table_version=, "
             "source in a JSON body")
_ROWS = "POST /crosswalks/own/{crosswalk_id}/mappings"
_DECLARE = {
    "scope": ("scope", "POST /activities/scope?scope=&activity_ids="),
    "ghgp_category": ("Scope 3 category",
                      "POST /activities/ghgp-categories?ghgp_category=&activity_ids="),
    "entity": ("entity", "POST /activities/entity?entity_id=&activity_ids="),
    "coverage_window": ("consumption window", "POST /activities/coverage_window"
                                              "?coverage_start=&coverage_end=&activity_ids="),
    "crosswalk_chain": ("classification chain", _CHAIN),
}
assert set(_DECLARE) == set(ACTIVITY_RECORDS.values()) - {"series_key"}


def statement_and_gaps(db: Session, run, gaps_for) -> tuple:
    """(the statement frozen onto the run, its evidence gaps). `gaps_for` is
    `evidence_pack._evidence_gaps`."""
    statement = run_statement(run)
    return statement, gaps_for((statement or {}).get("journal_coverage"), statement,
                               *on_lines(db, run, statement))


def gap_remedies(db: Session, run, gaps: list, statement: Optional[dict], gaps_for) -> list:
    """[{section, says, remedy}] of the run's open, measured gaps."""
    memo, out = {}, []

    def closed_by(item: str, unmeasured: bool):
        """Whether a later run closes the gap `item`; or, for one this run never measured,
        whether that run measures it."""
        def clears(r) -> bool:
            measured, theirs = statement_and_gaps(db, r, gaps_for)
            gap = next(g for g in theirs if g["item"] == item)
            return (gap["what_would_close_it"] in _CLOSED if not unmeasured
                    else "NOT MEASURED" not in gap["why_absent"])
        return clears

    steps_of = {"Reviewer identity": _put_a_person_to_it,
                "Override log with before/after values": _journal_each,
                "Reviewer timestamp": _journal_each}
    for gap in gaps:
        step = steps_of.get(gap["item"])
        said = gap["what_would_close_it"]
        if step is None or said in _CLOSED or not (
                "ecomput" in said or "ecord the missing decisions" in said):
            continue                # closed, or a gap no computation closes
        unmeasured = gap["why_absent"].startswith("NOT MEASURED")
        out.append({"section": SECTION, "says": said, "remedy": recompute_remedy(
            db, run, select="run_id", memo=memo, first=None if unmeasured else step(db, run),
            clears=closed_by(gap["item"], unmeasured))})
    return out


def _journal_each(db: Session, run) -> Optional[str]:
    """The run's bound activities the journal holds no decision of. The automatic pass leaves
    a bound row as it is, so each is recorded by binding it again to the factor it has."""
    from ..models import MappingAuditEvent
    journalled = {a for (a,) in db.query(MappingAuditEvent.activity_id).filter(
        MappingAuditEvent.organisation_id == run.organisation_id).distinct()}
    left = _named(db, _run_activity_ids(db, run) - journalled, lambda a: a.factor_id is not None)
    return (f"record the decision of each of activities {left}, naming the factor it "
            f"is bound to ({BIND_ONE})") if left else None


def _put_a_person_to_it(db: Session, run) -> Optional[str]:
    """What a person has to declare again, or add, for the run's own judgements to name one."""
    again = {}              # declaration -> (activities, how many more were not looked at)
    for decl, rows in _run_declaration_rows(db, run).items():
        nobody = sorted(aid for aid, (actor, _at, _user) in rows.items()
                        if actor_kind(actor) != NAMED_PERSON)
        left, more = _still(db, nobody, lambda a: _declared(a, decl) and actor_kind(
            getattr(a, f"{decl}_actor")) != NAMED_PERSON)
        if left:
            again[decl] = [a.id for a, _ in left], more
    chains, unseen = _chains_as_they_are(db, run)
    missing, impersonal, unread = (
        chains.get(how) and named(chains[how], unseen) for how in (_MISSING, _IMPERSONAL, _UNREAD))
    if unread:
        ids, more = again.get("crosswalk_chain", ((), 0))
        again["crosswalk_chain"] = [*ids, *chains[_UNREAD]], more + unseen
    declared = steps(*(f"declare again the {_DECLARE[d][0]} of activities {named(*ids)} "
                       f"({_DECLARE[d][1]})" for d, ids in again.items()))
    rows = steps(
        impersonal and f"for the chains of activities {impersonal}, register a new "
                       f"version of the table ({_REGISTER}) and add to it every row they need "
                       f"({_ROWS})",
        missing and f"for the chains of activities {missing}, add the row each "
                    f"chart-of-accounts hop needs to the table it resolves against ({_ROWS}), "
                    f"or to one registered for it ({_REGISTER}), or declare the chain again "
                    f"naming a code and version that table maps ({_CHAIN})")
    said = steps(declared, rows)
    return f"under a person's own credential, {said}" if said else None


def _declared(activity, declaration: str) -> bool:
    column = {"entity": "entity_id", "coverage_window": "coverage_start"}.get(
        declaration, declaration)
    return getattr(activity, column) is not None


_MISSING, _IMPERSONAL, _UNREAD = "missing", "impersonal", "unread"


def _chains_as_they_are(db: Session, run) -> tuple:
    """({what is wrong: activities}, how many more were not looked at) of the run's activities
    with a declared chain, as each would be resolved now: a chart-of-accounts hop no row
    answers, one answered by a row no person added, or a chain that cannot be read."""
    from .crosswalk import activity_verdict

    def wrong(a) -> Optional[str]:
        verdict = activity_verdict(db, a)
        if verdict is None:
            return None
        if not isinstance(verdict.get("hops"), list):
            return _UNREAD
        if _unresolved_chart_hops(verdict):
            return _MISSING
        return _IMPERSONAL if any(
            actor_kind(r.get("actor")) != NAMED_PERSON for h in verdict["hops"]
            if _answered_by_own_table(h) for r in h.get("answering_rows") or ()) else None
    found, unseen = _still(db, sorted({aid for aid, _ in _line_chains(db, run)}), wrong)
    how = {}
    for a, what in found:
        how.setdefault(what, []).append(a.id)
    return how, unseen

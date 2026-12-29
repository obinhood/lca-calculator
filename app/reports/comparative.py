"""Prior-period comparatives: the ONE place a disclosure subtracts two runs.

Every primary annual framework this platform renders — ESRS E1, SECR, ISSB S2, GRI,
SB 253 — requires the prior period's figures beside the current ones. Until this module
existed each renderer published exactly one run, so a second-year filer could not produce
a compliant statement at all.

THE POINT OF THIS MODULE IS THAT THERE IS ONLY ONE OF IT, for the same reason
`services.comparability.cross_run_gates` is one function: the last time renderers each
built their own two-run logic, ISO 14064-2 re-implemented the boundary test as a bare
inequality on the consolidation approach alone — which a divestment leaves untouched —
and so published an entity leaving the group as a substantiated project reduction, with
an empty blocker list. A comparative is the shape that defect takes, so the comparative
is built once.

(That sentence is deliberately paraphrased. `tests/test_cross_run_gates.py` scans this
package for the re-derivation as a literal substring, so quoting the forbidden
comparison verbatim here would trip the guard — and relaxing the guard to ignore
comments would be the same fail-open defect it exists to catch.)

Three properties are load-bearing:

1. **The gate question is asked, never assembled.** `cross_run_gates` returns EVERY reason
   two runs cannot be subtracted — period length, boundary, GWP vintage, pedigree
   compilation, residual mix — and all of them are surfaced. This module never adds one of
   its own invention, and asks a component only to tell which of the answers is a change of
   ownership (below).

2. **The same extractor runs over both runs.** A comparative built by reading the current
   figures from one code path and the prior figures from another is a difference between
   two code paths as much as between two periods. Callers pass ONE `extract` function and
   it is applied to each run, so a figure can only be compared with itself.

3. **A comparative that cannot be computed is `cannot_determine` with its reasons named.**
   Never a blank, never a zero — a zero delta reads as "no change", which is a published
   claim, and an absent block reads as "nothing to report". And the three ways it can fail
   are DIFFERENT FACTS that must read differently:
     * `no_prior_run_requested` — nobody asked for a comparative. Whether a prior period
       is nonetheless on file is stated, because a second-year filer who omitted one is
       the exact customer this module exists for.
     * `prior_run_not_found` — an id was supplied that is not this organisation's.
     * `not_comparable` — a real prior run was supplied and the shared gates refused it.
   A company bought or sold between the years is none of these. No computation clears it, and
   the prior year's figures are due all the same: both years are stated, and every change is
   withheld with that reason (`ownership_changed`), which blocks nothing.
   So is every change while the reporting run is itself behind its data or its boundary
   (`reporting_run_not_current`): the report already refuses that run for it.
   Collapsing these into one "unavailable" would hide the only one that is a filer error.
"""
from typing import Callable, Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun
from ..services import boundary_days
from ..services.boundary import (boundary_comparable, boundary_completeness,
                                 boundary_difference)
from ..services.calc import _parse_iso_date
from ..services.comparability import (cross_run_gates, period_days, period_info,
                                      period_payload, run_period)
from ..services.prior_period import intervening_period_problem
from ..services.run_integrity import (FINISHED_STATUSES, boundary_gate, completeness_gate,
                                      empty_run_gate, of_this_boundary,
                                      run_integrity_gate, sound_and_current)
from ..services.run_change import CANNOT_DETERMINE, reporting_run_behind


# Whether a run's total covers its own period — its status, its exclusion buckets, its
# mapped count — is decided once, in services.run_integrity.completeness_gate, for every
# consumer; this module asks it of a prior run and of every candidate it offers.


def _run_descriptor(db: Session, run: CalculationRun) -> dict:
    """The identity of a run in a comparative — enough for a reader to check the pair.

    Carries the dimensions the gates test on (period, GWP vintage, consolidation
    approach, pedigree compilation) so a reader can see WHY a pair was comparable or
    refused, rather than taking the verdict on trust.
    """
    return {
        "run_id": run.id,
        "created_at": run.created_at,
        "status": run.status,
        "gwp_set": run.gwp_set,
        "consolidation_approach": run.consolidation_approach,
        "pedigree_method": run.pedigree_method,
        "reporting_period": period_info(db, run),
    }


def prior_period_candidates(db: Session, organisation_id: int,
                            run: CalculationRun) -> list:
    """Sound runs of the reporting period immediately preceding this run's.

    "A different period" is the whole test, and it is deliberately not "an earlier run":
    a preparer re-runs the same period many times while resolving mappings, and offering
    those as comparatives would invite subtracting a period from itself — a zero that
    reads as "no change" (see `_same_period_as_current`).

    An unscoped run is never a candidate: it has no period to be prior TO, and
    `period_comparable` would refuse it anyway. Reported so a renderer can say "a prior
    period is on file and you did not compare against it" instead of staying silent.

    PRIOR means the IMMEDIATELY preceding period: it ends before this one starts, with
    no period on file between them. Any other is a pair `_pairing_problem` refuses, so
    offering it here would name as a remedy something the builder goes on to reject.

    And SOUND means the builder's own standard — complete, non-empty and current
    against its data (`services.run_integrity`, the question `cross_run_gates` asks of
    each run) — and of the boundary declared now. A stale or empty run, and one of a
    boundary since edited, was offered here and then refused by the builder.
    """
    memo = {}
    return [_run_descriptor(db, r) for r in _prior_period_runs(db, organisation_id, run)
            if sound_and_current(db, r, memo=memo) and of_this_boundary(db, r, memo=memo)
            and not boundary_days.unplaced(db, r)]


def _prior_period_runs(db: Session, organisation_id: int, run: CalculationRun) -> list:
    """Every finished run of a PRIOR reporting period, newest first, sound or not."""
    if run is None or not run.reporting_period_id:
        # Nothing can be "prior" to a run that covers no stated window. The absence of
        # candidates here is a consequence of the current run being unscoped, which is
        # itself gated; it is not a claim that the organisation has no history.
        return []
    rows = db.query(CalculationRun).filter(
        CalculationRun.organisation_id == organisation_id,
        CalculationRun.id != run.id,
        CalculationRun.status.in_(FINISHED_STATUSES),
        CalculationRun.reporting_period_id.isnot(None),
        CalculationRun.reporting_period_id != run.reporting_period_id,
    ).order_by(CalculationRun.id.desc()).all()
    # The date check is explicit rather than inherited from `_pairing_problem`, which
    # returns None — "no problem" — when it cannot PARSE the two periods, because
    # ordering is then `period_comparable`'s answer to give. That is correct inside the
    # builder, where `cross_run_gates` runs immediately afterwards and catches it. Here
    # there is no afterwards: a run whose period dates are not ISO would be published as
    # an available comparative on the strength of a check that could not read it, which
    # is the same thing as a figure's absence passing a gate.
    return [r for r in rows if _pairing_problem(db, r, run) is None
            and period_days(run_period(db, r)) is not None]


def _unsound_prior_periods(db: Session, organisation_id: int, run: CalculationRun, *,
                           quantity: str) -> list:
    """[(label, run, reasons)] for each immediately preceding period whose LATEST run
    cannot be the comparative, asked when no candidate is sound: a prior period whose
    only run was partial vanished from the candidates, and the statement went ready.
    A latest run that is EMPTY and nothing else is not listed (a period with no activity
    data is the first-year case); empty AND stale (data uploaded since) is listed.
    """
    latest = {}
    for r in _prior_period_runs(db, organisation_id, run):
        latest.setdefault(r.reporting_period_id, r)
    out = []
    for r in latest.values():
        reasons = run_integrity_gate(db, r, label="comparative", quantity=quantity,
                                     select="comparative_run_id")
        empty = empty_run_gate(r, label="comparative", quantity=quantity)
        edited = boundary_gate(db, r, label="comparative", quantity=quantity)
        reasons += [edited] if edited else []
        if [x for x in reasons if x != empty]:
            out.append(((period_info(db, r) or {}).get("label"), r, reasons))
    return out


def _pairing_problem(db: Session, prior: CalculationRun,
                     run: CalculationRun) -> Optional[str]:
    """A reason this pair is not a (current, prior) pair at all, or None.

    NOT a re-derivation of any gate in `cross_run_gates`, and deliberately kept here
    rather than pushed into it: that function answers "can these two totals be
    subtracted?", which is SYMMETRIC — swap the arguments and every one of its five
    answers is unchanged. A prior-period comparative is DIRECTIONAL, because it
    publishes `current - prior` and calls the result a year-on-year change. Four things
    can therefore be wrong about a pair that every symmetric gate accepts (the fourth,
    an earlier period that is not the IMMEDIATELY preceding one, `services.prior_period`):

    * The two runs are the same run. The delta is zero, and a zero delta is not "no
      comparative available" — it is a published claim that emissions did not change.
    * The two runs share one reporting period. Same zero, same false claim; their
      difference measures recomputation, not a year.
    * The "comparative" is the LATER period. Both totals are right, both windows are
      the same length, every gate passes — and the sign is backwards, so a rise is
      published as a fall. This is the one that survives every other check.
    """
    if prior.id == run.id:
        return ("the comparative run and the reporting run are the same run "
                f"(#{run.id}) — subtracting a run from itself yields a zero that would "
                f"be published as 'no change year on year'")
    if (prior.reporting_period_id is not None
            and prior.reporting_period_id == run.reporting_period_id):
        return (f"the comparative run (#{prior.id}) and the reporting run (#{run.id}) are "
                f"scoped to the SAME reporting period "
                f"(id {run.reporting_period_id}) — the two cover one window, not a "
                f"current and a prior one, so their difference measures recomputation "
                f"rather than a year-on-year change")
    p_prior, p_run = run_period(db, prior), run_period(db, run)
    if p_prior is None or p_run is None:
        return None            # an unscoped run is `period_comparable`'s answer to give
    a_end = _parse_iso_date(p_prior.end_date or "")
    b_start = _parse_iso_date(p_run.start_date or "")
    if a_end is None or b_start is None:
        return None            # non-ISO dates are `period_comparable`'s answer to give
    if a_end >= b_start:
        return (f"the comparative period {p_prior.label!r} "
                f"({p_prior.start_date}..{p_prior.end_date}) does not end before the "
                f"reporting period {p_run.label!r} "
                f"({p_run.start_date}..{p_run.end_date}) begins — it is not a PRIOR "
                f"period. The change is published as current minus comparative, so a "
                f"later or overlapping period reports a rise as a fall, with both "
                f"totals correct and every comparability gate passed")
    return intervening_period_problem(db, run.organisation_id, p_prior, p_run)


def _delta(current: Optional[float], prior: Optional[float]) -> dict:
    """One figure's current, prior and change — or a cannot-determine for each part.

    A None input is never coerced to 0.0: a figure the payload declines to state (a
    refused Cat 15 total, an unassessable energy carrier) has no delta, and publishing
    one computed from a substituted zero would report the refusal as a movement.
    """
    out = {"current": current, "prior": prior}
    if current is None or prior is None:
        out["change"] = None
        out["change_pct"] = None
        out["status"] = CANNOT_DETERMINE
        _missing = [n for n, v in (("current", current), ("prior", prior)) if v is None]
        out["reason"] = (f"not stated for the {' and '.join(_missing)} run — a change "
                         f"computed against a substituted zero would report a figure the "
                         f"report declines to state as a movement")
        return out
    out["change"] = current - prior
    # A percentage change off a zero base is undefined, not infinite and not 100%.
    # Both halves are stated above, so the reader loses nothing by its absence.
    if prior == 0:
        out["change_pct"] = None
        out["pct_reason"] = ("prior figure is zero — a percentage change off a zero base "
                             "is undefined; the absolute change is stated instead")
    else:
        out["change_pct"] = round(100.0 * (current - prior) / prior, 4)
    out["status"] = "computed"
    return out


def prior_period_comparative(db: Session, organisation_id: int, run: CalculationRun,
                             comparative_run_id: Optional[int], *,
                             extract: Callable[[Session, CalculationRun], dict],
                             clause: str, quantity: str, measures: str,
                             prefix: str = "", market_figures: tuple = ()) -> dict:
    """The prior-period comparative block for one disclosure, and its blockers.

    `extract(db, run) -> {figure_name: value|None}` is applied to BOTH runs, so each
    figure is only ever compared with itself (property 2 in the module docstring).

    `clause` names the requirement being met ("ESRS E1-6 comparative"); `quantity` and
    `measures` are passed through to the shared gates so a blocker reads as this
    renderer's own sentence — "the ESRS E1-6 comparative ... measure a year-on-year
    change" — rather than a generic one.

    `market_figures` names the extractor's MARKET-based figures. A refusal that bears on
    them alone (a change in how uncovered Scope 2 load was priced) then withholds only
    those figures, each as cannot_determine with the reason, and computes the rest: no
    residual mix moves a Scope 1 or a location-based total, and withholding them with
    the market figures refused a second-year filer's whole comparative. Undeclared (or
    naming a figure the extractor does not return), the whole comparative is refused as
    before — the scoping is opt-in and fails closed.

    Returns ``{"comparative": <block>, "blockers": [...]}``. The block is ALWAYS present
    and always says what it knows; `blockers` is what the renderer must fold into its own
    fail-closed gate list.
    """
    candidates = prior_period_candidates(db, organisation_id, run)

    def _cannot(reason_code: str, reason: str, *, blockers: list,
                prior: Optional[dict] = None) -> dict:
        return {
            "comparative": {
                "clause": clause,
                "status": CANNOT_DETERMINE,
                "reason_code": reason_code,
                "reason": reason,
                # Exactly what this comparative contributes to the renderer's own
                # fail-closed list — so a reader of the block and a reader of
                # `blockers` at the top of the payload never see different sets.
                # `status` and `reason_code` carry the meaning; this list does not
                # also encode it.
                "blockers": list(blockers),
                "reporting_run": _run_descriptor(db, run),
                "comparative_run": prior,
                "figures": None,
                "prior_periods_on_file": candidates,
                "note": "A comparative that cannot be computed is reported as "
                        "cannot_determine with its reasons named — never as a blank or a "
                        "zero, because a zero delta is a published claim that nothing "
                        "changed.",
            },
            "blockers": blockers,
        }

    if comparative_run_id is None:
        # Not an error in itself: a first-year filing legitimately has no prior period.
        # But if one IS on file, say so plainly and name it — that is the second-year
        # filer whose statement would otherwise omit a mandatory comparative in silence.
        if candidates:
            _ids = ", ".join(f"#{c['run_id']}" for c in candidates[:5])
            _lbl = ", ".join(dict.fromkeys(repr((c["reporting_period"] or {}).get("label"))
                                           for c in candidates))
            return _cannot(
                "no_prior_run_requested",
                f"no comparative_run_id was supplied, but the period immediately preceding "
                f"this one ({_lbl}) holds {len(candidates)} sound, current run(s) "
                f"({_ids}) — {clause} requires the prior period's figures, so "
                f"supply one of these as comparative_run_id. Omitting it publishes a "
                f"single-period statement where a comparative is mandatory.",
                blockers=[f"{prefix}{clause}: a prior reporting period is on file "
                          f"({_ids}) but no comparative_run_id was supplied — the "
                          f"comparative this framework requires is absent, not zero"])
        unsound = _unsound_prior_periods(db, organisation_id, run, quantity=quantity)
        if unsound:
            _which = ", ".join(f"{lbl!r} (run #{r.id})" for lbl, r, _ in unsound)
            return _cannot(
                "no_prior_run_requested",
                f"no comparative_run_id was supplied, and a prior reporting period is on "
                f"file ({_which}) whose latest run is not a sound, current inventory — "
                f"{clause} requires the prior period's figures. Each blocker says how to "
                f"replace that run; then supply the new one as comparative_run_id.",
                blockers=[f"{prefix}{clause}: a prior reporting period is on file "
                          f"({lbl!r}) but its latest run #{r.id} cannot be the "
                          f"comparative — {'; '.join(why)}" for lbl, r, why in unsound])
        return _cannot(
            "no_prior_period_on_file",
            f"no comparative_run_id was supplied and no inventory of the period "
            f"immediately preceding this one is on file — there is no prior period to "
            f"compare against. A first reporting period legitimately has no comparative; "
            f"{clause} is satisfied by stating that, not by a zero.",
            blockers=[])

    prior = db.query(CalculationRun).filter(
        CalculationRun.id == comparative_run_id,
        CalculationRun.organisation_id == organisation_id).first()
    if prior is None:
        return _cannot(
            "prior_run_not_found",
            f"comparative_run_id {comparative_run_id} is not a run of this organisation",
            blockers=[f"{prefix}{clause}: comparative_run_id {comparative_run_id} not "
                      f"found for this organisation"])

    _incomplete = completeness_gate(prior, label="comparative", quantity=quantity)
    if _incomplete:
        # Asked here, ahead of the shared gates (which ask it too), for its own
        # reason_code: a partial prior run is a different fact, with a different remedy,
        # from two sound runs that cannot be subtracted. The rule itself — the status AND
        # the exclusion counters, because either alone fails open — is the one in
        # services.run_integrity. A run that excluded EVERY line (an AR5 factor file
        # computed on the AR6 default) reports total_co2e 0.0 and has historically called
        # itself "complete"; a 'pending' run has no exclusions yet because it has not
        # finished. Subtracting either publishes the missing lines as a change.
        return _cannot(
            "prior_run_incomplete",
            f"comparative run #{prior.id}: {_incomplete} — a total that does not cover "
            f"the whole of its own period is not a figure this year's can be subtracted "
            f"from",
            blockers=[f"{prefix}{clause}: comparative run #{prior.id} is not a complete "
                      f"inventory — {_incomplete}"],
            prior=_run_descriptor(db, prior))

    _pairing = _pairing_problem(db, prior, run)
    if _pairing:
        return _cannot("not_a_prior_period", _pairing,
                       blockers=[f"{prefix}{clause}: {_pairing}"],
                       prior=_run_descriptor(db, prior))

    # THE one question. Every reason the two runs cannot be subtracted, in one call —
    # never a set assembled here. `label_a`/`label_b` make each blocker read in this
    # renderer's voice.
    gate_reasons = cross_run_gates(
        db, prior, run, label_a="comparative", label_b="reporting",
        quantity=quantity, measures=measures, prefix=f"{prefix}{clause}: ",
        select_a="comparative_run_id")
    # The one reason that is a fact of the two years and not a fault of either run. The figures
    # of a year its own statement refuses, one behind what was declared since among them, are
    # still not its to state, and this year's asks nothing of an entity that left before it.
    ownership = ([f"{prefix}{clause}: " + boundary_comparable(
        db, prior, run, label_a="comparative", label_b="reporting", quantity=quantity)]
        if boundary_difference(db, prior, run) == "moved" else [])
    gate_reasons = [r for r in gate_reasons if r not in ownership]
    refused = [f"{prefix}{clause}: the comparative run #{prior.id} is refused in its own "
               f"right: {b}" for b in boundary_days.unsaid(
                   db, prior, boundary_completeness(db, prior)["blockers"])
               if not any(b in r for r in gate_reasons)] if ownership else []
    gate_reasons += refused

    behind = [f"{prefix}{clause}: {r}" for r in reporting_run_behind(
        db, run, label="reporting", quantity=quantity)]

    # The period block is published whether or not the gates passed: a reader of a
    # COMPARABLE delta needs both windows just as much as a reader of a refused one.
    periods = period_payload(
        db, prior, run, key_a="comparative", key_b="reporting",
        note=f"{clause} states the prior period beside the current one. The difference "
             f"is only a year-on-year change if the two runs cover comparable lengths of "
             f"time; a 12-month prior period minus a 3-month current one reports the "
             f"missing nine months as a 75% fall, with both totals correct for what they "
             f"cover. Both windows are stated so the comparison can be checked.")

    # The refusals that bear on the MARKET-based figures alone: everything the full
    # question returned that the same question, asked without the market-based total,
    # did not. Asked of the shared function twice rather than assembled from its parts.
    market_only = []
    if gate_reasons and market_figures and not refused:
        location_reasons = cross_run_gates(
            db, prior, run, label_a="comparative", label_b="reporting",
            quantity=quantity, measures=measures, prefix=f"{prefix}{clause}: ",
            market_based=False, select_a="comparative_run_id")
        if not [r for r in location_reasons if r not in ownership]:
            market_only = [r for r in gate_reasons if r not in location_reasons]

    if gate_reasons and not market_only:
        out = _cannot(
            "not_comparable",
            f"a prior run (#{prior.id}) was supplied but the two runs cannot be "
            f"subtracted — {len(gate_reasons)} comparability gate(s) refused it. The "
            f"figures are NOT differenced; each reason is named so the preparer can "
            f"re-scope or re-run rather than publish an artefact as a change.",
            blockers=list(gate_reasons), prior=_run_descriptor(db, prior))
        out["comparative"]["period_comparability"] = periods
        return out

    cur_figs = extract(db, run)
    prior_figs = extract(db, prior)
    # The extractor is one function applied twice, so the two key sets agree by
    # construction. Asserting it anyway: a caller that made `extract` depend on the run
    # (a per-run early return, say) would otherwise produce a comparative whose figures
    # silently differ in which quantities they cover.
    if set(cur_figs) != set(prior_figs):
        _diff = sorted(set(cur_figs) ^ set(prior_figs))
        return _cannot(
            "extractor_disagreed",
            f"the figure extractor returned different quantities for the two runs "
            f"({_diff}) — a comparative must compare like with like, so no difference is "
            f"published",
            blockers=[f"{prefix}{clause}: comparative figure sets disagree ({_diff})"],
            prior=_run_descriptor(db, prior))

    if market_only and not set(market_figures) <= set(cur_figs):
        _unknown = sorted(set(market_figures) - set(cur_figs))
        out = _cannot(
            "not_comparable",
            f"a prior run (#{prior.id}) was supplied but its market-based figures cannot "
            f"be differenced, and the figures declared market-based ({_unknown}) are not "
            f"ones this comparative states — so none is differenced",
            blockers=list(gate_reasons), prior=_run_descriptor(db, prior))
        out["comparative"]["period_comparability"] = periods
        return out

    def _figure(name: str) -> dict:
        why = ownership + behind + (market_only if name in market_figures else [])
        if not why:
            return _delta(cur_figs[name], prior_figs[name])
        return {"current": cur_figs[name], "prior": prior_figs[name], "change": None,
                "change_pct": None, "status": CANNOT_DETERMINE, "reason": "; ".join(why)}

    figures = {name: _figure(name) for name in sorted(cur_figs)}
    scoped = {
        "reason_code": "ownership_changed" if ownership else "reporting_run_not_current",
        "reason": "; ".join(ownership + behind + market_only),
    } if ownership or behind else {
        "reason_code": "market_based_not_comparable",
        "reason": (f"the market-based figures ({', '.join(sorted(market_figures))}) are "
                   f"NOT differenced — {len(market_only)} comparability gate(s) refused "
                   f"them; every other figure is: no residual mix moves a Scope 1 or a "
                   f"location-based total"),
    } if market_only else {"reason_code": None}
    return {
        "comparative": {
            "clause": clause,
            "status": "computed",
            **scoped,
            # The gates RAN and returned nothing that bears on the figures computed here.
            # Distinct from the None above, which means there was no pair to ask about.
            # The market-only refusals, when there are any, are listed: they still keep
            # the statement from being ready, since the withheld figures are mandatory.
            "blockers": list(market_only),
            "reporting_run": _run_descriptor(db, run),
            "comparative_run": _run_descriptor(db, prior),
            "period_comparability": periods,
            "figures": figures,
            "prior_periods_on_file": candidates,
            "note": "Exact difference between two immutable runs; `change` is current "
                    "minus prior, so a NEGATIVE change is a fall in emissions. Each "
                    "change is published only where services.comparability."
                    "cross_run_gates returned no reason it cannot be computed; a figure "
                    "a refusal bears on is cannot_determine with that reason — read "
                    "`period_comparability` to see the two windows the difference spans.",
        },
        "blockers": list(market_only),
    }

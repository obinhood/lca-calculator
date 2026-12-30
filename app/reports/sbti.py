"""SBTi target report: pathway, minimum-ambition check, trajectory vs actuals."""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import EmissionsTarget, CalculationRun
from ..services.sbti import (
    financed_comparable, financed_included,
    run_scoped_emissions_kg, linear_pathway, assess_ambition,
)
from ..services.sbti_criteria import scope3_evidence
from ..services.boundary import base_year_recalculation
from ..services.calc import scope_declaration_completeness
from ..services.comparability import (
    cross_run_gates, period_payload, period_info, year_within_period,
)
from ..services.run_integrity import TARGET, boundary_gate, run_integrity_gate


def _trajectory_gates(db: Session, target, base_run, current, current_year: int,
                      base_gates: list) -> list:
    """EVERY reason the trajectory cannot be computed for this pair of runs, or [].

    Collected, never short-circuited: a chain of elifs reported only the first refusal,
    so a preparer fixed it and met the next one, and it is how the GWP comparison came to
    be hand-picked here while the scope-basis, pedigree and run-integrity questions were
    never asked at all. The trajectory subtracts a base-year total from a current total
    exactly as GRI 305-5 does, so it asks the same question: `cross_run_gates`, for both
    runs. Without the market-based gate — the trajectory sums location-based lines
    (`run_scoped_emissions_kg`), which no residual mix can move — and without the
    pedigree gate, whose subject is an uncertainty interval this report does not publish:
    a base run compiled before the pedigree correction has the same emissions, only a
    wider band. Currency is asked of each run in its own terms (`live=False` there): the
    base run's by `base_year_recalculation` in `base_gates`, the current run's below.
    """
    gates = list(base_gates)
    # The current run supplies the actual, judged TODAY: it must be complete, non-empty
    # and current against the data it covers, or "on track" is a claim over missing or
    # superseded figures. And of the boundary declared now, as the base run is asked in
    # `base_gates`: `cross_run_gates` compares the two runs with each other, and two that
    # froze one outdated boundary match.
    gates += run_integrity_gate(db, current, label="current", quantity="the trajectory",
                                select="current_run_id")
    if current.id != base_run.id:
        gates.append(boundary_gate(db, current, label="current",
                                   quantity="the trajectory"))
    gates += cross_run_gates(db, base_run, current, label_a="base", label_b="current",
                             quantity="the trajectory",
                             measures="progress against the target", market_based=False,
                             uncertainty=False, live=False, select_a=TARGET,
                             select_b="current_run_id")
    gates.append(financed_comparable(db, base_run.id, current.id, target.scope_coverage))
    # current_year decides WHERE on the pathway the run is judged. Free-floating, it could
    # place a 2024 run at 2030 and manufacture "on track" out of six years of allowance
    # the organisation has not yet lived through.
    gates.append(year_within_period(db, current, current_year, year_name="current_year",
                                    run_label="current"))
    out = []
    for g in gates:
        if g and g not in out:
            out.append(g)
    return out


def sbti_report(db: Session, organisation_id: int, target_id: int,
                current_run_id: Optional[int] = None,
                current_year: Optional[int] = None,
                submission_year: Optional[int] = None) -> dict:
    """Pathway, minimum-ambition check, and trajectory vs actuals for one target.

    `submission_year` is the year the target was or will be submitted for validation:
    the near-term timeframe criterion (C13) counts from it, and it is not stored. A year
    before the base year or not before the target year raises ValueError (a 400 at
    every route that serves this report).

    Both years in play are ASSERTIONS about when a run's emissions occurred —
    `target.base_year` about the base run, `current_year` about the current run — and both
    move the pathway allowance without moving the emissions. Each is tied to its run's
    reporting period here, and the two runs must cover comparable period lengths: a
    12-month base against a 3-month current run reads three quarters of the year as
    progress.
    """
    target = db.query(EmissionsTarget).filter(
        EmissionsTarget.id == target_id,
        EmissionsTarget.organisation_id == organisation_id).first()
    if target is None:
        return {"framework": "SBTi target", "ok": False,
                "blockers": ["target not found for this organisation"]}
    base_run = db.query(CalculationRun).filter(
        CalculationRun.id == target.base_run_id,
        CalculationRun.organisation_id == organisation_id).first()
    if base_run is None:
        return {"framework": "SBTi target", "ok": False,
                "blockers": ["base run not found for this organisation"]}

    blockers = []
    # THE SCOPE SPLIT IS THE BASELINE HERE, NOT A CAVEAT ON IT. `run_scoped_emissions_kg`
    # restricts the sum to `scopes_from_coverage(target.scope_coverage)`, and that column
    # defaults to "1+2" — so on a run whose activity categories all miss SCOPE_RULES, every
    # line is assumed into Scope 3, the covered scopes match NOTHING, and `base_t` lands on
    # 0.0. Measured on the matched fixture: base_emissions_tco2e 0.0 against 43.096 for the
    # same sources, quantities and factor values with recognised categories.
    #
    # What that published was worse than a wrong number. `target_t = base_t * (1 - pct)` is
    # then 0.0, `linear_pathway` allows 0.0, `actual_t` is 0.0, and so `on_track` came back
    # TRUE — a 42% reduction target certified on track against a baseline of zero, with
    # ok: True and an empty blocker list. The one honest signal, reduction_vs_base_pct,
    # went null beside it.
    #
    # Asked of BOTH runs: the base run sets every allowance on the pathway and the current
    # run supplies the actual, so a guess in either one moves the verdict. Skipped on the
    # current run when it IS the base run, which is a legitimate configuration and would
    # otherwise report the same blocker twice under two labels.
    blockers.extend(f"base run: {b}" for b in
                    scope_declaration_completeness(db, base_run, select=TARGET)["blockers"])
    # The base year anchors the whole pathway: `base_t` is the base RUN's total, and every
    # allowance is interpolated from (base_year, base_t) to (target_year, target_t). A
    # base_year that does not match the base run silently shifts the entire line — a 2020
    # base_year on a run covering 2024 grants four extra years of allowance against
    # emissions that were never measured in 2020 — and nothing else in the report can see
    # it, because both numbers are individually plausible.
    if (_by := year_within_period(db, base_run, target.base_year,
                                  year_name="target base_year", run_label="base")):
        blockers.append(_by)
    # The base run's total IS the base year, so it must be a sound measurement of it: not
    # PARTIAL (a base year missing lines makes every later year look worse or better by
    # what is missing), not EMPTY, and not STALE — data corrected after the base run was
    # computed is a base-year error, which GHG Protocol ch.5 and SBTi C8.3 treat as a
    # recalculation trigger (`base_year_recalculation`). So is a boundary edited since the
    # base run froze it: a venture counted at 40% and owned at 90% left base and actual both
    # at 40%, on track, where both recomputed are not. These are properties of the
    # target's own anchor, so they are asked whether or not a current run is supplied.
    base_edited = boundary_gate(db, base_run, label="base", quantity="the trajectory")
    base_gates = [*run_integrity_gate(db, base_run, label="base", quantity="the trajectory",
                                      live=False, select=TARGET),
                  base_year_recalculation(db, base_run),
                  # A target keeps the base run it was set on, so a new run alone changes
                  # nothing here: the target is set on it.
                  base_edited and f"{base_edited}. Then re-base the target on the "
                                  f"recomputed base run (POST /targets with its base_run_id)"]
    base_gates = [g for g in base_gates if g]
    blockers.extend(base_gates)

    base_kg = run_scoped_emissions_kg(db, base_run.id, target.scope_coverage)
    base_t = base_kg / 1000.0
    target_t = base_t * (1.0 - target.target_reduction_pct)
    # Every criterion the cited clauses set, each a named result (services/sbti_criteria).
    # Scope 3 coverage (C4) reads the BASE run's scope split and the organisation's other
    # targets, since coverage is met company-wide (NT fn 27).
    ambition = assess_ambition(target.target_reduction_pct, target.base_year,
                               target.target_year, target.ambition,
                               target_type=target.target_type,
                               scope_coverage=target.scope_coverage,
                               submission_year=submission_year,
                               scope3_evidence=scope3_evidence(db, organisation_id, target,
                                                               base_run))

    trajectory = None
    current = None
    period_comparability = None
    if current_run_id is not None:
        current = db.query(CalculationRun).filter(
            CalculationRun.id == current_run_id,
            CalculationRun.organisation_id == organisation_id).first()
        if current is not None and current.id != base_run.id:
            # Named for the run it is about, ahead of the trajectory's own gates, so a
            # guessed scope in the current run reads as that run's fault first.
            blockers.extend(f"current run: {b}" for b in
                            scope_declaration_completeness(
                                db, current, select="current_run_id")["blockers"])
        if current is None:
            blockers.append("current run not found for this organisation")
        elif current_year is None:
            blockers.append("current_year required to place the run on the pathway")
        elif current_year < target.base_year:
            # Silently clamping would manufacture "on track" from an out-of-range
            # (or typo'd) year — block instead.
            blockers.append(f"current_year {current_year} is before the base year "
                            f"{target.base_year} — cannot place on the pathway")
        elif (gates := _trajectory_gates(db, target, base_run, current, current_year,
                                         base_gates)):
            blockers.extend(g for g in gates if g not in blockers)
        else:
            actual_t = run_scoped_emissions_kg(db, current.id, target.scope_coverage) / 1000.0
            allowed_t = linear_pathway(base_t, target.base_year, target.target_year,
                                       target.target_reduction_pct, current_year)
            trajectory = {
                "current_run_id": current.id,
                "current_year": current_year,
                "current_reporting_period": period_info(db, current),
                "actual_tco2e": round(actual_t, 6),
                "pathway_allowed_tco2e": round(allowed_t, 6),
                "variance_tco2e": round(actual_t - allowed_t, 6),
                "on_track": actual_t <= allowed_t + 1e-9,
                "reduction_vs_base_pct": round(100.0 * (1 - actual_t / base_t), 4)
                                         if base_t else None,
            }

    if current is not None:
        period_comparability = period_payload(
            db, base_run, current, key_a="base_year", key_b="current",
            note="Base-year and current runs must cover comparable period lengths, and "
                 "each year label must fall inside its own run's reporting period. "
                 "Otherwise the trajectory measures elapsed time, or places real "
                 "emissions at a year they do not cover.")
        period_comparability["target_base_year"] = target.base_year
        period_comparability["current_year"] = current_year

    return {
        "framework": "SBTi target",
        "ok": not blockers,
        "blockers": blockers,
        # Both runs' periods, so a base_year or current_year that does not match its run is
        # visible in the payload rather than only detectable by the gates above.
        "period_comparability": period_comparability,
        "target": {
            "id": target.id, "name": target.name, "type": target.target_type,
            "scope_coverage": target.scope_coverage, "ambition": target.ambition,
            "base_year": target.base_year, "target_year": target.target_year,
            "target_reduction_pct": target.target_reduction_pct,
            "sbti_validated": target.sbti_validated,
        },
        "base": {"run_id": base_run.id, "gwp_set": base_run.gwp_set,
                 "consolidation_approach": base_run.consolidation_approach,
                 "base_emissions_tco2e": round(base_t, 6),
                 # The period the base-year figure actually covers. None = the base run is
                 # unscoped, in which case `base_year` is unverifiable (and blocked above).
                 "reporting_period": period_info(db, base_run),
                 # Whether financed emissions are INSIDE the figures above. For a bank
                 # that is most of the inventory, so a reader must not have to infer it.
                 # None = not included (dimension not evaluated, coverage excludes
                 # Scope 3, or Cat 15 double-declared) — never "zero".
                 "financed_emissions_included_tco2e": (
                     None if (_fin_base := financed_included(
                         db, base_run.id, target.scope_coverage)) is None
                     else round(_fin_base / 1000.0, 6)),
                 "financed_emissions_basis": (
                     "PCAF financed emissions (Scope 3 Category 15) are INCLUDED in the "
                     "base year and in every actual, because this target covers Scope 3"
                     if financed_included(db, base_run.id, target.scope_coverage) is not None
                     else "financed emissions are NOT included — the target's coverage "
                          "excludes Scope 3, the PCAF dimension was not evaluated on this "
                          "run, or Category 15 is double-declared")},
        "target_emissions_tco2e": round(target_t, 6),
        "ambition_assessment": ambition,
        "trajectory": trajectory,
    }

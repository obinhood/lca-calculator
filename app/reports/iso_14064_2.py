"""ISO 14064-2 — quantification of GHG emission REDUCTIONS and removal enhancements at
the PROJECT level.

This is a different animal from every inventory renderer on the platform. An inventory
(ISO 14064-1 / the GHG Protocol) answers "what did this organisation emit?". A 14064-2
project answers "how much did this *intervention* change emissions relative to what would
have happened without it?" — a delta between a PROJECT scenario and a counterfactual
BASELINE scenario, minus leakage.

The engine can compute the delta exactly: a project scenario is one immutable
CalculationRun, the baseline scenario is another, and the reduction is their difference —
the same exact-delta-between-two-immutable-runs mechanic GRI 305-5 already uses, with the
same GWP-vintage and residual-mix comparability guards (a "reduction" that spans a
methodology change is an artefact, not abatement).

What the engine CANNOT do — and so fails closed on rather than fabricating — is the part
that makes a 14064-2 assertion credible:

  * The BASELINE is a justified counterfactual, not a prior year. Absent a documented
    justification for why the baseline scenario is what would have happened without the
    project, the whole reduction is unsubstantiated. Required, not optional.
  * LEAKAGE — emission increases OUTSIDE the project boundary caused by the project — must
    be assessed and subtracted. Silently assuming zero would overstate every reduction, so
    an unquantified leakage is a blocker (0 is allowed ONLY as the result of a documented
    assessment, which is the caller's assertion to make).
  * CONSERVATIVENESS: where uncertain, 14064-2 requires estimates that do not overstate the
    reduction. The engine surfaces the principle and the inputs; it cannot audit the data.

And the firewall that matters most: a project reduction is a SEPARATE account from the
organisation's corporate inventory. Adding it to (or netting it against) the corporate
inventory double-counts. That warning is on every payload, ready or not.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun
from .summary import summary
from ..services.residual_mix import residual_mix_comparable
from ..services.comparability import (period_comparable, period_payload,
                                      cross_run_gates)
from ..services.boundary import boundary_comparable, boundary_edited_since_run
from ..services.boundary_days import refusal
from ..services.run_change import change_between, said_of

# Things a credible 14064-2 assertion requires that a calculation engine does not produce.
# Listed so their absence is explicit, never implied complete.
_NOT_PRODUCED = [
    "identification of the GHG sources, sinks and reservoirs (SSRs) relevant to the "
    "baseline and project scenarios, and the criteria for their inclusion/exclusion",
    "the baseline-scenario procedure itself (performance-standard or project-specific) — "
    "the engine takes the baseline as a supplied calculation run and its justification as "
    "supplied text; it does not derive or defend the counterfactual",
    "an uncertainty assessment for the quantified reduction",
    "a monitoring plan and monitored data management (14064-2 Clause 5.11+)",
    "distinction of emission REDUCTIONS from removal ENHANCEMENTS as separate line items — "
    "the delta here is on the fossil CO2e total; biogenic removals are tracked separately "
    "by the engine and are not folded into this figure",
    "independent validation of the project plan or verification of the assertion "
    "(ISO 14064-3) — this is the quantitative core a validator/verifier would check, not a "
    "validated or verified statement",
]


def iso_14064_2_report(db: Session, organisation_id: int,
                       baseline_run_id: Optional[int] = None,
                       project_run_id: Optional[int] = None,
                       leakage_tco2e: Optional[float] = None,
                       baseline_justification: Optional[str] = None,
                       project_name: Optional[str] = None) -> dict:
    """Quantify a project GHG reduction as (baseline - project - leakage) across two
    immutable runs of the SAME organisation.

    All of `baseline_run_id`, `project_run_id`, a documented `baseline_justification`, and a
    quantified `leakage_tco2e` are required for a substantiated assertion; each absence is a
    blocker, not a silent default.
    """
    blockers = []

    if baseline_run_id is None or project_run_id is None:
        return {
            "framework": "ISO 14064-2 (GHG project quantification)",
            "disclosure_ready": False,
            "blockers": ["both baseline_run_id and project_run_id are required — a "
                         "14064-2 reduction is the difference between a project scenario "
                         "run and a baseline scenario run"],
        }

    # A project cannot be its own baseline: the delta would be a trivial zero and read as a
    # (nonsensical) fully-substantiated no-op reduction. Refused for that alone: another run is
    # to take one of the places, and the faults of the one given were printed twice, as the
    # baseline's and as the project's.
    same_run = [
        "baseline_run_id and project_run_id are the same run — a project scenario "
        "cannot be its own baseline (the reduction would be a trivial zero). Pass the run of "
        "the scenario without the project as baseline_run_id, and the run of the one with it "
        "as project_run_id"] if baseline_run_id == project_run_id else []
    blockers.extend(same_run)

    # Both runs must exist AND belong to this organisation (id filter closes IDOR: another
    # tenant's run resolves to None, reported as 'not found').
    base = db.query(CalculationRun).filter(
        CalculationRun.id == baseline_run_id,
        CalculationRun.organisation_id == organisation_id).first()
    proj = db.query(CalculationRun).filter(
        CalculationRun.id == project_run_id,
        CalculationRun.organisation_id == organisation_id).first()
    if base is None:
        blockers.append("baseline_run_id not found for this organisation")
    if proj is None:
        blockers.append("project_run_id not found for this organisation")
    if base is None or proj is None:
        return {"framework": "ISO 14064-2 (GHG project quantification)",
                "disclosure_ready": False, "blockers": blockers}

    # Each scenario run must be a SOUND computation of its own scenario: not PARTIAL (it
    # silently dropped activities it could not compute, understating its side of the
    # delta) and not EMPTY (a 0 kg project scenario reads as a 100%-of-baseline reduction).
    # Both are IMMUTABLE properties of a frozen run, and both are asked by
    # `cross_run_gates` below, of each scenario, through the one run-integrity gate — this
    # renderer used to ask them itself, which is how the other subtracting renderers came
    # to ask neither.
    #
    # Deliberately NOT gated: staleness-vs-current-data. A 14064-2 baseline is a FROZEN
    # counterfactual and the project scenario is equally a frozen snapshot; "this run no
    # longer matches today's activities — recompute it" is the wrong instruction for a
    # scenario that is supposed to stay fixed. Immutability of the run is the guarantee,
    # not currency. Staleness (if any) is surfaced as an informational note, not a blocker.
    # A boundary edited since is the same kind of fact and is noted the same way. Whether the
    # two scenarios froze ONE boundary is a different question, and `cross_run_gates` below
    # refuses a pair that did not.
    scenario_notes = {}
    unsound = {"baseline": [], "project": []}   # what each scenario counted that it cannot
    for label, run in (("baseline", base), ("project", proj)):
        s = summary(db, organisation_id=organisation_id, run_id=run.id)
        cov = s.get("coverage") or {}
        since = []
        if cov.get("stale"):
            since.append("run no longer matches the org's current activities — "
                         "expected for a frozen 14064-2 scenario; noted, not a blocker")
        if boundary_edited_since_run(db, run):
            since.append("the organisational boundary has been edited since the run froze it, "
                         "so the scenario is of the boundary as it was then — expected for a "
                         "frozen 14064-2 scenario; noted, not a blocker")
        if since:
            scenario_notes[label] = ". ".join(since)
        # What a run counted outside an entity's days was frozen with it, and is no scenario.
        if not same_run and (outside := refusal(db, run)):
            unsound[label] = [f"the {label} run #{run.id} cannot carry the project reduction: "
                              f"{outside}"]
            blockers.extend(unsound[label])

    # Baseline justification — the crux of 14064-2. Without a documented counterfactual the
    # reduction is unsubstantiated no matter how exact the arithmetic.
    if not (baseline_justification or "").strip():
        blockers.append(
            "no baseline_justification — 14064-2 requires the baseline scenario to be "
            "documented as what would have occurred in the ABSENCE of the project; the "
            "reduction is unsubstantiated without it")

    # Leakage — must be assessed, never silently assumed zero (that would overstate every
    # reduction). A finite, non-negative figure is required; 0 is a legitimate ASSERTED
    # result of an assessment, a negative 'leakage' is not (it would inflate the reduction).
    leakage = None
    no_leakage = []         # why there is no leakage figure to subtract
    if leakage_tco2e is None:
        no_leakage.append(
            "leakage_tco2e not quantified — 14064-2 requires a leakage assessment (emission "
            "increases outside the project boundary caused by the project); pass 0 only if a "
            "documented assessment found none")
    else:
        try:
            leakage = float(leakage_tco2e)
        except (TypeError, ValueError):
            leakage = float("nan")
        if not (leakage == leakage) or leakage in (float("inf"), float("-inf")):  # NaN/inf
            no_leakage.append("leakage_tco2e must be a finite number")
            leakage = None
        elif leakage < 0:
            no_leakage.append(
                "leakage_tco2e is negative — leakage can only ADD emissions outside the "
                "boundary (it reduces the net benefit); a negative value would inflate the "
                "reduction")
            leakage = None   # invalid -> null the net figures (as for NaN/inf); NEVER
            #                  subtract a negative and surface an INFLATED net reduction
    blockers.extend(no_leakage)

    # Comparability gates. Subtracting two whole-organisation runs only measures a
    # PROJECT effect if the runs are otherwise alike: a 12-month baseline minus a 3-month
    # project run reports the missing nine months as abatement, and a change of GWP set or
    # organisational boundary shows up the same way. Each is a blocker, not a note —
    # a non-comparable delta is not a smaller reduction, it is not a reduction at all, so
    # it is withheld with the reason (services/run_change), and both scenarios are stated.
    #
    # Frozen questions only (`live=False`), for the reason given above. And asked twice,
    # with the market-based total and without: what only the first returns (a change in
    # how uncovered Scope 2 load was priced) bears on the market-based reduction alone,
    # which is withheld with the reason. No residual mix moves the location-based one.
    _ask = dict(label_a="baseline", label_b="project", quantity="the project reduction",
                measures="a project effect", live=False)
    _location = [] if same_run else cross_run_gates(db, base, proj, market_based=False, **_ask)
    market_only = [] if same_run else [r for r in cross_run_gates(db, base, proj, **_ask)
                                       if r not in _location]
    blockers.extend(_location)
    # The project's own fault is told from the pair's, as every other report tells the run it
    # is over from the base: for one pair they gave `ownership_changed`, and this one another.
    change = change_between(db, base, proj, same_run + unsound["baseline"] + _location,
                            market_only=market_only, behind=unsound["project"])

    # The exact delta. Positive = the project emitted LESS than the baseline = a reduction.
    gross_loc = (None if change.withheld else (base.total_co2e - proj.total_co2e) / 1000.0)
    gross_mkt = (None if change.market_withheld else
                 (base.total_co2e_market - proj.total_co2e_market) / 1000.0)
    # Null with why where the gross is withheld or there is no leakage to take from it.
    no_net_loc = change.withheld + no_leakage
    no_net_mkt = change.market_withheld + no_leakage
    # As published, for the flags are read off these: 0.0000001 t of leakage less than the
    # gross left a net of 0.0 beside a flag that called it a reduction.
    net_loc = None if no_net_loc else round(gross_loc - leakage, 6)
    net_mkt = None if no_net_mkt else round(gross_mkt - leakage, 6)

    # A net INCREASE is a legitimate quantification result — the project didn't reduce. It
    # is NOT a disclosure defect (so not a blocker), but it must never be dressed up as a
    # reduction. Reduction status is PER BASIS: the location- and market-based nets can
    # disagree in sign (e.g. a baseline carrying contractual instruments the project drops
    # is a location reduction but a market-based increase). A single location-only flag next
    # to both net figures would label that market increase as abatement, so each basis
    # carries its own flag and the note says they can diverge.
    # A net that is not known is not "no reduction": with no leakage given, or a negative one,
    # both flags were False beside a null net, and the PDF printed "No".
    is_reduction_location_based = None if net_loc is None else net_loc > 0
    is_reduction_market_based = None if net_mkt is None else net_mkt > 0

    return {
        "framework": "ISO 14064-2 (GHG project quantification)",
        "period_comparability": period_payload(
            db, base, proj, key_a="baseline", key_b="project",
            note="Baseline and project periods must be within this tolerance of each "
                 "other; a longer baseline would otherwise report the extra elapsed "
                 "time as abatement."),
        "disclosure_ready": not blockers,
        "blockers": blockers,
        "assertion_status": "unverified_quantification",
        "assertion_note": (
            "The quantitative core a validator/verifier would check under ISO 14064-3, NOT "
            "a validated project plan or verified assertion. Reduction = baseline scenario "
            "- project scenario - leakage, from two immutable calculation runs."),
        "project": {
            "name": (project_name or "").strip() or None,
            "baseline_run_id": base.id,
            "project_run_id": proj.id,
            "gwp_set": proj.gwp_set,
            "baseline_justification": (baseline_justification or "").strip() or None,
            "scenario_notes": scenario_notes or None,
        },
        "quantification_tco2e": {
            "baseline_scenario_location_based": round(base.total_co2e / 1000.0, 6),
            "project_scenario_location_based": round(proj.total_co2e / 1000.0, 6),
            "baseline_scenario_market_based": round(base.total_co2e_market / 1000.0, 6),
            "project_scenario_market_based": round(proj.total_co2e_market / 1000.0, 6),
            **change.said(),
            "gross_reduction_location_based": (round(gross_loc, 6) if gross_loc is not None
                                               else None),
            "gross_reduction_market_based": (round(gross_mkt, 6) if gross_mkt is not None
                                             else None),
            "leakage": (round(leakage, 6) if leakage is not None else None),
            "net_reduction_location_based": net_loc,
            "net_reduction_market_based": net_mkt,
            "is_reduction_location_based": is_reduction_location_based,
            "is_reduction_market_based": is_reduction_market_based,
            **change.said_of_market(),
            **said_of("net_location_based", no_net_loc),
            **said_of("net_market_based", no_net_mkt),
            "note": ("baseline - project - leakage; POSITIVE = a reduction, NEGATIVE = the "
                     "project scenario emitted MORE than the baseline (an increase, not "
                     "abatement). Leakage is subtracted from the gross benefit. Reduction "
                     "status is PER BASIS: the location- and market-based nets can diverge "
                     "in sign (a location reduction can coincide with a market-based "
                     "increase, e.g. when a baseline held contractual instruments the "
                     "project does not) — read each is_reduction_* flag against its own net. "
                     "Where a net is not known, it and its flag are null and "
                     "net_*_based_reason says why; null is not 'no reduction'."),
        },
        "conservativeness_note": (
            "ISO 14064-2 requires that, where assumptions or data are uncertain, values be "
            "chosen so as NOT to overstate the reduction (conservative baseline high, "
            "project low, leakage complete). The engine subtracts the supplied leakage and "
            "surfaces the inputs; it does not and cannot audit the conservativeness of the "
            "underlying scenario data."),
        "double_counting_warning": (
            "This is a PROJECT-level reduction (ISO 14064-2), a SEPARATE account from the "
            "organisation's corporate GHG inventory (ISO 14064-1 / GHG Protocol). Do NOT add "
            "it to, or net it against, the corporate inventory total — the project's effect "
            "is already reflected in the organisation's own emissions over time, and "
            "counting both double-counts. A reduction claimed here and also sold or "
            "transferred as a credit would be double-counted again."),
        "requirements_not_produced": _NOT_PRODUCED,
        "methodology": (
            f"ISO 14064-2 project quantification: exact difference between immutable "
            f"baseline run #{base.id} and project run #{proj.id}, less supplied leakage; "
            f"{proj.gwp_set} GWP-100. Fossil CO2e total on each side; biogenic removals "
            f"tracked separately and not folded in. No reduction is stated between runs "
            f"that cannot be compared (another GWP vintage, boundary or period length: "
            f"status, reason); a residual-mix methodology change withholds the "
            f"market-based reduction alone (market_based_status)."),
    }

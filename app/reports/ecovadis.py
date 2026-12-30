"""EcoVadis Environment-theme readiness (evidence pack + gap list).

EcoVadis is a RATINGS scheme, not a carbon-accounting standard. It assesses four
themes — Environment, Labour & Human Rights, Ethics, Sustainable Procurement —
and scores each on a management-system model: POLICIES (commitments) ->
ACTIONS (measures taken) -> RESULTS (reported KPIs) -> REPORTING & VERIFICATION
(disclosure, certification, third-party assurance).

This renderer assembles, from the org's immutable inventory, the evidence an
EcoVadis assessor asks for on the CARBON/ENERGY portion of the Environment
theme, and names the gaps that would weaken it.

Deliberately NOT produced (fail-closed on honesty, not just on numbers):
  * a score or medal — only EcoVadis issues those; nothing here predicts one;
  * the Labour & Human Rights, Ethics, and Sustainable Procurement themes —
    the platform holds no data model for them;
  * the non-carbon parts of Environment (water, waste, biodiversity beyond the
    TNFD module, product end-of-life).
Policy/certification/report-publication inputs are SELF-ATTESTED by the caller
and labelled as such — the platform cannot verify them. So is a target's
SBTi-validation flag: a target records no validation evidence, so the flag is never
stated as a validation.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun, EmissionsTarget, MarketInstrument, AssuranceEngagement
from ..services.boundary import boundary_completeness, boundary_comparable
from ..services.run_coverage import coverage_blocker, coverage_reason
from ..services.calc import scope_declaration_completeness
from ..services.finite import percent, ratio as _ratio, shown as _shown
from ..services.residual_mix import residual_mix_comparable
from ..services.run_integrity import stale_run_blocker
from ..services.comparability import (period_comparable, period_payload, period_scope_gate,
                                      cross_run_gates,
                                      denominator_period_comparable)
from ..services.run_change import (base_not_earlier, change_between, counted_twice,
                                   reporting_run_behind)
from .summary import summary
from .secr import _energy_kwh

# Contractual instruments that evidence low-carbon electricity procurement.
_CONTRACTUAL = ("rec", "ppa", "supplier_specific")


def _own_run(db: Session, organisation_id: int, run_id: int) -> Optional[CalculationRun]:
    """Org-scoped run lookup — a baseline run id from another tenant resolves to None."""
    return db.query(CalculationRun).filter(
        CalculationRun.id == run_id,
        CalculationRun.organisation_id == organisation_id).first()


def _status(evidence: list, gaps: list) -> str:
    if not evidence:
        return "missing"
    return "evidenced" if not gaps else "partial"


def ecovadis_readiness(db: Session, organisation_id: int, run_id: Optional[int] = None,
                       baseline_run_id: Optional[int] = None,
                       intensity_denominator: Optional[float] = None,
                       intensity_denominator_period_days: Optional[int] = None,
                       denominator_unit: str = "revenue",
                       has_environmental_policy: bool = False,
                       iso_14001_certified: bool = False,
                       published_sustainability_report: bool = False) -> dict:
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {
            "framework": "EcoVadis (Environment theme — carbon & energy readiness)",
            "assessment_ready": False,
            "blockers": ["no calculation run exists — EcoVadis Results require a "
                         "reported GHG inventory"],
        }
    run = db.get(CalculationRun, run_info["id"])

    # Fail-closed gates, consistent with the disclosure renderers: an incomplete or
    # stale inventory must not be handed to an assessor as evidence.
    blockers = []
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — {s['partial_reasons']}")
    if s["coverage"]["stale"]:
        blockers.append(stale_run_blocker(db, run))
    # EcoVadis evidence rests on consolidated emissions — an unresolved boundary
    # means the figures in the evidence pack are not disclosable.
    blockers.extend(boundary_completeness(db, run).get("blockers", []))
    # The carbon score rests on the scope split three times over: the scope-1+2
    # intensity, the procurement saving (scope 2 location minus market), and the
    # free-text evidence that states each scope's tonnage to an assessor. An
    # assumed scope zeroes the first two and makes the third a guess in prose.
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))
    # The Results pillar states the year's emissions and energy. An unscoped run covers the
    # whole uploaded history, and only an intensity denominator used to catch that.
    blockers.extend(period_scope_gate(
        db, run, framework="EcoVadis",
        requirement="the Results-pillar emissions and energy KPIs"))

    by_scope = {r["scope"]: r["co2e"] for r in s["by_scope"]}
    scope1 = by_scope.get("1", 0.0)
    scope3 = by_scope.get("3", 0.0)
    s2 = s.get("scope2") or {}
    scope2_loc = s2.get("location_based", 0.0)
    scope2_mkt = s2.get("market_based", 0.0)
    # Own-operations energy on the CONSOLIDATED basis — the same call GRI 302-1 and ESRS
    # E1-5 make. The defaults (all scopes, gross physical energy) put a different kWh
    # figure beside the same run's consolidated emissions than the GRI 305/302 report an
    # assessor cross-checks this pack against, and implied a wrong intensity against them.
    energy = _energy_kwh(db, run, scopes=("1", "2"), consolidated=True)
    # The energy KPI's own refusal, from the one place that knows whether the figure
    # could be measured at all. Separate from the scope gate above: that one is about the
    # Scope 1/2 EMISSIONS split, this one about the kWh figure beside it.
    blockers.extend(energy["blockers"])

    # --- RESULTS: the reported KPIs ------------------------------------------
    results_evidence, results_gaps = [], []
    def _t(kg):
        return _shown(kg / 1000, "tCO2e", ".3f")
    results_evidence.append(f"GHG inventory reported: Scope 1 {_t(scope1)}, "
                            f"Scope 2 {_t(scope2_loc)} (location) / {_t(scope2_mkt)} "
                            f"(market), Scope 3 {_t(scope3)}")
    if not energy["determinable"]:
        # "No energy reported" and "energy not measurable" are different facts with
        # different remedies, and the first one asserts a consumption of zero that
        # nothing here observed.
        results_gaps.append(
            "energy KPI is NOT MEASURABLE: the own-operations (Scope 1/2) kWh total is "
            "whatever the scope filter matched on a run whose scope was assumed, so it "
            "is neither a reported energy figure nor a measured absence of one")
    elif energy["total_kwh"] > 0:
        results_evidence.append(
            f"Energy consumption reported: {_shown(energy['total_kwh'], 'kWh', '.0f')} "
            f"(own operations, Scope 1/2; {energy['basis']})")
    else:
        results_gaps.append("no energy-carrier consumption reported (kWh) — EcoVadis "
                            "Results expect an energy KPI alongside emissions")
    # An assessor must not read a partial kWh figure as the whole energy footprint.
    if energy.get("carriers_omitted"):
        results_gaps.append(
            f"energy KPI is INCOMPLETE: {', '.join(sorted(energy['carriers_omitted']))} "
            f"carry energy that the kWh total excludes, while their emissions are in the "
            f"Scope 1/2 figures reported beside it")
    if energy.get("carriers_unclassified"):
        results_gaps.append(
            f"energy KPI completeness cannot be determined: "
            f"{', '.join(sorted(energy['carriers_unclassified']))} are recorded as a mass "
            f"or volume under a category this build does not classify, so whether they "
            f"carry energy the kWh total leaves out is not known")
    if scope3 <= 0:
        results_gaps.append("no Scope 3 emissions reported — value-chain emissions are "
                            "expected for a strong Environment score")
    intensity = None
    if intensity_denominator and intensity_denominator > 0:
        # Same per-period rule as every other intensity ratio in this codebase.
        _dp = denominator_period_comparable(db, run, intensity_denominator_period_days,
                                            ratio_name="EcoVadis intensity")
        if _dp:
            blockers.append(_dp)
        intensity = round(_ratio((scope1 + scope2_loc) / 1000.0, intensity_denominator,
                                 "intensity_denominator"), 6)
        results_evidence.append(f"Intensity: {_shown(intensity, 'tCO2e')} (Scope 1+2 "
                                f"location) per {denominator_unit}")
    else:
        results_gaps.append("no intensity metric — supply an intensity_denominator "
                            "(e.g. revenue, FTE) for a normalised KPI")
    _coverage = coverage_blocker(s["coverage"])
    if _coverage:
        results_gaps.append(_coverage)

    # --- ACTIONS: measures actually taken -------------------------------------
    actions_evidence, actions_gaps = [], []
    instruments = db.query(MarketInstrument).filter(
        MarketInstrument.organisation_id == organisation_id).all()
    renewable = [i for i in instruments
                 if i.instrument_type in _CONTRACTUAL and (i.kg_co2e_per_kwh or 0.0) == 0.0]
    procurement_saving_t = max(0.0, (scope2_loc - scope2_mkt)) / 1000.0
    if renewable:
        actions_evidence.append(
            f"{len(renewable)} zero-carbon electricity contract(s) "
            f"({', '.join(sorted({i.instrument_type for i in renewable}))}); "
            f"{s2.get('kwh_contractual', 0.0):.0f} kWh contractually covered in this run")
    if procurement_saving_t > 0:
        actions_evidence.append(
            f"Contractual procurement reduces market-based Scope 2 by "
            f"{procurement_saving_t:.3f} tCO2e vs location-based")
    if not renewable:
        actions_gaps.append("no zero-carbon electricity procurement (REC/PPA/supplier-specific) "
                            "recorded — a primary Environment 'Actions' evidence item")

    # Measured reduction vs a baseline run (the strongest Actions evidence) — and the
    # single figure in this pack most likely to be quoted back as an achievement. It is
    # the same two-immutable-runs subtraction GRI 305-5 makes, so it carries the same
    # comparability gates: a "reduction" that spans a GWP vintage, a boundary change, a
    # stale baseline or a shorter reporting period is an artefact of the method, and
    # submitting it as evidence of action is a misrepresentation, not a weak KPI. Each is
    # a blocker on the pack, and the change is withheld with it (services/run_change): it
    # stood among the evidence beside the blocker. The trend is built from the
    # LOCATION-based totals alone (`total_co2e`), which no residual mix moves, so the
    # residual-mix gate is not asked: it refused a trend it could not change.
    trend = None
    trend_comparability = None
    warnings = []
    if baseline_run_id is not None:
        base = _own_run(db, organisation_id, baseline_run_id)
        _ask = dict(label_a="baseline", label_b="current", measures="a measured reduction",
                    prefix="trend_vs_baseline: ", select_a="baseline_run_id")
        # Whether it is a baseline is asked before what its total is. A run that left out every
        # activity it had, one over none, and one computed before its year's bills came each
        # hold 0, and each was passed over as a year without emissions, the assessment ready.
        not_earlier = base_not_earlier(
            db, base, run, **_ask, published="current minus baseline") if base else []
        refused = not_earlier or (cross_run_gates(
            db, base, run, quantity="the trend", market_based=False, **_ask) if base else [])
        blockers.extend(refused)
        if base is None:
            blockers.append("baseline_run_id not found for this organisation")
        elif not refused and (base.total_co2e or 0.0) <= 0:
            actions_gaps.append("baseline run has no emissions to compare against")
        else:
            if not not_earlier:
                warnings = counted_twice(db, base, run, label_a="baseline", label_b="current",
                                         prefix="trend_vs_baseline: ")
            change = change_between(
                db, base, run, refused, out_of_order=bool(not_earlier),
                behind=reporting_run_behind(
                    db, run, label="current", quantity="the trend"))
            trend_comparability = period_payload(
                db, base, run, key_a="baseline", key_b="current",
                note="A trend is only evidence of action if the two runs cover the same "
                     "length of time; a 12-month baseline against a 3-month current run "
                     "shows a 75% 'reduction' that is entirely elapsed time.")
            base_kg = base.total_co2e or 0.0
            delta = (run.total_co2e or 0.0) - base_kg
            # Read off the figure as it is published: 0.0000002 t less was a "reduction" of
            # 0.0, and evidence of one.
            delta_t = round(delta / 1000.0, 6) or 0.0
            pct = None if change.withheld else 100.0 * delta / base_kg if delta_t else 0.0
            trend = {
                "baseline_run_id": base.id,
                "baseline_tco2e": round(base_kg / 1000.0, 6),
                "current_tco2e": round((run.total_co2e or 0.0) / 1000.0, 6),
                **change.said(),
                "change_tco2e": None if change.withheld else delta_t,
                "change_pct": None if change.withheld else round(pct, 2),
                "direction": (None if change.withheld else "reduction" if delta_t < 0
                              else "increase" if delta_t > 0 else "flat"),
                "baseline_gwp_set": base.gwp_set,
                "current_gwp_set": run.gwp_set,
                "comparability_note": "Stated only where the baseline run's period begins "
                                      "and ends before the current one does (days in both "
                                      "are named in `warnings`), and the two runs "
                                      "are each sound and current, and share a GWP set, an "
                                      "organisational boundary and a comparable period "
                                      "length; where one of these fails the change is "
                                      "null with the reason, and is no evidence. "
                                      "Location-based totals: no residual-mix pricing "
                                      "change moves them.",
            }
            if change.withheld:
                # Neither evidence nor "no reduction demonstrated": it is not known.
                actions_gaps.append(
                    f"the change in emissions vs baseline run #{base.id} cannot be "
                    f"determined, so no measured reduction is evidenced — "
                    f"trend_vs_baseline gives the reason")
            elif delta_t < 0:
                actions_evidence.append(
                    f"Measured reduction of {percent(abs(pct))} vs baseline run #{base.id}")
            else:
                actions_gaps.append(
                    f"emissions are {pct:.1f}% vs baseline run #{base.id} (no reduction "
                    "demonstrated) — EcoVadis Actions look for a measured downward trend")
    else:
        actions_gaps.append("no baseline run supplied — pass baseline_run_id to evidence a "
                            "measured reduction trend")

    # --- POLICIES: quantified commitments -------------------------------------
    policies_evidence, policies_gaps = [], []
    targets = db.query(EmissionsTarget).filter(
        EmissionsTarget.organisation_id == organisation_id).order_by(EmissionsTarget.id).all()
    # `sbti_validated` is whatever POST /targets was sent: no reference and no validation
    # date is asked for, and a target has no field to hold one. Printed as "SBTi
    # VALIDATED", it stated a third-party validation as fact and dropped the gap below.
    for t in targets:
        policies_evidence.append(
            f"{t.target_type} target '{t.name}': {percent(100 * t.target_reduction_pct)} "
            f"reduction on scopes {t.scope_coverage} by {t.target_year} vs {t.base_year}"
            + (f" (ambition {t.ambition})" if t.ambition else "")
            + (" — SBTi validation SELF-ATTESTED (no validation evidence is recorded on "
               "the target)" if t.sbti_validated else " — not SBTi-validated"))
    if not targets:
        policies_gaps.append("no quantified emissions-reduction target set — EcoVadis expects "
                             "a public, time-bound, quantified commitment")
    else:
        # No target can carry validation evidence yet, so none is evidenced as validated.
        flagged = [t.name for t in targets if t.sbti_validated]
        policies_gaps.append(
            "no SBTi-validated target — external validation strengthens the Policies pillar"
            + (f"; the validation flagged on {flagged} is self-attested, and the platform "
               f"records no evidence of it" if flagged else ""))
    if has_environmental_policy:
        policies_evidence.append("Formal environmental/climate policy in place (SELF-ATTESTED)")
    else:
        policies_gaps.append("no formal environmental/climate policy attested")

    # --- REPORTING & VERIFICATION ---------------------------------------------
    rv_evidence, rv_gaps = [], []
    eng = db.query(AssuranceEngagement).filter(
        AssuranceEngagement.organisation_id == organisation_id,
        AssuranceEngagement.run_id == run.id).order_by(AssuranceEngagement.id.desc()).first()
    if eng and eng.status == "concluded":
        rv_evidence.append(
            f"Third-party assurance over this run: {eng.standard} ({eng.level} assurance), "
            f"opinion {eng.opinion or 'n/a'}"
            + (f", assuror {eng.assuror_name}" if eng.assuror_name else ""))
    elif eng:
        rv_gaps.append(f"assurance engagement exists but is {eng.status} (not concluded)")
    else:
        rv_gaps.append("no third-party assurance over this run — verified data materially "
                       "strengthens the Environment score")
    if iso_14001_certified:
        rv_evidence.append("ISO 14001 environmental management system certified (SELF-ATTESTED)")
    else:
        rv_gaps.append("no ISO 14001 certification attested")
    if published_sustainability_report:
        rv_evidence.append("Sustainability report published (SELF-ATTESTED)")
    else:
        rv_gaps.append("no published sustainability report attested")
    rv_evidence.append("Disclosure reports available from this inventory: CDP export, "
                       "CSRD ESRS E1, ISSB IFRS S2, GRI 305, UK SECR")

    pillars = {
        "policies": {"status": _status(policies_evidence, policies_gaps),
                     "evidence": policies_evidence, "gaps": policies_gaps},
        "actions": {"status": _status(actions_evidence, actions_gaps),
                    "evidence": actions_evidence, "gaps": actions_gaps},
        "results": {"status": _status(results_evidence, results_gaps),
                    "evidence": results_evidence, "gaps": results_gaps},
        "reporting_and_verification": {"status": _status(rv_evidence, rv_gaps),
                                       "evidence": rv_evidence, "gaps": rv_gaps},
    }

    return {
        "framework": "EcoVadis (Environment theme — carbon & energy readiness)",
        "assessment_ready": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        # The KPIs below are reported per scope; an assumed scope is a caveat on the
        # evidence, and evidence submitted without it overstates what was verified.
        # None when nothing was assumed.
        "scope_assumptions": s.get("scope_assumptions"),
        "run": run_info,
        "pillars": pillars,
        "kpis": {
            "scope1_tco2e": round(scope1 / 1000.0, 6),
            "scope2_location_tco2e": round(scope2_loc / 1000.0, 6),
            "scope2_market_tco2e": round(scope2_mkt / 1000.0, 6),
            "scope3_tco2e": round(scope3 / 1000.0, 6),
            "total_tco2e_location": round((run.total_co2e or 0.0) / 1000.0, 6),
            "energy_kwh": round(energy["total_kwh"], 3),
            # The caveats travel WITH the number: which carriers it covers, which
            # energy-bearing ones it omits, its basis, and the diesel calorific-value
            # assumption all live in these notes.
            "energy_boundary": "own operations (Scope 1/2 line items)",
            "energy_basis": energy["basis"],
            "energy_carriers_reported": energy["carriers_reported"],
            "energy_carriers_omitted": energy.get("carriers_omitted"),
            "energy_carriers_unclassified": energy.get("carriers_unclassified"),
            # The shared verdict, not a local re-derivation of it. `not carriers_omitted`
            # read an EMPTY measurement as a complete inventory: on a run whose scope was
            # assumed, the Scope 1/2 filter matched no rows, so no carrier could be
            # recorded as omitted and this KPI certified 0.0 kWh as the whole footprint.
            # None (cannot_determine) is the only honest third answer; `determinable`
            # beside it keeps a measured zero distinguishable from an unmeasured one.
            "energy_complete": energy["complete"],
            "energy_determinable": energy["determinable"],
            "energy_notes": energy["notes"],
            "intensity_tco2e_per_denominator": intensity,
            "denominator_unit": denominator_unit,
            "coverage_pct": s["coverage"]["coverage_pct"],
            **coverage_reason(s["coverage"]),
            "data_quality_score": s["data_quality"]["emissions_weighted_score"],
        },
        "trend_vs_baseline": trend,
        "trend_period_comparability": trend_comparability,
        "all_gaps": sorted({g for p in pillars.values() for g in p["gaps"]}),
        "not_assessed": [
            "Labour & Human Rights theme (no data model)",
            "Ethics theme (no data model)",
            "Sustainable Procurement theme (no data model)",
            "Non-carbon Environment topics (water, waste, product end-of-life)",
            "The EcoVadis score/medal itself — only EcoVadis issues it; nothing here predicts one",
        ],
        "note": "Evidence pack for the carbon/energy portion of the EcoVadis Environment "
                "theme, assembled from the org's immutable inventory. Policy, ISO 14001 and "
                "report-publication inputs, and a target's SBTi-validation flag, are "
                "SELF-ATTESTED and unverifiable by the platform.",
    }

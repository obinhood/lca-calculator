"""CDP Climate questionnaire export.

Maps one immutable CalculationRun onto the CDP climate datapoints using the
long-standing C-question codes (C6 emissions data, C6.10 intensity, C10
verification). CDP renumbered modules in its 2024 integrated questionnaire —
the classic codes remain the lingua franca and each field carries its label,
but VERIFY the mapping against the current questionnaire release before
submission (surfaced in the payload, not hidden).
"""
import math
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun
from ..services.comparability import denominator_period_comparable
from .summary import summary, run_factor_sources
from ..services.biogenic import run_pool as biogenic_pool
from .dq_crosswalk import methodology_sentence
from .scope3 import category_tco2e
from ..services.ghgp import scope3_completeness
from ..services.boundary import boundary_completeness
from ..services.method_shares import primary_share_shown
from ..services.run_coverage import coverage_blocker, coverage_shown
from ..services.run_integrity import stale_run_blocker
from ..services.calc import scope_declaration_completeness
from ..services.residual_mix import scope2_residual_mix_completeness
from ..services.instruments import over_declaration_gate
from ..services.finite import ratio as _ratio


def cdp_export(db: Session, organisation_id: int, run_id: Optional[int] = None,
               intensity_denominator: Optional[float] = None,
               intensity_denominator_unit: Optional[str] = None,
               intensity_denominator_period_days: Optional[int] = None,
               verification_status: str = "no_third_party_verification") -> dict:
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {"framework": "CDP Climate", "submission_ready": False,
                "blockers": ["no calculation run exists — upload activities and run a calculation"]}
    run = db.get(CalculationRun, run_info["id"])

    blockers = []
    cov = s["coverage"]
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — excluded activities: {s['partial_reasons']}")
    if cov["stale"]:
        blockers.append(stale_run_blocker(db, run))
    _coverage = coverage_blocker(cov)
    if _coverage:
        blockers.append(_coverage)
    denom_ok = (intensity_denominator is not None
                and math.isfinite(intensity_denominator) and intensity_denominator > 0)
    if not denom_ok:
        blockers.append("intensity_denominator required (finite, > 0) for C6.10")
    else:
        # A denominator is a quantity PER PERIOD, and C6.10 divides a period-scoped total
        # by it. GRI has gated this since it existed; C6.10 accepted a bare float, so the
        # SAME run and the SAME denominator made one renderer refuse and this one publish
        # a ratio out by the ratio of the spans — with both inputs individually correct.
        _dp = denominator_period_comparable(db, run, intensity_denominator_period_days,
                                            ratio_name="C6.10 intensity")
        if _dp:
            blockers.append(_dp)

    # CDP C6.5 IS the 15-category Scope 3 grid — screen all 15.
    blockers.extend(scope3_completeness(db, run).get("blockers", []))
    blockers.extend(scope2_residual_mix_completeness(db, run).get("blockers", []))
    # Declared contractual VOLUME, beside the residual-mix treatment: one gate
    # answers how uncovered load was priced, the other whether the covered load
    # was ever consumed. A market-based figure needs both to be publishable.
    blockers.extend(over_declaration_gate(db, run).get("blockers", []))
    blockers.extend(boundary_completeness(db, run).get("blockers", []))
    # C6.1, C6.3 and C6.5 are scope-keyed questionnaire rows: the response is the
    # split, field by field. C6.1 gross Scope 1 and C6.3 Scope 2 both read 0.0 over
    # an assumed category, and C6.10 intensity divides that same Scope 1 + 2 sum.
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))
    _financed_tco2e = (run.financed_co2e or 0.0) / 1000.0

    by_scope = {row["scope"]: row["co2e"] for row in s["by_scope"]}
    # C6.10's numerator: gross Scope 1 + Scope 2 on the location basis only.
    _scope12_tco2e = (by_scope.get("1", 0.0) + s["scope2"]["location_based"]) / 1000.0
    ef_sources = run_factor_sources(db, run)
    dq = s.get("data_quality") or {}

    _biogenic = biogenic_pool(db, run)   # None + reason if not determined
    return {
        "framework": "CDP Climate",
        "questionnaire_note": "Classic C-question codes; CDP renumbered modules in "
                              "the 2024 integrated questionnaire — verify mapping "
                              "against the current release before submission.",
        "submission_ready": not blockers,
        "blockers": blockers,
        # C6.1/C6.3/C6.5 ARE the scope split. Where a category was unrecognised, the
        # scope behind those answers is a machine guess — the caveat has to travel with
        # the figure into the submission, not stop at /reports/summary. None when every
        # activity's scope was declared or matched a rule.
        "scope_assumptions": s.get("scope_assumptions"),
        "run": run_info,
        "answers": {
            "C5.2_base_year_emissions": None,   # set when a base year is designated
            "C6.1_scope1_gross_tco2e": round(by_scope.get("1", 0.0) / 1000.0, 6),
            "C6.3_scope2_location_tco2e": round(s["scope2"]["location_based"] / 1000.0, 6),
            "C6.3_scope2_market_tco2e": round(s["scope2"]["market_based"] / 1000.0, 6),
            # None when Cat 15 is declared through BOTH activity lines and a PCAF
            # portfolio: adding them double-counts the same investee (GHGP Ch.9).
            "C6.5_scope3_tco2e": (
                None if s.get("cat15_double_count_blocked")
                else round(by_scope.get("3", 0.0) / 1000.0 + _financed_tco2e, 6)),
            "C6.5_cat15_double_count_blocked": bool(s.get("cat15_double_count_blocked")),
            "C6.5_scope3_excl_financed_tco2e": round(by_scope.get("3", 0.0) / 1000.0, 6),
            "C6.5_scope3_by_ghgp_category_tco2e": category_tco2e(s.get("scope3_ghgp") or {}),
            "C6.5_cat15_financed_tco2e": round(_financed_tco2e, 6) if run.financed_co2e is not None else None,
            "C6.7_biogenic_co2_tco2": _biogenic.tco2,
            **_biogenic.reason_entry("C6.7_biogenic_co2_reason"),
            # CDP C6.10 asks for gross global combined SCOPE 1 AND 2 emissions per unit
            # of total revenue. Computing it over the whole inventory plus financed
            # emissions inflated the filed ratio by the entire value chain.
            "C6.10_intensity": ({
                "tco2e_per_unit": round(_ratio(_scope12_tco2e, intensity_denominator,
                                               "intensity_denominator"), 6),
                "numerator_tco2e": round(_scope12_tco2e, 6),
                "numerator_basis": "gross Scope 1 + Scope 2 (location-based), per CDP "
                                   "C6.10 — NOT the whole inventory and NOT including "
                                   "Scope 3 or financed emissions",
                "denominator": intensity_denominator,
                "denominator_unit": intensity_denominator_unit or "unit",
            } if denom_ok else None),
            "C10.1_verification_status": verification_status,
        },
        "methodology": f"GHG Protocol Corporate Standard; {run.gwp_set} GWP-100 per gas "
                       f"at calculation time; factors: {', '.join(ef_sources) or 'none'}; "
                       f"immutable run #{run.id}; coverage {coverage_shown(cov)}; "
                       f"emissions-weighted DQ "
                       f"{dq.get('emissions_weighted_score') if dq.get('has_data') else 'n/a'}; "
                       f"primary-data share {primary_share_shown(s['method_split'])}."
                       + methodology_sentence(dq),
        # The DQ cited above is pedigree only; this says what that leaves out.
        "data_quality_crosswalk": dq.get("crosswalk"),
        "coverage": cov,
        "exclusions": s["exclusions"],
    }

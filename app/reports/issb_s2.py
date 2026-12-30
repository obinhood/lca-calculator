"""ISSB IFRS S2 (Climate-related Disclosures) renderer + jurisdiction profiles.

IFRS S2 is the global baseline that UK SRS, Japan (SSBJ), Singapore (SGX),
Hong Kong (HKEX) and other adopting jurisdictions anchor on — one renderer,
thin per-jurisdiction profiles (regulator, phase-in, reliefs) on top.

Quantitative datapoints this platform substantiates (S2 paras 29-33):
  * Gross Scope 1, Scope 2 (location-based required; market-based/contractual
    instrument information disclosed alongside), Scope 3 with category detail.
  * Measured per the GHG Protocol Corporate Standard, per-gas GWP applied at
    calculation time. S2 expects the LATEST IPCC GWP values (AR6): a run
    computed under AR5 is gated, not silently passed.
  * Biogenic CO2 separately; methodology, coverage and data-quality context.
Disclosures the platform does not produce (governance, strategy, scenario
analysis, industry/SASB metrics, internal carbon price, remuneration links,
capex alignment) are listed under ``not_covered`` — honest scope, not implied
completeness. Same fail-closed gate doctrine as every other renderer.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun
from .summary import summary, run_factor_sources
from ..services.biogenic import served_pool as biogenic_pool
from .dq_crosswalk import methodology_sentence
from .scope3 import category_tco2e, disclosed_totals_incl_financed
from ..services.ghgp import scope3_completeness
from ..services.boundary import boundary_completeness
from ..services.method_shares import primary_share_shown
from ..services.run_coverage import coverage_blocker, coverage_shown
from ..services.run_integrity import recompute_remedy, stale_run_blocker
from ..services.calc import scope_declaration_completeness
from ..services.removals import removals_completeness
from ..services.restated_removals import not_carried_entry
from ..services.residual_mix import residual_mix_blockers
from ..services.scope2_steps import priced_at_a_rate, stated_again
from ..services.instruments import over_declaration_gate

JURISDICTION_PROFILES = {
    "ISSB": {
        "name": "IFRS S2 (global baseline)",
        "regulator": "ISSB / local adopter",
        "basis": "IFRS S2 as issued",
        "phase_in": "as adopted per jurisdiction",
    },
    "UK_SRS": {
        "name": "UK Sustainability Reporting Standards (UK SRS S2)",
        "regulator": "UK FCA / DBT endorsement",
        "basis": "IFRS S2 with UK endorsement amendments",
        "phase_in": "listed companies phased from FY2026 (first reports 2027); "
                    "interacts with existing SECR duties",
    },
    "JP_SSBJ": {
        "name": "SSBJ Standards (Japan)",
        "regulator": "JFSA / SSBJ",
        "basis": "IFRS S1/S2-aligned SSBJ standards",
        "phase_in": "TSE Prime market phased mandatory reporting from FY2027 "
                    "(largest issuers first)",
    },
    "SG_SGX": {
        "name": "SGX climate reporting (Singapore)",
        "regulator": "SGX RegCo / ACRA",
        "basis": "IFRS S2-based ISSB-aligned climate disclosures",
        "phase_in": "listed issuers from FY2025; large non-listed companies to follow",
    },
    "HK_HKEX": {
        "name": "HKEX climate disclosures (Hong Kong)",
        "regulator": "HKEX / SFC",
        "basis": "HKEX ESG Code Part D, IFRS S2-aligned",
        "phase_in": "phased from FY2025; full alignment for LargeCap by FY2026",
    },
}

NOT_COVERED = [
    "governance and strategy narratives (S2 paras 5-12)",
    "climate resilience / scenario analysis (S2 para 22)",
    "industry-based (SASB-derived) metrics",
    "internal carbon price disclosure",
    "climate targets (pending the target-setting module)",
    "remuneration linkage; capex/financing alignment",
    # Financed emissions (Cat 15) ARE produced — PCAF Part A, in scope3_gross and the
    # totals below, with the ¶B58-B63 exposure detail. Listing them here as unproduced
    # contradicted the numbers in the same payload. What is genuinely absent is the rest
    # of PCAF: facilitated (capital-markets) and insurance-associated emissions, which
    # ¶B61-B63 asks financial institutions to disclose separately from financed.
    "facilitated (capital-markets) and insurance-associated emissions — only PCAF "
    "Part A financed emissions are produced",
]


def issb_s2_report(db: Session, organisation_id: int, run_id: Optional[int] = None,
                   jurisdiction: str = "ISSB") -> dict:
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {"framework": "ISSB IFRS S2", "disclosure_ready": False,
                "blockers": ["no calculation run exists — upload activities and run a calculation"]}
    run = db.get(CalculationRun, run_info["id"])

    profile = JURISDICTION_PROFILES.get(jurisdiction)
    blockers = []
    if profile is None:
        blockers.append(f"unknown jurisdiction profile {jurisdiction!r}; "
                        f"one of {sorted(JURISDICTION_PROFILES)}")
        profile = JURISDICTION_PROFILES["ISSB"]

    by_scope = {row["scope"]: row["co2e"] for row in s["by_scope"]}
    cov = s["coverage"]
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — excluded activities: {s['partial_reasons']}")
    if cov["stale"]:
        blockers.append(stale_run_blocker(db, run))
    _coverage = coverage_blocker(cov)
    if _coverage:
        blockers.append(_coverage)
    # S2 para B23: latest IPCC GWP values unless the jurisdiction requires otherwise.
    if run.gwp_set != "AR6":
        # What is stated under the run's set alone, a run under AR6 would leave out.
        left = stated_again(db, run, "AR6", priced_at_a_rate(db, run))
        blockers.append(f"IFRS S2 expects the latest IPCC GWP values (AR6); this run "
                        f"used {run.gwp_set}. "
                        + recompute_remedy(db, run, select="run_id", gwp_set="AR6",
                                           first=left, clears=lambda r: not left)
                        + f", or document the jurisdictional requirement permitting "
                          f"{run.gwp_set}")

    # IFRS S2 ¶29(a)(vi): disclose the Scope 3 categories included. Screen all 15.
    s3gate = scope3_completeness(db, run)
    blockers.extend(s3gate.get("blockers", []))
    blockers.extend(residual_mix_blockers(db, run))
    # Declared contractual VOLUME, beside the residual-mix treatment: one gate
    # answers how uncovered load was priced, the other whether the covered load
    # was ever consumed. A market-based figure needs both to be publishable.
    blockers.extend(over_declaration_gate(db, run).get("blockers", []))
    # GHG Protocol Ch.3 boundary (S2 29(a)(iv) disaggregation depends on it).
    blockers.extend(boundary_completeness(db, run).get("blockers", []))
    # S2 29(a) requires Scope 1, 2 and 3 disclosed SEPARATELY, and 29(a)(iv)
    # disaggregates Scope 1 and 2 again by accounting group. Every one of those
    # figures IS the scope split, so an ASSUMED scope is not a caveat alongside
    # them — it is the number. This payload already carried the caveat naming the
    # very categories it guessed, then published scope1_gross 0.0 as ready.
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))
    blockers.extend(removals_completeness(db, run).get("blockers", []))

    # Cat 15 financed emissions (frozen) roll into the disclosed Scope 3 / totals — via
    # the shared helper, so S2, ESRS E1 and SB 253 publish the same number under the same
    # field name, and so the Cat-15 double-count refusal applies here too (it did not:
    # this payload added the two together twelve lines from CDP's refusal of the same sum).
    disclosed = disclosed_totals_incl_financed(s, run)
    _cat15 = (((s.get("scope3_ghgp") or {}).get("categories") or {}).get("15") or {})
    _cat15_financed = _cat15.get("financed_emissions")
    if _cat15_financed is not None:
        # ¶B58-B63: financed emissions must be disclosed WITH the gross exposure and
        # the % of it they cover — a financed figure without its exposure denominator
        # is not interpretable. Now that gross exposure is capturable, its absence
        # blocks rather than being silently omitted.
        if _cat15_financed.get("gross_exposure_total") is None:
            blockers.append("IFRS S2 Cat 15 (¶B58-B63): financed emissions disclosed without "
                            "gross exposure — set gross_exposure_total on the Cat 15 Scope 3 "
                            "declaration so the % of exposure covered can be reported")
        elif _cat15_financed.get("pct_gross_exposure_covered") is None:
            # A declared denominator the numerator cannot be compared to is the same
            # defect as an absent one: the positions could not be totalled in the declared
            # currency, so the ratio was refused instead of approximated.
            blockers.append(
                "IFRS S2 Cat 15 (¶B58-B63): the % of gross exposure covered cannot be "
                "reported — "
                + (_cat15_financed.get("pct_gross_exposure_covered_refused_reason")
                   or "the covered exposure could not be totalled in the declared currency"))

    ef_sources = run_factor_sources(db, run)
    dq = s.get("data_quality") or {}
    _cons = s.get("consolidation") or {}
    s3inv = s.get("scope3_ghgp") or {}
    scope3_cats = category_tco2e(s3inv)
    scope3_categories_included = (
        s3inv["completeness"]["by_status"]["included"] if s3inv.get("assessable") else None)

    methodology = (
        f"GHG emissions measured in accordance with the GHG Protocol Corporate "
        f"Standard as required by IFRS S2, {run.gwp_set} GWP-100 applied per gas at "
        f"calculation time where per-gas factors exist. Emission factors: "
        f"{', '.join(ef_sources) or 'none'}. Scope 2 disclosed location-based with "
        f"market-based/contractual-instrument information alongside (S2 para 29(a)(v)). "
        f"Biogenic CO2 reported separately. Immutable calculation run #{run.id} of "
        f"{run.created_at}; every figure traceable to source records and pinned factor "
        f"versions. Coverage {coverage_shown(cov, '{pct}% ({basis})')}; "
        f"emissions-weighted data-quality score "
        f"{dq.get('emissions_weighted_score') if dq.get('has_data') else 'n/a'} "
        f"(1 best..5 worst); primary-data share "
        f"{primary_share_shown(s['method_split'])}."
    ) + methodology_sentence(dq)

    _biogenic = biogenic_pool(db, run)   # None + reason if not determined
    return {
        "framework": "ISSB IFRS S2",
        "jurisdiction_profile": {"key": jurisdiction, **profile},
        "disclosure_ready": not blockers,
        "blockers": blockers,
        # ¶29(a) requires Scope 1, 2 and 3 disclosed SEPARATELY; where a category was
        # unrecognised that separation rests on a machine guess, so the caveat travels
        # with the figures. None when nothing was assumed.
        "scope_assumptions": s.get("scope_assumptions"),
        "run": run_info,
        "reporting_period_id": run.reporting_period_id,
        "ghg_emissions_tco2e": {
            "scope1_gross": round(by_scope.get("1", 0.0) / 1000.0, 6),
            "scope2_location_based_gross": round(s["scope2"]["location_based"] / 1000.0, 6),
            "scope2_market_based_information": round(s["scope2"]["market_based"] / 1000.0, 6),
            "scope2_contractual_instruments": {
                "kwh_contractual": s["scope2"]["kwh_contractual"],
                "kwh_grid_fallback": s["scope2"]["kwh_grid_fallback"],
                "kwh_residual_mix": s["scope2"]["kwh_residual_mix"],
                "kwh_electricity_accounted": s["scope2"]["kwh_electricity_accounted"],
            },
            "scope3_gross_excl_financed": disclosed["scope3_excl_financed"],
            # None when the Cat-15 double-count refusal fired (B13 blocks the run) —
            # never a silently double-counted sum, and never a zero.
            "scope3_gross": disclosed["scope3"],
            "scope3_by_ghgp_category_tco2e": scope3_cats,
            "scope3_categories_included": scope3_categories_included,
            # IFRS S2 ¶29(a)(vi) + ¶B58-B63 + Dec-2025 ¶29A: financed emissions are a
            # MANDATORY Cat 15 subtotal for financial institutions.
            "scope3_cat15_financed": _cat15_financed,
            "scope3_cat15_financed_included_in_totals": (
                disclosed["financed_evaluated"]
                and not disclosed["cat15_double_count_blocked"]),
            "cat15_double_count_blocked": disclosed["cat15_double_count_blocked"],
            "financed_emissions_note": disclosed["note"],
            "total_location_based": disclosed["total_location_based"],
            "total_market_based": disclosed["total_market_based"],
            "total_location_based_excl_financed":
                disclosed["total_location_based_excl_financed"],
            "total_market_based_excl_financed":
                disclosed["total_market_based_excl_financed"],
            "biogenic_co2_separate": _biogenic.tco2,
            **_biogenic.reason_entry("biogenic_co2_separate_reason"),
            # GHG Protocol Land Sector & Removals: own within-boundary removals, reported
            # SEPARATELY. total_location_based (gross, ¶29(a)) above is UNCHANGED.
            "ghg_removals_tco2e": ({
                "inventory_removals": round(run.total_removals_co2e / 1000.0, 6),
                "reversals": round((run.removals_reversed_co2e or 0.0) / 1000.0, 6),
                "net_removals": round((run.total_removals_co2e
                                       - (run.removals_reversed_co2e or 0.0)) / 1000.0, 6),
                "note": "Own removals within the boundary (GHGP LSRG); never netted into "
                        "the gross totals above. ¶36 target-reliance disclosure pending.",
            } if run.total_removals_co2e is not None else None),
            **not_carried_entry(db, run),
            "gwp_source": f"IPCC {run.gwp_set} GWP-100",
        },
        # IFRS S2 ¶29(a)(iv): Scope 1 and Scope 2 disaggregated between the consolidated
        # accounting group and other investees. Read straight from the frozen boundary
        # (summary._consolidation) so it agrees with every other renderer.
        "scope1_2_disaggregation_29a_iv": {
            "by_accounting_group": _cons.get("disaggregation_by_accounting_group"),
            "scope_split_available": _cons.get("disaggregation_scope_split_available"),
            "basis": _cons.get("disaggregation_basis"),
            "approach": _cons.get("approach"),
        } if _cons.get("assessable") else None,
        "not_covered": NOT_COVERED,
        "method_split": s["method_split"],
        "data_quality": dq,
        "methodology_statement": methodology,
        "coverage": cov,
        "exclusions": s["exclusions"],
    }

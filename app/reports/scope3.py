"""Scope 3 inventory by GHG Protocol category — the 15-row completeness artifact.

REPRODUCTION CONTRACT: this reads ONLY what the run froze —
``calculation_runs``, ``emission_line_items.details`` and
``run_scope3_declarations``. It never joins ActivityRecord, EmissionFactor, or
the live declaration ledger, so re-rendering a filed run years later returns the
same statement even after activities are re-mapped, factors are corrected, or the
screen is edited. The gates `scope3_inventory_report` puts beside the statement are the
exception, by design: whether a run is stale, or its boundary has moved, is a comparison
with the live state, so they read it.

This is the artifact behind ESRS E1 AR 46(i) and IFRS S2 ¶29(a)(vi).
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import EmissionLineItem, RunScope3Declaration, RunFinancedLine
from ..services.boundary import boundary_completeness
from ..services.calc_method import method_of
from ..services.run_coverage import coverage_blocker
from ..services.remedy_steps import exposure_rates
from ..services.run_integrity import period_call, recompute_remedy, stale_run_blocker
from ..services.calc import scope_declaration_completeness
from ..services.ghgp import (
    CATEGORIES, GHGP_TAXONOMIES, UNASSIGNED_SOURCES, scope3_completeness,
    boundary_policy_for_run, boundary_policy_drift,
)
from ..services.pcaf import amounts_by_currency, without_the_call
from ..services.frozen import parse_detail


def _covered_exposure(covered: list, gross_currency) -> dict:
    """Total the covered positions' exposure in ONE currency, or refuse to total it.

    `covered` is the frozen details of the positions that carry investee emissions.
    Positions are held in their own currencies, so this is only a quantity once they are
    in one: summing them raw disclosed 1,000,000 JPY + 1,000,000 USD as 2,000,000 of
    covered exposure, and 133% of a 1,500,000 USD gross.

    Conversion uses ONLY what the run froze (services/pcaf.freeze_exposure_conversion) —
    this module may not join the live fx_rates table, so a run frozen without a loaded
    rate refuses here forever rather than acquiring a different number later.
    """
    by_ccy = amounts_by_currency(
        (d.get("currency"), d.get("outstanding_amount") or 0.0) for d in covered)
    out = {"exposure_covered_by_currency": {(c or "?"): round(v, 2)
                                            for c, v in sorted(
                                                by_ccy.items(),
                                                key=lambda kv: (kv[0] is None, kv[0] or ""))},
           "exposure_covered": None, "exposure_covered_currency": None,
           "exposure_covered_refused_reason": None, "exposure_conversions": None}
    want = (gross_currency or "").strip().upper() or None
    present = list(by_ccy)

    if not present:
        out["exposure_covered"] = 0.0
        out["exposure_covered_currency"] = want
        return out
    if present == [want] or (want is None and len(present) == 1 and present[0] is not None):
        # Single currency, consistent with the declared gross (or no gross currency
        # declared): the raw sum IS the exposure, and no rate is needed or invented.
        out["exposure_covered"] = round(by_ccy[present[0]], 2)
        out["exposure_covered_currency"] = present[0]
        return out
    if want is None:
        out["exposure_covered_refused_reason"] = (
            f"the covered positions span "
            f"{', '.join(sorted(str(c or 'no currency') for c in present))} and the Cat 15 "
            f"screen declares no gross_exposure_currency — there is no currency to state a "
            f"total in, so one is not invented")
        return out

    # Mixed, or single-but-not-the-declared currency: use the frozen conversions.
    total, conversions = 0.0, []
    for d in covered:
        amount = d.get("outstanding_in_declared_currency")
        if amount is None or d.get("exposure_declared_currency") != want:
            held = d.get("currency") or "no currency"
            out["exposure_covered_refused_reason"] = (
                without_the_call(d.get("exposure_fx_unavailable_reason") or "")
                or (f"position {d.get('position_id')} is in {held} and the declared gross "
                    f"exposure is in {want}, but this run froze no {want} conversion for it "
                    f"(runs frozen before the exposure FX conversion existed carry none)"))
            out["unconverted"] = sorted({c for c in present if c and c != want})
            return out
        total += amount
        if d.get("exposure_fx_rate") is not None and d.get("currency") != want:
            conversions.append({"position_id": d.get("position_id"),
                                "from": d.get("currency"), "to": want,
                                "amount": d.get("outstanding_amount"),
                                "rate": d.get("exposure_fx_rate"),
                                "fx_rate_id": d.get("exposure_fx_rate_id"),
                                "fx_rate_inverted": d.get("exposure_fx_rate_inverted"),
                                "fx_year": d.get("exposure_fx_year")})
    out["exposure_covered"] = round(total, 2)
    out["exposure_covered_currency"] = want
    out["exposure_conversions"] = conversions or None
    return out


def _unconverted(db: Session, run) -> list:
    """The currencies of the run's covered exposure it froze no conversion for."""
    declared = db.query(RunScope3Declaration.gross_exposure_currency).filter(
        RunScope3Declaration.run_id == run.id, RunScope3Declaration.category == 15).scalar()
    rows = db.query(RunFinancedLine.details).filter(RunFinancedLine.run_id == run.id)
    covered = [d for d in (parse_detail(r) for (r,) in rows) if _is_covered(d)]
    return _covered_exposure(covered, declared).get("unconverted") or []


def _is_covered(d: dict) -> bool:
    """IFRS S2 ¶B58-B63: a position with no investee emissions adds exposure alone."""
    return (d.get("investee_scope1_tco2e") is not None
            or d.get("investee_scope2_tco2e") is not None)


def _financed_block(db, run, declaration=None) -> dict:
    """Cat 15 financed emissions from the run's FROZEN RunFinancedLine rows."""
    rows = db.query(RunFinancedLine).filter(RunFinancedLine.run_id == run.id).all()
    if not rows and run.financed_co2e is None:
        return {}
    kg = sum(r.co2e for r in rows)
    by_asset, primary_kg = {}, 0.0
    covered = []               # positions that HAVE investee emissions, frozen details
    for r in rows:
        d = parse_detail(r.details)
        ac = d.get("asset_class", "?")
        by_asset[ac] = by_asset.get(ac, 0.0) + r.co2e
        if (d.get("data_quality_score") or 5) <= 2:
            primary_kg += r.co2e
        if _is_covered(d):
            covered.append(d)
    gross_exposure = getattr(declaration, "gross_exposure_total", None) if declaration else None
    gross_currency = getattr(declaration, "gross_exposure_currency", None) if declaration else None
    exp = _covered_exposure(covered, gross_currency)
    if exp.get("unconverted"):
        exp["exposure_covered_refused_reason"] += ". " + recompute_remedy(
            db, run, select="run_id", clears=lambda r: not _unconverted(db, r),
            first=exposure_rates(db, run, exp["unconverted"], gross_currency.strip().upper()))
    covered_exposure = exp["exposure_covered"]
    # The ratio is disclosable only when numerator and denominator are ONE currency. A
    # refused numerator refuses the percentage with it — the reason travels, so a reader
    # sees why the figure is absent instead of a plausible wrong one.
    pct, pct_reason = None, None
    if gross_exposure in (None, 0):
        pct_reason = "no gross exposure is declared on the Cat 15 screen"
    elif covered_exposure is None:
        pct_reason = exp["exposure_covered_refused_reason"]
    elif (exp["exposure_covered_currency"] and gross_currency
            and exp["exposure_covered_currency"] != gross_currency.strip().upper()):
        pct_reason = (f"covered exposure is in {exp['exposure_covered_currency']} and the "
                      f"declared gross exposure in {gross_currency} — not comparable")
    else:
        pct = round(100.0 * covered_exposure / gross_exposure, 2)
    return {
        "tco2e": round(kg / 1000.0, 6),
        "positions": len(rows),
        "as_of": run.financed_as_of,
        "include_investee_scope3": run.financed_include_scope3,
        "by_asset_class_tco2e": {k: round(v / 1000.0, 6) for k, v in by_asset.items()},
        # PCAF's own 1-5 scale — deliberately NOT the ecoinvent pedigree scale, and
        # never blended into the run's data_quality_score.
        "primary_data_pct": (round(100.0 * primary_kg / kg, 2) if kg else None),
        "primary_data_basis": "pcaf_data_quality<=2",
        "data_quality_scale": "PCAF 1 best .. 5 proxy (NOT the ecoinvent pedigree scale)",
        "methodology": "PCAF Part A Financed Emissions (Dec 2022), frozen to the run",
        # IFRS S2 ¶B58-B63: gross exposure and the % of it these emissions cover.
        "gross_exposure_total": gross_exposure,
        "gross_exposure_currency": gross_currency,
        "exposure_covered": covered_exposure,
        "exposure_covered_currency": exp["exposure_covered_currency"],
        # Always present, always correct, and needs no rate: the per-currency exposure is
        # the raw fact behind the total, so a refused total still tells the reader what
        # the portfolio holds.
        "exposure_covered_by_currency": exp["exposure_covered_by_currency"],
        "exposure_covered_refused_reason": exp["exposure_covered_refused_reason"],
        "exposure_conversions": exp["exposure_conversions"],
        "pct_gross_exposure_covered": pct,
        "pct_gross_exposure_covered_refused_reason": pct_reason,
    }


def _tax(run):
    return GHGP_TAXONOMIES.get(run.ghgp_standard_version or "", {})


def scope3_by_ghgp_category(db: Session, run) -> dict:
    """The 15 categories + the unassigned bucket, from frozen lineage only."""
    if not run.ghgp_standard_version:
        return {
            "assessable": False,
            "standard_version": None,
            "note": "This run predates the GHGP 15-category dimension. It has no Scope 3 "
                    "completeness statement, and is deliberately NOT rendered as a clean 15 x "
                    "0.0 table. " + (period_call(run) if run.reporting_period_id is None
                                     else recompute_remedy(db, run, select="run_id")),
        }

    tax = _tax(run)
    decls = {d.category: d for d in db.query(RunScope3Declaration)
             .filter(RunScope3Declaration.run_id == run.id).all()}

    cats = {c: {"co2e_kg": 0.0, "line_count": 0, "method_mix_kg": {}, "primary_kg": 0.0,
                "boundary_not_assessable_lines": 0, "boundary_failed_lines": 0}
            for c in CATEGORIES}
    from ..services.pact_quality import primary_fraction
    unassigned = {"co2e_kg": 0.0, "line_count": 0, "by_activity_category": {},
                  "by_source": {}, "candidates": {}}

    for details, co2e in db.query(EmissionLineItem.details, EmissionLineItem.co2e)\
            .filter(EmissionLineItem.run_id == run.id,
                    EmissionLineItem.method == "location",
                    EmissionLineItem.scope == "3").all():
        d = parse_detail(details)
        kg = co2e or 0.0
        src = d.get("ghgp_category_source") or "unassigned"
        cat = d.get("ghgp_category")
        if cat is None or src in UNASSIGNED_SOURCES:
            unassigned["co2e_kg"] += kg
            unassigned["line_count"] += 1
            ac = d.get("activity_category") or "?"
            unassigned["by_activity_category"][ac] = \
                unassigned["by_activity_category"].get(ac, 0) + 1
            unassigned["by_source"][src] = unassigned["by_source"].get(src, 0) + 1
            if d.get("ghgp_category_candidates"):
                unassigned["candidates"][ac] = d["ghgp_category_candidates"]
            continue
        b = cats[cat]
        b["co2e_kg"] += kg
        b["line_count"] += 1
        m = method_of(d.get("method_type"))
        b["method_mix_kg"][m] = b["method_mix_kg"].get(m, 0.0) + kg
        share = primary_fraction(d)
        if share:           # none of the line is primary: adds none (inf x 0 is nan)
            b["primary_kg"] += kg * share
        if d.get("ghgp_min_boundary_met") is None:
            b["boundary_not_assessable_lines"] += 1
        elif d.get("ghgp_min_boundary_met") is False:
            b["boundary_failed_lines"] += 1

    out = {}
    for c in CATEGORIES:
        b = cats[c]
        t = tax.get(c, {})
        d = decls.get(c)
        total = b["co2e_kg"]
        primary = b["primary_kg"]
        out[str(c)] = {
            "number": c,
            "name": t.get("name"),
            "direction": t.get("direction"),
            "minimum_boundary": t.get("min_boundary"),
            "sale_year_lifetime": t.get("sale_year_lifetime"),
            "co2e_kg": round(total, 6),
            "tco2e": round(total / 1000.0, 6),
            "line_count": b["line_count"],
            "declared_status": d.status if d else "undeclared",
            "justification": d.justification if d else None,
            "screening_estimate_tco2e": d.screening_estimate_tco2e if d else None,
            "materiality_threshold_pct": d.materiality_threshold_pct if d else None,
            "criteria": parse_detail(d.criteria) if (d and d.criteria) else None,
            "method_description": d.method_description if d else None,
            # Temporal basis (Cats 2/11/12) as FROZEN onto the run.
            "temporal_basis": (d.temporal_basis if d else None),
            "temporal_basis_entails": {
                "units_sold": (d.basis_units_sold if d else None),
                "lifetime_years": (d.basis_lifetime_years if d else None),
                "per_unit_annual_co2e_kg": (d.basis_per_unit_annual_co2e_kg if d else None),
            } if (d and d.temporal_basis) else None,
            "calculation_tools": d.calculation_tools if d else None,
            "method_mix_kg": {k: round(v, 6) for k, v in b["method_mix_kg"].items()},
            # AR 46(g): primary-data share, derived per category from each frozen line:
            # its method_type, and a PACT footprint's primaryDataShare (pact_quality).
            "primary_data_pct": (round(100.0 * primary / total, 2) if total else None),
            "primary_data_basis": ("method_type (supplier_specific + hybrid), a PACT "
                                   "footprint at its primaryDataShare"),
            "boundary_not_assessable_lines": b["boundary_not_assessable_lines"],
            "boundary_failed_lines": b["boundary_failed_lines"],
        }

    # Category 15 financed emissions (frozen), attached to the Cat 15 entry.
    # The gross exposure comes from the run's FROZEN Cat 15 declaration.
    financed = _financed_block(db, run, declaration=decls.get(15))
    financed_kg = (run.financed_co2e or 0.0)
    if financed:
        out["15"]["financed_emissions"] = financed
        out["15"]["activity_derived_tco2e"] = out["15"]["tco2e"]

    unassigned["tco2e"] = round(unassigned["co2e_kg"] / 1000.0, 6)
    unassigned["co2e_kg"] = round(unassigned["co2e_kg"], 6)
    unassigned["note"] = (
        "These Scope 3 lines ARE included in total_co2e — the footprint is not "
        "understated — but they carry no GHGP category and therefore cannot be "
        "disclosed. The blocker in `completeness` names the calls that give them one (see "
        "candidates).")

    gate = scope3_completeness(db, run)
    assigned_kg = sum(cats[c]["co2e_kg"] for c in CATEGORIES)
    # If a run holds BOTH activity-derived Cat-15 lines and PCAF financed lines, the
    # gate (B13) blocks it and the two must NOT be summed — so the gross is not a
    # meaningful number. Report it as None rather than a double-counted total.
    cat15_double_count = financed_kg > 0 and cats[15]["co2e_kg"] > 0
    scope3_gross_kg = (None if cat15_double_count
                       else round(assigned_kg + unassigned["co2e_kg"] + financed_kg, 6))
    _bpol = boundary_policy_for_run(run)
    return {
        "assessable": True,
        "standard_version": run.ghgp_standard_version,
        "map_version": run.ghgp_map_version,
        # Which Table 5.4 token vocabulary produced this run's boundary verdicts.
        # `inferred` marks a run computed before the policy was versioned — derivable,
        # but never written back into history.
        "temporal_basis_version": run.scope3_temporal_basis_version,
        "boundary_policy_version": _bpol[0],
        # Which way this filing leans against TODAY's acceptance vocabulary. The frozen
        # verdicts are never restated; this only says whether recomputing would tighten
        # (understating) or loosen (conservative) them.
        "boundary_policy_drift": boundary_policy_drift(db, run),
        "boundary_policy_version_inferred": _bpol[1],
        "categories": out,
        "unassigned": unassigned,
        "totals": {
            "scope3_assigned_kg": round(assigned_kg, 6),
            "scope3_unassigned_kg": unassigned["co2e_kg"],
            "scope3_financed_kg": round(financed_kg, 6),
            # Gross Scope 3 INCLUDES financed emissions (Cat 15). The activity-derived
            # part (assigned + unassigned) is by_scope["3"]; financed is added here.
            # None when Cat 15 is double-declared (activity + financed): summing is
            # refused, so no gross is reported (the run is blocked, B13).
            "scope3_gross_kg": scope3_gross_kg,
            "cat15_double_count_blocked": cat15_double_count,
        },
        "completeness": {
            "by_status": gate.get("by_status"),
            "categories_accounted_for": gate.get("categories_accounted_for"),
            "inventory_coverage_pct": gate.get("inventory_coverage_pct"),
            # What the immateriality threshold was a percentage OF, and its terms.
            # Published so an assurer can re-perform the screen the gate performed.
            "materiality": gate.get("materiality"),
            "blockers": gate.get("blockers", []),
            "warnings": gate.get("warnings", []),
            # Which relevance prior was applied is part of the completeness statement:
            # a screening judged with the sector criterion switched off is a weaker
            # assertion than one judged with it on, and a reader must be able to tell.
            "sector": gate.get("sector"),
            "sector_label": gate.get("sector_label"),
            "sector_dominant_categories": gate.get("sector_dominant_categories"),
            "sector_prior_applied": gate.get("sector_prior_applied"),
        },
    }


def category_tco2e(scope3_ghgp: dict) -> dict:
    """Compact {"<cat>": tco2e, "unassigned": tco2e} for the categories that carry
    emissions — for the renderers that only need the numbers, not the full screen.
    Empty dict for a legacy (non-assessable) run."""
    if not scope3_ghgp or not scope3_ghgp.get("assessable"):
        return {}
    out = {k: v["tco2e"] for k, v in scope3_ghgp["categories"].items()
           if v["tco2e"] or v["line_count"]}
    un = scope3_ghgp.get("unassigned", {})
    if un.get("tco2e"):
        out["unassigned"] = un["tco2e"]
    return out


def disclosed_totals_incl_financed(s: dict, run) -> dict:
    """Scope 3 and the inventory totals AS DISCLOSED by the frameworks whose reporting
    scope INCLUDES Cat 15 financed emissions, in tCO2e rounded to the published 6dp.

    Three renderers publish these under identical field names — ESRS E1 (¶51-52), IFRS S2
    (¶29(a)(vi), ¶B58-B63) and California SB 253 (Health & Safety Code § 38532 requires
    Scope 1/2/3 per the GHG Protocol, so financed emissions are Category 15 and belong in
    Scope 3) — so they compute them ONCE, here. Computing them per-renderer is exactly how
    `total_location_based` came to mean two different things in two payloads for one run.

    ``run.total_co2e`` itself is never changed: it is activity-derived, and financed
    emissions are added for DISCLOSURE only because positions are a live ledger.

    When Cat 15 is declared through BOTH activity-derived lines and a PCAF portfolio, the
    two count the same investee twice, so every combined figure is REFUSED (None) rather
    than double-counted — the same refusal as ``totals.scope3_gross_kg`` above,
    ``summary.total_co2e_incl_financed_kg`` and CDP C6.5. ``scope3_completeness`` blocks
    any such run (B13), so a None here always travels with a blocker, never as a silent
    hole. Callers must therefore gate on that blocker, not on these values.
    """
    blocked = bool(s.get("cat15_double_count_blocked"))
    scope3_kg = {row["scope"]: row["co2e"] for row in s["by_scope"]}.get("3", 0.0)
    financed_t = (run.financed_co2e or 0.0) / 1000.0

    def _disclosed(base_kg) -> Optional[float]:
        return None if blocked else round((base_kg or 0.0) / 1000.0 + financed_t, 6)

    return {
        "financed_evaluated": run.financed_co2e is not None,
        "financed_tco2e": (round(financed_t, 6) if run.financed_co2e is not None else None),
        "financed_as_of": run.financed_as_of,
        "cat15_double_count_blocked": blocked,
        "scope3_excl_financed": round(scope3_kg / 1000.0, 6),
        "scope3": _disclosed(scope3_kg),
        "total_location_based_excl_financed": round((run.total_co2e or 0.0) / 1000.0, 6),
        "total_location_based": _disclosed(run.total_co2e),
        "total_market_based_excl_financed": round((run.total_co2e_market or 0.0) / 1000.0, 6),
        "total_market_based": _disclosed(run.total_co2e_market),
        "note": (
            "Category 15 is declared through BOTH activity-derived lines and a PCAF "
            "portfolio; summing them would count the same investee emissions twice (GHG "
            "Protocol Scope 3 Standard Ch.9), so no Scope 3 or total figure is reported. "
            "See the Cat 15 blocker." if blocked else
            "Scope 3 and the totals INCLUDE Scope 3 Cat 15 financed emissions (PCAF Part A), "
            "frozen to this run; the *_excl_financed figures are the activity-derived "
            "inventory, which run.total_co2e always is."
            if run.financed_co2e is not None else
            "Financed emissions (Scope 3 Cat 15) were not evaluated for this run, so the "
            "disclosed figures equal the activity-derived inventory. If the organisation "
            "holds financed positions, the Cat 15 gate blocks rather than reporting zero."),
    }


def _run_integrity_blockers(db: Session, organisation_id: int, run) -> list:
    """Why the run under the statement cannot be filed: the gates issb_s2_report applies.

    A run that left activities out (PARTIAL), whose activity data moved after it froze
    (STALE), or whose organisational boundary is unresolved or has been edited since is
    not the run a 15-category statement can be disclosed from. This report published all
    three as ready: an unpriced Cat 6 hotel stay at 75% coverage left Cat 6 at the flight
    alone, and nothing in the payload said so.

    These read LIVE state, because staleness and a moved boundary are a comparison with
    it. The statement body above them still reads only what the run froze.
    """
    from .summary import summary
    s = summary(db, organisation_id=organisation_id, run_id=run.id)
    cov = s["coverage"]
    out = []
    if s.get("partial"):
        out.append(f"run is PARTIAL — excluded activities: {s['partial_reasons']}")
    if cov["stale"]:
        out.append(stale_run_blocker(db, run))
    _coverage = coverage_blocker(cov)
    if _coverage:
        out.append(_coverage)
    out.extend(boundary_completeness(db, run).get("blockers", []))
    return out


def scope3_inventory_report(db: Session, organisation_id: int,
                            run_id: Optional[int] = None) -> dict:
    """The disclosure-facing wrapper: the 15-row statement + its gate."""
    from .summary import _resolve_run
    run = _resolve_run(db, organisation_id, run_id)
    if run is None:
        return {"framework": "GHG Protocol Scope 3 (15-category inventory)",
                "disclosure_ready": False,
                "blockers": ["no calculation run exists"]}
    body = scope3_by_ghgp_category(db, run)
    blockers = ((body.get("completeness", {}) or {}).get("blockers", [])
                if body.get("assessable") else scope3_completeness(db, run)["blockers"])
    # THIS REPORT PUBLISHES THE SCOPE SPLIT, which is easy to miss because nobody reads
    # a Scope 3 report as doing so: `completeness.materiality.terms` carries
    # scope1_tco2e and scope2_location_tco2e (services/ghgp.materiality_denominator).
    # An activity category outside SCOPE_RULES defaults the whole inventory to Scope 3
    # and freezes `assumed_scope3`, so both terms read 0.0 BY GUESS while a refrigerant
    # leak (really Scope 1) and purchased steam (really Scope 2) are reported inside the
    # Scope 3 rows being measured — and each affected category's materiality is then
    # tested over emissions that are not its own.
    #
    # Note what is NOT claimed: the denominator TOTAL is not thereby understated. The
    # misclassified emissions stay inside it, moving between its terms — measured on the
    # matched fixtures, scope1+scope2 0.0 -> 33.096+10.0 while the Scope 3 categories go
    # 43.096 -> 0.001, the same emissions either way. The defect is the published split
    # and the per-category attribution, not the sum.
    #
    # This is the same defect the SBTi 5% significance test carried, one framework over,
    # and it is why this gate belongs on every renderer that publishes a scope figure
    # rather than on the ones a person thought of: nobody reads a SCOPE 3 report as
    # publishing a Scope 1/2 split. tests/test_ready_implies_derivable.py found it by
    # reading the payload instead.
    #
    # `list(...)` is load-bearing: `blockers` is the SAME object as
    # `body["completeness"]["blockers"]`, which is published inside this payload.
    # Extending it in place would file the scope blocker as a Scope 3 COMPLETENESS
    # finding, which it is not — the inventory's completeness is a separate fact from
    # whether the denominator it is measured against was guessed.
    blockers = list(blockers)
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))
    blockers.extend(_run_integrity_blockers(db, organisation_id, run))
    return {
        "framework": "GHG Protocol Scope 3 (15-category inventory)",
        "disclosure_ready": bool(body.get("assessable")) and not blockers,
        "blockers": blockers,
        "run": {"id": run.id, "created_at": run.created_at,
                "reporting_period_id": run.reporting_period_id},
        "scope3": body,
        "note": "All 15 GHG Protocol categories must be screened and either quantified "
                "or excluded with a justification. 'undeclared' and 'not_measured' both "
                "block: a category you never looked at, and a known data gap, can never "
                "be disclosed as zero.",
    }

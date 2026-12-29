"""CSRD ESRS E1 (Climate change) disclosure renderer — quantitative datapoints.

Renders one immutable CalculationRun into the E1 datapoints this platform can
substantiate:
  * E1-6 — gross Scope 1, 2 (dual: location- AND market-based), 3 and total
    GHG emissions (tCO2e), biogenic CO2 reported separately, and GHG intensity
    per net revenue.
  * E1-5 — energy consumption (MWh) by carrier, with the contractually-covered
    (REC/PPA) electricity split derived from the run's volume-matched
    market-instrument allocations.
  * E1-7 — removals and credits: stated explicitly as none recorded (the
    platform has no removals ledger yet), never silently omitted.

Disclosure requirements the platform does NOT produce (narrative/target
modules: E1-1 transition plan, E1-2/3 policies and actions, E1-4 targets,
E1-8 internal carbon pricing, E1-9 financial effects) are listed under
``not_covered`` — an honest scope statement, not an implied completeness.

Same fail-closed doctrine as the SECR/SB253 renderers: pre-submission gates
explain exactly why a payload is not disclosure-ready.
"""
import json
import math
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun, EmissionLineItem
from ..services.comparability import denominator_period_comparable, period_scope_gate
from .comparative import prior_period_comparative
from .summary import summary, run_factor_sources
from ..services.biogenic import run_pool as biogenic_pool
from .dq_crosswalk import methodology_sentence
from .scope3 import disclosed_totals_incl_financed
from .secr import _energy_kwh
from ..services.ghgp import scope3_completeness
from ..services.boundary import boundary_completeness
from ..services.method_shares import primary_share_shown
from ..services.run_coverage import coverage_blocker, coverage_shown
from ..services.calc import scope_declaration_completeness
from ..services.removals import removals_completeness
from ..services.residual_mix import scope2_residual_mix_completeness
from ..services.instruments import over_declaration_gate
from ..services.run_integrity import stale_run_blocker
from ..services.frozen import parse_detail
from ..services.finite import ratio as _ratio

NOT_COVERED = [
    "E1-1 transition plan for climate change mitigation",
    "E1-2 policies related to climate change",
    "E1-3 actions and resources",
    "E1-4 targets related to climate change",
    "E1-8 internal carbon pricing",
    "E1-9 anticipated financial effects",
]


def _e1_7(db: Session, run: CalculationRun, as_of: Optional[str] = None) -> dict:
    """E1-7 removals & carbon credits, from the retired-credit register: the credits the
    ISO 14068 claim over this run counts (`neutrality.claim_credits`), so the two never
    disagree over one ledger (was hardcoded 'none' before the credits module existed).

    The credits ledger is live, so an ``as_of`` cutoff (retirement_date <= as_of)
    makes a filed disclosure reproducible — re-pulling the same run + as_of
    returns the same figures even after later retirements. Stamped in output.

    Both are compared as UTC instants (services/dates.py), never as text. A date alone
    is midnight UTC at its start, so a credit retired later that day is not counted. A
    credit whose retirement time cannot be read cannot be placed against the cutoff: it
    is not counted, and it is named.
    """
    from ..services.dates import require_instant
    from ..services.neutrality import claim_credits
    if as_of is not None:
        as_of = require_instant(as_of, "credits_as_of").isoformat()
    unplaced = []
    applied = claim_credits(db, run.organisation_id, run, as_of=as_of, unplaced=unplaced)
    removals = sum(c.quantity_tco2e for c in applied if c.credit_type == "removal")
    credits = sum(c.quantity_tco2e for c in applied)

    # E1-7 ¶56-59 mandates THREE distinct pools: gross emissions != INVENTORY removals
    # (the org's own within-boundary sequestration) != PURCHASED credits (market
    # instruments). Inventory removals come from the frozen removals pool.
    from ..models import RunRemovalLine
    rlines = db.query(RunRemovalLine).filter(RunRemovalLine.run_id == run.id).all()
    own = sum(l.co2e for l in rlines if l.scope == "1" and l.record_kind == "removal") / 1000.0
    vc = sum(l.co2e for l in rlines if l.scope == "3" and l.record_kind == "removal") / 1000.0
    reversals = (run.removals_reversed_co2e or 0.0) / 1000.0
    by_cat = {}
    for l in rlines:
        if l.record_kind == "removal":
            by_cat[l.removal_category] = by_cat.get(l.removal_category, 0.0) + l.co2e / 1000.0
    inventory_removals = ({
        "own_operations_tco2e": round(own, 6),
        "value_chain_tco2e": round(vc, 6),
        "reversals_tco2e": round(reversals, 6),
        "net_removals_tco2e": round(own + vc - reversals, 6),
        "by_category_tco2e": {k: round(v, 6) for k, v in by_cat.items()},
        "as_of": run.removals_as_of,
        "note": "Own within-boundary removals (GHG Protocol Land Sector & Removals). "
                "Reported SEPARATELY — NOT counted toward gross emissions or gross-"
                "reduction targets (E1-7 ¶56-57).",
    } if run.total_removals_co2e is not None else {"evaluated": False})
    return {
        # NEW: inventory removals — the org's own sequestration, distinct from credits.
        "inventory_removals": inventory_removals,
        # Purchased/retired carbon credits (market instruments), distinct from the above.
        "purchased_credits": {
            "removals_retired_tco2e": round(removals, 6),
            "credits_retired_total_tco2e": round(credits, 6),
            "credit_count": len(applied),
            "as_of": as_of,
            "retirement_date_unreadable_credit_ids": unplaced,
            "note": "PURCHASED credits retired for this run's claim period (ISO 14068): "
                    "against any run of the same reporting period, or this run if it is "
                    "unscoped. A removal-type credit is a market instrument, distinct from "
                    "an inventory removal above.",
        },
        # Back-compat keys (purchased credits), retained so existing consumers don't break.
        "removals_retired_tco2e": round(removals, 6),
        "credits_retired_total_tco2e": round(credits, 6),
        "credit_count": len(applied),
        "as_of": as_of,
        "note": ("Three separate pools: gross emissions, inventory removals, purchased "
                 "credits — none netted into the gross total (E1-7 ¶56-59)."),
    }


def _renewable_contractual_mwh(db: Session, run: CalculationRun) -> dict:
    """MWh covered by renewable contractual instruments (REC/PPA) in this run,
    read from the FROZEN market-line allocations, on BOTH bases.

    The instrument pool is consumed in GROSS kWh by design — a REC covers physical MWh,
    not your equity share of them (services/calc.py) — so ``gross_mwh`` is the instrument
    volume. But ESRS E1-5 follows the CONSOLIDATION scope, and the ``total_mwh`` beside
    this figure is entity-share weighted: a gross numerator over a consolidated
    denominator is a renewable share on two different boundaries, which for a 40%-held
    entity reads as 2.5x the covered share and can exceed 100%. ``consolidated_mwh``
    applies the SAME frozen share_factor the energy total uses.
    """
    rows = db.query(EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run.id, EmissionLineItem.method == "market").all()
    gross_kwh = cons_kwh = 0.0
    lines_without_share = 0
    for (details,) in rows:
        d = parse_detail(details)
        share = (d.get("consolidation") or {}).get("share_factor")
        covered = sum(alloc.get("kwh_covered", 0.0) or 0.0
                      for alloc in d.get("allocations", [])
                      if alloc.get("instrument_type") in ("rec", "ppa"))
        if not covered:
            continue
        if share is None:
            # A run frozen before the boundary dimension existed. 1.0 is what
            # _energy_kwh assumes for the same rows, so the two stay on one basis.
            lines_without_share += 1
            share = 1.0
        gross_kwh += covered
        cons_kwh += covered * share
    return {"gross_mwh": gross_kwh / 1000.0, "consolidated_mwh": cons_kwh / 1000.0,
            "lines_without_share": lines_without_share}


def _e1_comparative_figures(db: Session, run: CalculationRun) -> dict:
    """The E1-6 figures that carry a comparative, for ONE run.

    Applied by `prior_period_comparative` to both runs, so each figure is only ever
    compared with itself — and via the same `summary()` /
    `disclosed_totals_incl_financed` path the disclosure's own figures come from.

    `disclosed["scope3"]` and the disclosed totals are None when the Cat-15
    double-count refusal fired. That None is carried through, never substituted: a
    change computed against a zero would publish a figure the report declines to state
    as a movement.
    """
    s = summary(db, organisation_id=run.organisation_id, run_id=run.id)
    by_scope = {row["scope"]: row["co2e"] for row in s["by_scope"]}
    disclosed = disclosed_totals_incl_financed(s, run)
    return {
        "scope1_tco2e": round(by_scope.get("1", 0.0) / 1000.0, 6),
        "scope2_location_based_tco2e": round(s["scope2"]["location_based"] / 1000.0, 6),
        "scope2_market_based_tco2e": round(s["scope2"]["market_based"] / 1000.0, 6),
        "scope3_tco2e": disclosed["scope3"],
        "total_location_based_tco2e": disclosed["total_location_based"],
        "total_market_based_tco2e": disclosed["total_market_based"],
        # None when not determined: the comparative then reports no movement for it.
        "biogenic_co2_separate_tco2e": biogenic_pool(db, run).tco2,
    }


def esrs_e1_report(db: Session, organisation_id: int, run_id: Optional[int] = None,
                   net_revenue_millions: Optional[float] = None,
                   revenue_period_days: Optional[int] = None,
                   revenue_currency: str = "EUR",
                   credits_as_of: Optional[str] = None,
                   comparative_run_id: Optional[int] = None) -> dict:
    """ESRS E1 quantitative disclosure payload for one run.

    ``comparative_run_id`` names the run holding the PRIOR period's figures. ESRS 1 ¶78
    requires comparatives for every quantitative E1-6 datapoint, so the block is always
    present and distinguishes a legitimate first-year filing from an omitted comparative
    from a pair the shared gates refused.
    """
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {"framework": "CSRD ESRS E1", "disclosure_ready": False,
                "blockers": ["no calculation run exists — upload activities and run a calculation"]}
    run = db.get(CalculationRun, run_info["id"])

    by_scope = {row["scope"]: row["co2e"] for row in s["by_scope"]}
    scope1_kg = by_scope.get("1", 0.0)
    scope2_loc_kg = s["scope2"]["location_based"]
    scope2_mkt_kg = s["scope2"]["market_based"]

    blockers = []
    cov = s["coverage"]
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — excluded activities: {s['partial_reasons']}")
    if cov["stale"]:
        blockers.append(stale_run_blocker(db, run))
    _coverage = coverage_blocker(cov)
    if _coverage:
        blockers.append(_coverage)
    if (not net_revenue_millions or not math.isfinite(net_revenue_millions)
            or net_revenue_millions <= 0):
        blockers.append("net_revenue_millions required: E1-6 mandates GHG intensity "
                        "per net revenue")
    else:
        # E1-6 divides a period-scoped total by revenue, which is a PER-PERIOD figure.
        # Annual revenue over a quarter's emissions is an intensity 4x too low, and both
        # inputs are individually right — nothing downstream can catch it.
        _dp = denominator_period_comparable(db, run, revenue_period_days,
                                            ratio_name="E1-6 GHG intensity",
                                            period_input="revenue_period_days",
                                            denominator_input="net_revenue_millions")
        if _dp:
            blockers.append(_dp)
    # ESRS AR 46(i): Scope 3 must be screened across all 15 GHG Protocol categories,
    # each quantified or excluded with a justification. An UNDECLARED or NOT-MEASURED
    # category, or a Scope 3 line with no category, blocks the disclosure — this is
    # what stops "3 of 15 categories" reading as a complete inventory.
    s3gate = scope3_completeness(db, run)
    blockers.extend(s3gate.get("blockers", []))
    blockers.extend(scope2_residual_mix_completeness(db, run).get("blockers", []))
    # Declared contractual VOLUME, beside the residual-mix treatment: one gate
    # answers how uncovered load was priced, the other whether the covered load
    # was ever consumed. A market-based figure needs both to be publishable.
    blockers.extend(over_declaration_gate(db, run).get("blockers", []))
    # GHG Protocol Ch.3: the consolidation boundary determines what share of each
    # entity is in these figures — an unresolved boundary cannot be disclosed.
    blockers.extend(boundary_completeness(db, run).get("blockers", []))
    # E1-6 mandates gross Scope 1, 2 and 3 separately plus total GHG intensity per
    # net revenue. The intensity numerator is the scope total, so an assumed scope
    # moves both the mandated split and the ratio ESRS requires beside it.
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))
    # GHG Protocol Land Sector & Removals: an unresolved/unpermanent removal blocks.
    blockers.extend(removals_completeness(db, run).get("blockers", []))
    # ESRS E1 reports a FINANCIAL YEAR. An unscoped run spans the whole uploaded
    # history: on a two-year upload the headline came out at exactly 2.0x the true
    # year-two figure. The Scope 3 gate already refused such a run, but in a sentence
    # about undeclared categories — which does not tell a preparer their total covers
    # two years.
    blockers.extend(period_scope_gate(
        db, run, framework="CSRD ESRS E1",
        requirement="the E1-6 gross emissions and the intensity per net revenue"))

    # ESRS 1 ¶78 comparatives, through the ONE shared comparative builder — which asks
    # services.comparability.cross_run_gates the single question and surfaces every answer.
    _comp = prior_period_comparative(
        db, organisation_id, run, comparative_run_id,
        extract=_e1_comparative_figures,
        clause="ESRS E1-6 comparative",
        quantity="the year-on-year change",
        measures="a real change in emissions",
        # The two figures a Scope 2 pricing change moves; a refusal on that ground alone
        # withholds these and differences the rest (comparative.py).
        market_figures=("scope2_market_based_tco2e", "total_market_based_tco2e"))
    comparative = _comp["comparative"]
    blockers.extend(_comp["blockers"])

    # E1-5: ESRS reports energy in MWh, bounded to own operations (Scope 1/2
    # line items) — unlike SECR's deliberately scope-agnostic UK energy figure.
    # ESRS E1-5's scope follows the consolidation scope, so energy must be on the
    # SAME basis as the E1-6 emissions beside it — otherwise the payload implies
    # a wrong intensity (gross kWh over consolidated tCO2e).
    energy_kwh = _energy_kwh(db, run, scopes=("1", "2"), consolidated=True)
    # E1-5 is its own datapoint, so it carries its own refusal: the MWh figure is the sum
    # of the line items the Scope 1/2 filter matched, and on a run whose scope was guessed
    # it matched none — 0.0 MWh that E1-5 published with no way to tell it from a measured
    # zero. Same verdict object the GRI 302 and EcoVadis energy KPIs read.
    blockers.extend(energy_kwh["blockers"])
    renew = _renewable_contractual_mwh(db, run)
    total_mwh = energy_kwh["total_kwh"] / 1000.0
    electricity_mwh = energy_kwh["electricity"] / 1000.0
    # Weighted onto the SAME (consolidation) basis as total_mwh and the E1-6 emissions —
    # the gross instrument volume is disclosed beside it, labelled, never as the share.
    renewable_mwh = renew["consolidated_mwh"]
    renewable_share = (round(100.0 * renewable_mwh / electricity_mwh, 2)
                       if electricity_mwh > 0 else None)
    energy = {
        "total_mwh": round(total_mwh, 6),
        "by_carrier_mwh": {c: round(energy_kwh[c] / 1000.0, 6)
                           for c in ("electricity", "gas", "diesel")},
        "electricity_renewable_contractual_mwh": round(renewable_mwh, 6),
        # The physical instrument volume (a REC covers gross MWh). NOT the numerator of
        # the share — dividing it by the consolidated electricity above mixes boundaries.
        "electricity_renewable_contractual_gross_mwh": round(renew["gross_mwh"], 6),
        "electricity_renewable_share_pct": renewable_share,
        # E1-5 had no completeness field at all, so a 0.0 MWh total the engine could not
        # measure was indistinguishable from an entity that consumed no own-operations
        # energy. One shared verdict with the GRI 302 and EcoVadis energy KPIs: None means
        # cannot_determine, never True over an empty measurement.
        "complete": energy_kwh["complete"],
        "determinable": energy_kwh["determinable"],
        "carriers_omitted": energy_kwh.get("carriers_omitted"),
        # Why `complete` is null when it is: the lines whose category is unclassified.
        "carriers_unclassified": energy_kwh.get("carriers_unclassified"),
        "basis": "entity-share weighted (GHG Protocol Ch.3), the same basis as total_mwh "
                 "and the E1-6 emissions — so the renewable share reconciles",
        "renewable_lines_without_frozen_share": renew["lines_without_share"],
        "note": ("Scope 1/2 own-operations energy only. Renewable split covers "
                 "contractual instruments (REC/PPA) from the run's volume-matched "
                 "allocations; supplier fuel-mix data beyond instruments is not yet "
                 "captured. The instrument pool is consumed in GROSS kWh, so the covered "
                 "volume is weighted by each line's frozen entity share before it is "
                 "reported against the consolidated electricity total. "
                 + " ".join(energy_kwh["notes"])),
    }

    # E1-6 Scope 3 by the 15 GHG Protocol categories (ESRS ¶51 / AR 46), from the
    # run's frozen lineage. The value-chain completeness statement (AR 46(i)) lives
    # in scope3_screening below.
    s3inv = s.get("scope3_ghgp") or {}
    scope3_ghgp_categories = {
        k: {"name": v["name"], "tco2e": v["tco2e"], "declared_status": v["declared_status"],
            "primary_data_pct": v["primary_data_pct"],
            "method_description": v["method_description"]}
        for k, v in (s3inv.get("categories") or {}).items()
    } if s3inv.get("assessable") else None

    # ESRS ¶51-52: gross Scope 3 includes every significant category — for a
    # financial institution, Cat 15 (financed emissions) always is. The DISCLOSED
    # totals therefore add financed emissions; run.total_co2e (activity-derived) is
    # never changed. Both figures are emitted and reconciled. Shared with IFRS S2 and
    # SB 253, which publish the same quantities under the same field names — and which
    # carries the Cat-15 double-count refusal this renderer was missing.
    disclosed = disclosed_totals_incl_financed(s, run)
    financed_tco2e = disclosed["financed_tco2e"] or 0.0
    total_loc_disclosed = disclosed["total_location_based"]
    total_mkt_disclosed = disclosed["total_market_based"]

    intensity = None
    if net_revenue_millions and math.isfinite(net_revenue_millions) and net_revenue_millions > 0:
        # ¶52's total and E1-6 intensity must agree inside one payload -> intensity
        # is off the DISCLOSED total (financed included). A refused total (Cat 15
        # double-declared) has no intensity either: dividing a number the payload
        # declines to state would smuggle it back in.
        intensity = {
            "tco2e_total_location_per_million_revenue":
                (None if total_loc_disclosed is None
                 else round(_ratio(total_loc_disclosed, net_revenue_millions,
                                   "net_revenue_millions"), 6)),
            "tco2e_total_market_per_million_revenue":
                (None if total_mkt_disclosed is None
                 else round(_ratio(total_mkt_disclosed, net_revenue_millions,
                                   "net_revenue_millions"), 6)),
            "net_revenue_millions": net_revenue_millions,
            "revenue_currency": revenue_currency,
            "numerator_basis": ("refused — " + disclosed["note"]
                                if total_loc_disclosed is None else
                                "disclosed total (Scope 1+2 location+3, incl. Cat 15 financed)"),
        }

    # Frozen lineage — never via the live activity->factor mapping.
    ef_sources = run_factor_sources(db, run)
    dq = s.get("data_quality") or {}
    methodology = (
        f"GHG figures prepared per the GHG Protocol Corporate Standard as referenced "
        f"by ESRS E1 (AR {run.gwp_set} GWP-100, applied per gas at calculation time "
        f"where per-gas factors exist). Emission factors: "
        f"{', '.join(ef_sources) or 'none'}. "
        f"Scope 2 dual-reported (location- and market-based, volume-matched "
        f"instruments). Biogenic CO2 reported separately, never netted. Immutable "
        f"calculation run #{run.id} of {run.created_at}. Coverage "
        f"{coverage_shown(cov, '{pct}% ({basis})')}; emissions-weighted "
        f"data-quality score "
        f"{dq.get('emissions_weighted_score') if dq.get('has_data') else 'n/a'} "
        f"(1 best..5 worst); primary-data share "
        f"{primary_share_shown(s['method_split'])}."
    ) + methodology_sentence(dq)

    _biogenic = biogenic_pool(db, run)   # None + reason if not determined
    return {
        "framework": "CSRD ESRS E1",
        "disclosure_ready": not blockers,
        "blockers": blockers,
        # E1-6 mandates gross emissions BY SCOPE, so an assumed scope is a caveat on a
        # DISCLOSED figure, not an internal detail. None when nothing was assumed.
        "scope_assumptions": s.get("scope_assumptions"),
        "run": run_info,
        "reporting_period_id": run.reporting_period_id,
        # ESRS 1 ¶78: every quantitative E1-6 datapoint carries the prior period's
        # figure. ALWAYS present: `status` is "computed" or "cannot_determine", and
        # `reason_code` keeps a first-year filing, an omitted comparative and a refused
        # pair as three distinguishable facts rather than one blank.
        "e1_6_comparative": comparative,
        "e1_6_gross_ghg_emissions_tco2e": {
            "scope1": round(scope1_kg / 1000.0, 6),
            "scope2_location_based": round(scope2_loc_kg / 1000.0, 6),
            "scope2_market_based": round(scope2_mkt_kg / 1000.0, 6),
            "scope3_excl_financed": disclosed["scope3_excl_financed"],
            # gross, incl. Cat 15 financed. None when Cat 15 is double-declared: the
            # sum is refused, not published (B13 blocks the run).
            "scope3": disclosed["scope3"],
            "scope3_ghgp_categories": scope3_ghgp_categories,
            "total_location_based_excl_financed":
                disclosed["total_location_based_excl_financed"],
            "total_market_based_excl_financed":
                disclosed["total_market_based_excl_financed"],
            "total_location_based": total_loc_disclosed,
            "total_market_based": total_mkt_disclosed,
            "biogenic_co2_separate": _biogenic.tco2,
            **_biogenic.reason_entry("biogenic_co2_separate_reason"),
            # E1-7 ¶56-57: removals reported separately, NOT deducted from gross or
            # gross-reduction targets — the net line is additional information only.
            "inventory_removals_tco2e": (round(run.total_removals_co2e / 1000.0, 6)
                                         if run.total_removals_co2e is not None else None),
            "net_of_removals_tco2e": (
                round((run.total_co2e - (run.total_removals_co2e - (run.removals_reversed_co2e or 0.0)))
                      / 1000.0, 6) if run.total_removals_co2e is not None else None),
            "financed_emissions": ({
                # False when the Cat-15 double-count refusal fired: the disclosed
                # totals above are then None, so claiming inclusion would be false.
                "included_in_total": not disclosed["cat15_double_count_blocked"],
                "double_count_blocked": disclosed["cat15_double_count_blocked"],
                "tco2e": round(financed_tco2e, 6),
                "as_of": run.financed_as_of,
                "note": "PCAF Part A (Dec 2022), frozen to immutable run #%d. NOT part of "
                        "run.total_co2e (which is activity-derived; positions are a live "
                        "ledger). Re-pull the run to reproduce. " % run.id
                        + disclosed["note"],
            } if run.financed_co2e is not None else {"included_in_total": False}),
            "ghg_intensity": intensity,
        },
        # AR 46(i): the value-chain completeness statement — which categories are
        # included vs excluded, and why. The 15-row detail is at /reports/scope3_inventory.
        "e1_6_scope3_screening": ({
            "standard": s3inv.get("standard_version"),
            "included": s3inv["completeness"]["by_status"]["included"],
            "not_applicable": s3inv["completeness"]["by_status"]["not_applicable"],
            "not_material": s3inv["completeness"]["by_status"]["not_material"],
            "not_measured": s3inv["completeness"]["by_status"]["not_measured"],
            "undeclared": s3inv["completeness"]["by_status"]["undeclared"],
            "inventory_coverage_pct": s3inv["completeness"]["inventory_coverage_pct"],
            "warnings": s3inv["completeness"]["warnings"],
        } if s3inv.get("assessable") else {
            "assessable": False,
            "note": "run predates the 15-category dimension — recompute"}),
        "e1_5_energy_consumption": energy,
        "e1_7_removals_and_credits": _e1_7(db, run, as_of=credits_as_of),
        "not_covered": NOT_COVERED,
        "method_split": s["method_split"],
        "data_quality": dq,
        "methodology_statement": methodology,
        "coverage": cov,
        "exclusions": s["exclusions"],
    }

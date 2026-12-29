"""Remaining compliance renderers on the shared inventory substrate:
EU Taxonomy alignment (KPIs), EU/UK ETS MRV, and UK ESOS energy.

All fail-closed and org-scoped; ETS/ESOS read a run's frozen figures, Taxonomy
reads the org's declared economic activities.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import TaxonomyActivity, CalculationRun
from ..services.boundary import boundary_completeness
from ..services.calc import scope_declaration_completeness
from ..services.comparability import period_scope_gate
from ..services.ets_operator import direct_emissions
from ..services.remedy_steps import another_category
from ..services.run_integrity import boundary_gate, recompute_remedy, stale_run_blocker
from .summary import summary
from .secr import _energy_kwh
from ..services.energy_carriers import COUNTED_CARRIERS
from ..services.run_electricity import ElectricityRead


def taxonomy_report(db: Session, organisation_id: int, reporting_year: int) -> dict:
    acts = db.query(TaxonomyActivity).filter(
        TaxonomyActivity.organisation_id == organisation_id,
        TaxonomyActivity.reporting_year == reporting_year).all()

    def kpi(attr, name):
        total = sum(getattr(a, attr) for a in acts)
        eligible = sum(getattr(a, attr) for a in acts if a.eligible)
        aligned = sum(getattr(a, attr) for a in acts
                      if a.eligible and a.substantial_contribution
                      and a.dnsh_pass and a.minimum_safeguards_pass)
        amounts = {"total": round(total, 2), "eligible": round(eligible, 2),
                   "aligned": round(aligned, 2)}
        if not total:
            # A share of nothing, not 0%: an organisation with no CapEx recorded was told
            # that none of its CapEx is aligned. Until POST /taxonomy/activities required
            # the three amounts, one never given was stored as 0 like a stated one, and
            # nothing tells such a row from another, so the reason says what a 0 may be.
            return {**amounts, "eligible_pct": None, "aligned_pct": None,
                    "pct_reason": f"the {name} recorded for {reporting_year} totals 0, so "
                                  f"there is nothing to take a share of; a 0 stored before "
                                  f"an activity had to state its {name} may stand for an "
                                  f"amount nobody gave"}
        return {**amounts, "eligible_pct": round(100.0 * eligible / total, 2),
                "aligned_pct": round(100.0 * aligned / total, 2)}

    blockers = []
    if not acts:
        blockers.append(f"no economic activities recorded for {reporting_year}")

    return {
        "framework": "EU Taxonomy",
        "reporting_year": reporting_year,
        "disclosure_ready": not blockers,
        "blockers": blockers,
        "activities": len(acts),
        "turnover": kpi("turnover", "turnover"),
        "capex": kpi("capex", "CapEx"),
        "opex": kpi("opex", "OpEx"),
        "note": "Alignment = eligible AND substantial contribution AND DNSH AND "
                "minimum safeguards. KPIs as % of turnover/CapEx/OpEx.",
    }


def ets_mrv_report(db: Session, organisation_id: int, scheme: str,
                   run_id: Optional[int] = None, verified: bool = False) -> dict:
    """EU/UK ETS Monitoring, Reporting & Verification — annual Scope 1 (direct) emissions
    from the run, on the operator's basis whatever approach the run was consolidated under
    (services/ets_operator.py), which is what an ETS installation surrenders against."""
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {"framework": f"{scheme} MRV", "report_ready": False,
                "blockers": ["no calculation run exists"]}
    run = db.get(CalculationRun, run_info["id"])
    scope1 = next((r["co2e"] for r in s["by_scope"] if r["scope"] == "1"), 0.0)

    blockers = []
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — {s['partial_reasons']}")
    if s["coverage"]["stale"]:
        blockers.append(stale_run_blocker(db, run))
    # Whose installation it is comes from the boundary the run froze, so one edited since is
    # refused: a plant sold, and corrected as sold, stayed in the figure, ready. The boundary
    # findings beside this one (a reason for the approach, the S2 disaggregation, the Scope 3
    # home of what was excluded) are the inventory's to answer: no allowance is surrendered
    # over them.
    if (_edited := boundary_gate(db, run, label="reporting",
                                 quantity="the direct emissions of the period")):
        blockers.append(_edited)
    direct = direct_emissions(db, run, scheme=scheme, scope1_kg=scope1)
    blockers.extend(direct.pop("blockers"))
    if not verified:
        blockers.append("ETS requires accredited third-party verification — set "
                        "verified=true once an accredited verifier has issued an opinion")
    # The MRR reports one calendar year, and this is the figure an installation surrenders
    # allowances against for it. An unscoped run covers the whole uploaded history: on a
    # two-year upload this published 2.0x the year's direct emissions, ready and with no
    # blocker, while SECR and ESRS E1 refused the very same run.
    blockers.extend(period_scope_gate(
        db, run, framework=f"{scheme} MRV",
        requirement="the annual direct (Scope 1) emissions an installation surrenders "
                    "allowances against"))
    # Reportable ETS emissions are DIRECT (Scope 1) under the MRR — the figure an
    # installation surrenders allowances against. An unrecognised category defaults to
    # Scope 3, i.e. assumed OUT of that figure, so the assumption understates the
    # surrender obligation. scope_assumptions below has always said so in prose while
    # report_ready stayed True; a verified 0.0 direct total now refuses instead.
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))

    return {
        "framework": f"{scheme} MRV",
        "report_ready": not blockers,
        "blockers": blockers,
        "run": run_info,
        # An unrecognised category defaults to Scope 3, so a fugitive or process source
        # whose category this build does not know is assumed OUT of the direct figure an
        # installation surrenders allowances against — an UNDERSTATEMENT, and the one
        # caveat this report cannot afford to drop. None when nothing was assumed.
        "scope_assumptions": s.get("scope_assumptions"),
        # Scope 1 = ETS direct, with its basis and working. None where it is not known.
        **direct,
        "verified": verified,
        "note": "Reportable emissions are direct (Scope 1) under the MRR/AVR; "
                "verification is mandatory before surrendering allowances.",
    }


def esos_report(db: Session, organisation_id: int, run_id: Optional[int] = None) -> dict:
    """UK ESOS — total energy consumption (kWh) and significant-use split, from
    the run's energy-carrier activities."""
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {"framework": "UK ESOS", "report_ready": False,
                "blockers": ["no calculation run exists"]}
    run = db.get(CalculationRun, run_info["id"])
    # ESOS audits significant energy USE (gross physical energy at operated sites),
    # but its emissions context is consolidated — gate on the boundary.
    electricity = ElectricityRead(db, run)
    energy = _energy_kwh(db, run, electricity=electricity)
    total_kwh = energy["total_kwh"]
    by_carrier = {c: energy[c] for c in COUNTED_CARRIERS}
    # The share denominator is the REPORTED carriers, not all energy the org consumed.
    # Where carriers are omitted those two differ, and calling the result a share of
    # "total energy" would overstate every carrier by the same factor.
    omitted = energy.get("carriers_omitted") or {}
    unclassified = energy.get("carriers_unclassified") or {}
    significant = ({c: round(100.0 * v / total_kwh, 1) for c, v in by_carrier.items()}
                   if total_kwh else {})

    # ESOS was the one renderer with no completeness gate at all — an incomplete or
    # stale inventory would still emit a "ready" energy figure. Same doctrine as
    # SECR/SB253/ETS: fail closed.
    blockers = []
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — {s['partial_reasons']}")
    if s["coverage"]["stale"]:
        blockers.append(stale_run_blocker(db, run))
    if total_kwh <= 0:
        blockers.append("no energy-carrier activity in this run")
    # ESOS assesses the total energy consumed over a 12-month reference period; an
    # unscoped run's kWh is the whole uploaded history (2.0x on a two-year upload).
    blockers.extend(period_scope_gate(db, run, framework="UK ESOS",
                                      requirement="the total energy consumption"))
    blockers.extend(boundary_completeness(db, run).get("blockers", []))
    # _energy_kwh MEASURES which energy-denominated carriers it could not include, and
    # this renderer used to discard that and publish "total energy consumption" anyway —
    # over a denominator the engine itself knew was short. ESOS Regulation 4 is an audit
    # of TOTAL energy consumption, so an inventory known to be incomplete is not a
    # smaller total, it is not the total. Fail closed, and name the carriers.
    # This payload publishes no emissions, so the refusal says what the build cannot do
    # rather than pointing at figures beside it; and it prints no remedy no route takes
    # (activities carry no energy field to "state their energy" in).
    # An older run's Scope 2 lines are left out for another reason, with a remedy here.
    recount = set(electricity.unrecorded.values()) & set(omitted)
    if recount:
        blockers.append(f"{', '.join(sorted(recount))} carry energy that is not in this kWh "
                        f"total: {electricity.unrecorded_reason()}.")
    if set(omitted) - recount:
        blockers.append(
            f"{', '.join(sorted(set(omitted) - recount))} carry energy that is not in this "
            f"kWh total: "
            f"this build converts only electricity, gas and diesel to kWh, and only from "
            f"units it can convert, and holds no calorific value for anything else. ESOS "
            f"assesses TOTAL energy consumption, so a total measured as incomplete cannot "
            f"be published as one; the energy of these lines has to be established "
            f"outside this platform.")
    # No route edits an activity's category, and DELETE only redacts an activity a run has
    # frozen (every activity this report can see). The way out is the correction of any
    # wrong row: void it, and upload it again under a category this build reads.
    if unclassified:
        blockers.append(
            f"{', '.join(sorted(unclassified))} are recorded as a mass or volume under a "
            f"category this build does not classify, so whether they carry energy this "
            f"total leaves out cannot be determined, and ESOS assesses TOTAL energy "
            f"consumption. This build reads that from an activity's category, which is not "
            f"edited in place. "
            + recompute_remedy(
                db, run, select="run_id",
                first=lambda: another_category(db, run, unclassified),
                clears=lambda r: not _energy_kwh(db, r).get("carriers_unclassified"))
            + f". An activity is classified when it is recorded under refrigerant, fugitive, "
            f"process, waste, water or spend (no energy) or under its own fuel's category.")

    return {
        "framework": "UK ESOS",
        "report_ready": not blockers,
        "blockers": blockers,
        "run": run_info,
        "total_energy_kwh": round(total_kwh, 3),
        "by_carrier_kwh": {c: round(v, 3) for c, v in by_carrier.items()},
        # Named for the denominator it actually uses.
        "share_of_reported_carriers_pct": significant,
        "carriers_reported": energy.get("carriers_reported"),
        "carriers_omitted": sorted(omitted) if omitted else [],
        # Lines that may or may not carry energy: the total is not the total while any
        # remain, but they are not asserted to be fuels either.
        "carriers_unclassified": sorted(unclassified) if unclassified else [],
        "energy_basis": energy.get("basis"),
        "energy_notes": energy.get("notes") or [],
        "note": "Energy consumption across the carriers this run reports. ESOS audits "
                "significant energy use and identifies efficiency measures. Shares are "
                "over `total_energy_kwh` — which equals total consumption only when "
                "`carriers_omitted` and `carriers_unclassified` are empty.",
    }

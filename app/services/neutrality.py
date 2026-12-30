"""ISO 14068-1 carbon-neutrality accounting over the credits register.

Only RETIRED credits count toward neutrality, and only those retired for the claim's
period: against this run, another run of the same reporting period, or a run of a frozen
period this one restates (`claim_credits`).
The residual after retirement decides ARITHMETIC neutrality. Whether that arithmetic can
carry a CLAIM is a separate question, answered in `blockers`, because each of these was
once answered "yes" by default:

  * the inventory — the run must be complete, non-empty and current against the data it
    covers (services.run_integrity), and consolidated under the boundary declared now. A
    run missing a line, a run that measured nothing, a run superseded by a late bill and a
    run that counted 40% of a venture owned at 90% were each certified neutral.
  * the period — a neutrality claim is made FOR a period, and the payload states it
    (`claim_period`). An unscoped run is a whole-history total; presented as a period's
    footprint it was neutral against two years of emissions.
  * the whole footprint — PCAF financed emissions (Scope 3 Category 15) the run evaluated
    are part of the gross, through the same component and Category 15 guard the SBTi
    trajectory uses (services.sbti._financed_component). A bank's portfolio was left out.
  * the credits — a credit whose vintage is after the claim period cannot compensate it.
  * something measured — a footprint whose every record is a zero quantity is a measured
    0.0, and a claim over it neutralises nothing (`run_integrity.zero_quantity_gate`).

When the inventory, the period or the financed component fails, the gross is UNKNOWN:
`gross_tco2e`, `residual_tco2e` and `neutral` are null with the reasons in `blockers`,
never a figure that reads as a measurement (`run_total_tco2e` states what the run itself
holds). A credit or market-basis refusal leaves the arithmetic intact and refuses the
claim.

`iso14068_conformant_claim` is THREE-VALUED and never True. Conformance needs the
reduction hierarchy — reduce first, offset the residual — and this assessment does not
evaluate it, so a claim it cannot test is reported as not determined (null) with the
reason, and False only when a criterion it DOES test fails.
"""
import math
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CarbonCredit, CalculationRun
from .calc import _parse_iso_date
from .comparability import period_info, period_scope_gate
from .remedies import one_cat15
from .restatement import credits_from_restated_periods, restated_periods
from .run_integrity import (boundary_gate, recompute_remedy, run_integrity_gate,
                            zero_quantity_gate)

FRAMEWORK = "ISO 14068-1 carbon neutrality"

# How far before the claim period a credit's vintage may fall before it is flagged. A
# PLATFORM threshold, disclosed as one: old vintages are not barred, but a claim resting
# on mitigation from long before the period should say why.
VINTAGE_WARN_YEARS = 5

# The rule a post-period vintage breaks, stated once and quoted by the refusal.
VINTAGE_CRITERION = (
    "offsetting compensates the claim period's emissions with mitigation that had "
    "occurred by the end of that period, so a credit vintaged after the period cannot "
    "count toward it (the platform's rule for a neutrality claim; ISO 14068-1:2023 sets "
    "the offsetting requirements, and its clause wording is not reproduced here)")

# The product's own requirements checklist lists this as an item the PREPARER supplies.
REDUCTION_NOT_EVALUATED = (
    "whether the organisation reduced its emissions before retiring credits is NOT "
    "evaluated by this assessment — the reduction hierarchy (reduce first, offset the "
    "residual) is the preparer's to evidence ('ISO 14068-1 §6 Carbon-reduction plan: "
    "reduce first, offset the remainder' in the requirements checklist), for example "
    "with an on-track SBTi trajectory (GET /reports/sbti) — so a conformant claim cannot "
    "be stated here")


def _credit_name(c) -> str:
    serial = f" {c.serial_number}" if getattr(c, "serial_number", None) else ""
    return f"credit #{c.id} ({c.registry}{serial})"


def _vintage_findings(credits, period: Optional[dict]) -> tuple:
    """(blockers, warnings, criterion) for the applied credits' vintages.

    `criterion` is False if any credit post-dates the claim period, None when it cannot
    be judged (no period, unreadable dates, a credit with no vintage, no credits), and
    True only when every credit was checked and none post-dates it.
    """
    if not credits:
        return [], [], None
    start = _parse_iso_date((period or {}).get("start_date") or "")
    end = _parse_iso_date((period or {}).get("end_date") or "")
    if start is None or end is None:
        return [], [], None          # the period gate already names why
    blockers, warnings, unknown, after = [], [], False, False
    for c in credits:
        v = c.vintage_year
        if v is None:
            unknown = True
            # No remedy for THIS credit is printed, because the API offers none: it
            # said "POST /credits with vintage_year", but re-registering the serial is a
            # conflict (409), re-retiring is a conflict, and no route amends a credit.
            blockers.append(
                f"{_credit_name(c)} was registered with no vintage — it cannot be shown "
                f"not to post-date the claim period ending {end.isoformat()}, so it "
                f"cannot be shown to compensate it. A vintage cannot be added after "
                f"registration: this API has no route that amends a registered credit "
                f"or reverses a retirement, so a claim for this period stays refused "
                f"while this retirement counts toward it. Register credits with "
                f"vintage_year (POST /credits) so a later claim is not refused the same "
                f"way")
        elif v > end.year:
            after = True
            blockers.append(
                f"{_credit_name(c)} has vintage {v}, AFTER the claim period ends "
                f"({end.isoformat()}) — {VINTAGE_CRITERION}")
        else:
            if v == end.year and (end.month, end.day) != (12, 31):
                warnings.append(
                    f"{_credit_name(c)} has vintage {v}, a year that runs past the claim "
                    f"period's end ({end.isoformat()}) — confirm the mitigation it "
                    f"represents occurred by that date")
            if start.year - v > VINTAGE_WARN_YEARS:
                warnings.append(
                    f"{_credit_name(c)} has vintage {v}, {start.year - v} years before the "
                    f"claim period starts ({start.isoformat()}) — older than the "
                    f"{VINTAGE_WARN_YEARS}-year window this platform flags (a platform "
                    f"threshold, not a figure from ISO 14068): an old vintage is not "
                    f"barred, but the claim should state why it was used")
    return blockers, warnings, (False if after else None if unknown else True)


def claim_credits(db: Session, organisation_id: int, run: CalculationRun, *,
                  as_of: Optional[str] = None, unplaced: Optional[list] = None) -> list:
    """The retired credits this run's claim counts: those retired against ANY run of the
    same organisation and reporting period, or of a frozen period over the same dates that
    this one restates (`restatement.restated_periods`), or against this run alone if it is
    unscoped. With `as_of`, only those retired on or before it (a filed disclosure's cutoff).
    ESRS E1-7 states the same set, so the two never disagree over one ledger.

    The cutoff and each retirement date are compared as UTC instants (services/dates.py),
    never as text: a date alone is midnight UTC at its start, so a credit retired later
    that day is not counted. A credit whose retirement time cannot be read cannot be
    placed against the cutoff: it is not counted, and its id is added to `unplaced`.

    A retirement is made for a claim period, and the run it names is that period's
    footprint as computed at the time. Counted by run id, the credits were stranded the
    moment the run went STALE: the refusal said to recompute, the recomputation counted
    none of them, and a retired credit cannot be retired again (409). A recomputation of
    the period is the same claim, so its credits follow it. So is a restatement, which only
    another period can hold once the period is frozen.
    """
    q = db.query(CarbonCredit).filter(CarbonCredit.organisation_id == organisation_id,
                                      CarbonCredit.retired.is_(True))
    if run.reporting_period_id:
        same_claim = db.query(CalculationRun.id).filter(
            CalculationRun.organisation_id == organisation_id,
            CalculationRun.reporting_period_id.in_(
                [run.reporting_period_id, *restated_periods(db, run.reporting_period_id)]))
        q = q.filter(CarbonCredit.applied_to_run_id.in_(same_claim))
    else:
        q = q.filter(CarbonCredit.applied_to_run_id == run.id)
    credits = q.order_by(CarbonCredit.id).all()
    if as_of is None:
        return credits
    from .dates import instant_utc, require_instant
    cutoff = require_instant(as_of, "credits_as_of")
    when = {c.id: instant_utc(c.retirement_date) for c in credits}
    if unplaced is not None:
        unplaced.extend(c.id for c in credits if when[c.id] is None)
    return [c for c in credits if when[c.id] is not None and when[c.id] <= cutoff]


def _and3(values) -> Optional[bool]:
    """Three-valued AND: False if any is False, else None if any is None, else True."""
    values = list(values)
    if any(v is False for v in values):
        return False
    return None if any(v is None for v in values) else True


def neutrality_assessment(db: Session, organisation_id: int, run: CalculationRun,
                          basis: str = "location") -> dict:
    from .sbti import _financed_component
    claim_period = period_info(db, run)

    # What the gross rests on. Each refusal leaves the gross UNKNOWN.
    blockers = run_integrity_gate(db, run, label="reporting", quantity="the neutrality claim",
                                  select="run_id")
    # The gross is the run's consolidated total, so a share corrected since moves it. Only
    # that boundary question is asked: an entity whose share is unresolved is counted at
    # 100%, which overstates the gross and makes neutrality harder to reach, not easier.
    if (_edited := boundary_gate(db, run, label="reporting",
                                 quantity="the neutrality claim")):
        blockers.append(_edited)
    blockers += period_scope_gate(db, run, framework=FRAMEWORK,
                                  requirement="the neutrality claim")
    # PCAF financed emissions are Scope 3 Category 15 and live outside the line items,
    # so the run total omits them. None from the shared component means "not evaluated"
    # when the run has no financed figure, and "Category 15 declared through BOTH
    # activity lines and a portfolio" when it has one: adding the two double counts the
    # investee, and leaving either out omits a declaration.
    financed_kg = _financed_component(db, run.id)
    financed_double = run.financed_co2e is not None and financed_kg is None
    if financed_double:
        from .sbti import _cat15_activities
        blockers.append(
            "Scope 3 Category 15 is declared through BOTH activity lines and a PCAF "
            "portfolio — adding them double counts the same investee and leaving either "
            "out omits one declaration, so the gross the neutrality claim compensates "
            "cannot be determined. " + recompute_remedy(
                db, run, select="run_id",
                first=lambda: one_cat15(db, run, _cat15_activities(db, run.id)),
                clears=lambda r: _financed_component(db, r.id) is not None))
    gross_determinable = not blockers

    run_total_kg = (run.total_co2e if basis == "location" else run.total_co2e_market) or 0.0
    gross_t = ((run_total_kg + (financed_kg or 0.0)) / 1000.0
               if gross_determinable else None)
    # A measured 0.0 stays a figure — the arithmetic below is intact — but a claim to
    # have neutralised it needs something to have been measured.
    _zero = zero_quantity_gate(db, run, label="reporting", quantity="the neutrality claim")
    if _zero:
        blockers.append(_zero)

    # A market-basis neutrality claim rests on total_co2e_market, which is exactly the
    # figure the Scope 2 residual-mix gate polices. Without this, an ISO 14068 claim could
    # be made on a market figure every OTHER framework hard-blocks — and understated
    # uncovered load makes neutrality easier to reach, so the omission cut the wrong way.
    residual_blockers = []
    if basis == "market":
        from .residual_mix import residual_mix_blockers
        from .instruments import over_declaration_gate
        residual_blockers = residual_mix_blockers(db, run)
        # Over-declaration cuts the same way as the omission above: declaring more
        # certificate volume than was consumed lowers the market figure, and a lower
        # market figure makes a neutrality claim EASIER to reach. A claim resting on a
        # figure no framework would publish cannot be made here either.
        residual_blockers = residual_blockers + over_declaration_gate(
            db, run).get("blockers", [])
    blockers += residual_blockers

    applied = claim_credits(db, organisation_id, run)
    applied_total = sum(c.quantity_tco2e for c in applied)
    removals_total = sum(c.quantity_tco2e for c in applied if c.credit_type == "removal")
    vintage_blockers, vintage_warnings, vintage_ok = _vintage_findings(applied, claim_period)
    blockers += vintage_blockers

    neutral = residual_t = tolerance_t = within_tolerance = None
    if gross_t is not None:
        residual_t = gross_t - applied_total
        # RELATIVE tolerance. `gross_t` is the sum of thousands of float line items, so
        # its accumulated representation error scales with the inventory: for a
        # megatonne footprint it comfortably exceeds a fixed 1e-9 tCO2e (one microgram).
        # Judging exact neutrality against an absolute microgram decided the claim on
        # float noise rather than on the accounting.
        #
        # The tolerance is DISCLOSED beside the residual rather than hidden, and it is
        # applied symmetrically: it can only ever forgive a rounding-scale residual, never
        # a real one (1e-9 relative on a megatonne is a single kilogram).
        tolerance_t = max(1e-9, abs(gross_t) * 1e-9)
        if not all(math.isfinite(x) for x in (gross_t, applied_total, residual_t)):
            # inf <= inf: an infinite residual passed an infinite tolerance "within
            # tolerance".
            blockers = blockers + [
                "the gross, credited or residual tCO2e is not a finite number (infinite, "
                "or not a number): no neutrality verdict can rest on it"]
        else:
            neutral = residual_t <= tolerance_t
            # True only when the verdict RESTS on the tolerance — surfaced so an assurer
            # can see that the claim was decided within rounding rather than with room to
            # spare.
            within_tolerance = neutral and residual_t > 0

    # Register hygiene (context, not claim-affecting on their own). A VOIDED entry was a
    # mistake (POST /credits/{id}/void) and is held by no one, so it is not unretired.
    n_unretired = db.query(CarbonCredit).filter(
        CarbonCredit.organisation_id == organisation_id,
        CarbonCredit.retired.is_(False), CarbonCredit.voided_at.is_(None)).count()

    warnings = []
    if neutral is False:
        # The residual at the precision `residual_tco2e` states it: at six decimals a
        # shortfall of 1e-7 t read "0.0 tCO2e residual" beside a key saying 1e-07.
        warnings.append(f"NOT neutral: {round(residual_t, 9)} tCO2e residual remains "
                        f"after applied retirements — retire more credits or reduce first")
    elif within_tolerance:
        warnings.append(f"neutral WITHIN TOLERANCE: a residual of {residual_t:.3e} tCO2e "
                        f"remains, at or below the {tolerance_t:.3e} tCO2e "
                        f"float-accumulation tolerance for an inventory of this size — the "
                        f"claim rests on rounding, not on a margin")
    # The period refusal says to compute a scoped run; credits retired against THIS one
    # cannot follow it there, and the preparer should hear that before recomputing.
    if not run.reporting_period_id:
        warnings += [
            f"{_credit_name(c)} was retired against this run, which is not scoped to a "
            f"reporting period, so it cannot count toward any period's claim — a retired "
            f"credit cannot be retired again, and no route moves a retirement to another "
            f"run" for c in applied]
    avoidance = [c for c in applied if c.credit_type == "avoidance"]
    if avoidance:
        warnings.append(f"{len(avoidance)} applied credit(s) are avoidance-type — ISO 14068 "
                        f"and good practice prefer removals for residual offsetting")
    non_ccp = [c for c in applied if not c.ccp_approved]
    if non_ccp:
        warnings.append(f"{len(non_ccp)} applied credit(s) are not ICVCM CCP-approved — "
                        f"integrity not independently assured")
    warnings += vintage_warnings
    if applied and neutral:
        warnings.append("EU ECGT (from Sept 2026) bans offset-based 'carbon neutral' "
                        "product claims — this neutrality is offset-based; confirm the "
                        "claim's permissibility and jurisdiction before publishing")

    criteria = {
        "arithmetically_neutral": neutral,
        "credits_retired_for_this_period": bool(applied),
        "no_avoidance_credits": not avoidance,
        "all_credits_ccp_approved": not non_ccp,
        "residual_covered_by_removals": (None if gross_t is None else
                                         removals_total + 1e-9 >= max(0.0, gross_t)),
        "credit_vintage_within_claim_period": vintage_ok,
        "reductions_before_credits": None,
    }
    conformant = _and3(criteria.values())
    failed = [k for k, v in criteria.items() if v is False]
    undetermined = [k for k, v in criteria.items() if v is None]
    conformance_reason = (
        f"NOT conformant — failed: {', '.join(failed)}. Separately, {REDUCTION_NOT_EVALUATED}"
        if failed else
        f"NOT DETERMINED — not evaluated or not determinable: {', '.join(undetermined)}. "
        f"In particular, {REDUCTION_NOT_EVALUATED}")

    fin_t = None if financed_kg is None else round(financed_kg / 1000.0, 6)
    return {
        "framework": FRAMEWORK,
        "basis": basis,
        "disclosure_ready": not blockers,
        "blockers": blockers,
        "claim_supportable": not blockers,
        # The period the claim is FOR. None = the run is unscoped (and blocked above).
        "claim_period": claim_period,
        "gross_tco2e": None if gross_t is None else round(gross_t, 6),
        # What the run itself holds, disclosed so a refused gross can be checked. Not the
        # claim's gross: that is null whenever `blockers` say the run cannot carry one.
        "run_total_tco2e": round(run_total_kg / 1000.0, 6),
        "financed_emissions_included_tco2e": fin_t,
        "financed_emissions_basis": (
            f"PCAF financed emissions (Scope 3 Category 15) are INCLUDED in the gross: "
            f"{fin_t} tCO2e evaluated on this run" if fin_t is not None else
            "financed emissions are NOT included and the gross is not determined — "
            "Category 15 is declared through both activity lines and a PCAF portfolio"
            if financed_double else
            "financed emissions were not evaluated on this run (no PCAF portfolio), so "
            "none are included — not evaluated, which is not the same as zero"),
        "credits_applied_tco2e": round(applied_total, 6),
        "credits_applied_removals_tco2e": round(removals_total, 6),
        # ONE residual, at the precision the tolerance below is stated in: a 6-decimal
        # copy overwrote this key, so a residual the WITHIN TOLERANCE warning describes
        # was published as 0.0 beside it.
        "residual_tco2e": None if residual_t is None else round(residual_t, 9),
        "neutrality_tolerance_tco2e": tolerance_t,
        "neutral_within_tolerance_only": within_tolerance,
        "neutral": neutral,
        "scope2_residual_mix_blockers": residual_blockers,
        "iso14068_conformant_claim": conformant,
        "iso14068_conformance": {"criteria": criteria, "reason": conformance_reason},
        "credits": [{
            "id": c.id, "registry": c.registry, "project_id": c.project_id,
            "serial_number": c.serial_number,
            "vintage_year": c.vintage_year, "quantity_tco2e": c.quantity_tco2e,
            "credit_type": c.credit_type, "ccp_approved": c.ccp_approved,
            "vcmi_claim": c.vcmi_claim, "retirement_date": c.retirement_date,
            "applied_to_run_id": c.applied_to_run_id,
        } for c in applied],
        "credits_from_restated_periods": credits_from_restated_periods(db, run, applied),
        "unretired_credits_in_register": n_unretired,
        "claim_warnings": warnings,
        "note": "Only retired credits count, and only those retired for this claim "
                "period — against this run or another run of the same reporting period "
                "(each credit's applied_to_run_id says which), so a recomputation of the "
                "period keeps them, or against a run of a frozen period over the same dates "
                "that this one restates (credits_from_restated_periods). They count against "
                "the gross of a complete, current, period-scoped run including any financed "
                "emissions it evaluated. The "
                "reduction hierarchy (reduce first, offset the residual) is NOT evaluated "
                "here, so iso14068_conformant_claim is never true: false when a criterion "
                "this assessment tests fails, null (not determined) otherwise.",
    }

"""GHG Protocol Corporate Standard Ch.3 — the organisational boundary.

The consolidation approach decides WHAT SHARE of each operation's emissions enters
the inventory. It was previously declared on the Organisation but never applied, so
a 40%-owned JV was counted at 100% — a 2.5x overstatement.

Doctrine (inherited from ghgp.py):
  1. FAIL-OPEN ON THE NUMBER, FAIL-CLOSED ON THE DISCLOSURE. An unresolvable share
     includes the line at 100% — the OVERSTATING direction — and returns
     resolved=False, which hard-blocks the disclosure. Understating is the one thing
     that must never happen silently, so a missing fact is never treated as 0%.
  2. A NULL IS NOT A FALSE. operational_control IS NULL means "not asserted", never
     "no control".
  3. REPRODUCTION CONTRACT. The boundary is frozen onto the run; renderers read only
     frozen state, so a later ownership change is DETECTED drift, never a silent
     restatement of a filed figure.
  4. accounting_category NEVER appears in a weight branch. This is the single most
     important property of entity_weight(): under a control approach the SAME 20%
     associate is consolidated at 100% or 0% purely on whether control is asserted
     (IFRS S2 educational material Ex. 2A vs 2B). Any scheme deriving inclusion from
     `equity_share_pct >= 50` is wrong. The category drives DISCLOSURE only.
"""
import hashlib
from typing import Optional, Tuple

from sqlalchemy.orm import Session

from . import boundary_days, remedies
from .ghgp import is_boilerplate, MIN_JUSTIFICATION_CHARS

BOUNDARY_VERSION = "ghgp-corporate-2004/ch3"

# Code-level whitelist, deliberately NOT a DB CheckConstraint: organisations is an FK
# target (a constraint would need batch_alter_table), and the Corporate Standard is
# under revision with the consolidation approaches themselves in scope — the valid set
# must be changeable without a migration.
APPROACHES = ("operational_control", "financial_control", "equity_share")

ACCOUNTING_CATEGORIES = (
    "subsidiary", "joint_venture_incorporated", "joint_operation", "associate",
    "fixed_asset_investment", "franchise", "lease_finance", "lease_operating",
)

# Where an operation EXCLUDED by the boundary belongs in Scope 3 (Scope 3 Standard
# §5.2). Used by the gate to demand the preparer declare it — the platform measures
# the hole, it never invents the routing (see the module note on B8 below).
_RESIDUAL_SCOPE3_CATEGORY = {
    "associate": 15, "joint_venture_incorporated": 15, "joint_operation": 15,
    "fixed_asset_investment": 15,
    "lease_finance": 8, "lease_operating": 8,      # upstream leased assets (13 if downstream)
    "franchise": 14,
    "subsidiary": 15,
}


def entity_weight(approach: str, e) -> Tuple[float, str, bool]:
    """(share_factor, share_basis, resolved) for ONE entity under ONE approach.

    ``e is None`` => the reporting organisation itself.

    accounting_category appears in NO branch below — deliberately (see module doc).
    """
    if e is None:
        return 1.0, "reporting_entity_itself", True

    if approach == "equity_share":
        # Economic interest, INDEPENDENT of control: the 40% JV is 40% whether or not
        # you operate it; a 100%-operated leased asset with no equity is 0%.
        if e.equity_share_pct is None:
            return 1.0, "unresolved_no_equity_share_pct", False
        return e.equity_share_pct / 100.0, "equity_share_pct", True

    if approach == "financial_control":
        if e.joint_financial_control is True:
            # The one place a control approach falls back to a percentage.
            if e.equity_share_pct is None:
                return 1.0, "unresolved_joint_fc_no_equity_pct", False
            return e.equity_share_pct / 100.0, "joint_financial_control_equity_share", True
        if e.financial_control is None:
            return 1.0, "unresolved_financial_control_not_asserted", False
        # Explicitly CAN be True below 50% ownership — never derived from equity %.
        if e.financial_control:
            return 1.0, "financial_control", True
        # financial_control is False. Excluding at 0% is only honest if the preparer
        # ALSO asserted the entity is not JOINTLY controlled: a 50/50 JV whose joint
        # control was never asserted would otherwise vanish at 0% with resolved=True —
        # a SILENT UNDERSTATEMENT, the one failure the doctrine forbids. NULL is not
        # a False.
        if e.joint_financial_control is None:
            return 1.0, "unresolved_joint_financial_control_not_asserted", False
        return 0.0, "no_financial_control", True

    if approach == "operational_control":
        # An asserted judgement: 0% equity + operational control => 100%.
        if e.operational_control is None:
            return 1.0, "unresolved_operational_control_not_asserted", False
        return (1.0, "operational_control", True) if e.operational_control \
            else (0.0, "no_operational_control", True)

    return 1.0, "unresolved_unknown_approach", False


def group_class(e) -> str:
    """IFRS S2 29(a)(iv) / ESRS E1 disaggregation bucket.

    Derived from in_consolidated_accounting_group — a FINANCIAL-reporting fact — not
    from the GHGP accounting_category and not from the share: both clauses split on
    the financial-statement group. A 0.0-weight entity still gets its real bucket;
    those rows ARE the "other investees excluded" list the clauses ask for.
    """
    if e is None:
        return "consolidated_accounting_group"       # the reporting parent
    if e.in_consolidated_accounting_group is True:
        return "consolidated_accounting_group"
    if e.in_consolidated_accounting_group is False:
        return "other_investee"
    return "unclassified"                            # NULL -> blocker B10


def consolidation_fingerprint(approach: Optional[str], reason: Optional[str], entities) -> str:
    """Hash of the boundary DETERMINANTS.

    activities_fingerprint hashes activities and is structurally blind to an
    equity_share_pct 40->100 edit or an approach flip — either of which changes every
    number while every run still reports FRESH. This closes that.
    """
    parts = sorted(
        f"{e.id}:{e.accounting_category}:{e.equity_share_pct}:{e.financial_control}:"
        f"{e.joint_financial_control}:{e.operational_control}:"
        f"{e.in_consolidated_accounting_group}:{e.effective_from}:{e.effective_to}"
        for e in entities)
    payload = f"{approach}|{(reason or '').strip()}|" + "|".join(parts)
    return "cons-v1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def boundary_difference(db: Session, run_a, run_b) -> Optional[str]:
    """The CODE for a structural difference between two runs' organisational boundaries,
    or None if the two sit on a comparable boundary.

    Codes: 'legacy' (one run predates the boundary dimension, so nothing can be
    compared), 'approach' (the consolidation approach changed), 'moved' (an entity one of
    them counted is inside for more of its period than of the other's), 'entities' (an
    entity declared, withdrawn, or its ownership/control restated, between the two runs).
    Computing again clears the last and never 'moved', which is therefore said first.

    Organic growth — same entities, more activity — is comparable and returns None.

    Detection only, and deliberately wording-free: every renderer that subtracts two runs
    needs this same test but says something different about it (SBTi re-bases a target,
    GRI 305-5 refuses a reduction). One detector, several sentences — never two detectors
    that can drift apart.
    """
    if not run_a.boundary_version or not run_b.boundary_version:
        return "legacy"
    if run_a.consolidation_approach != run_b.consolidation_approach:
        return "approach"
    restated, moved = boundary_days.compare(db, run_a, run_b)
    return "moved" if moved else "entities" if restated else None


def _moved(db: Session, run_a, run_b) -> str:
    return (f"entities {boundary_days.compare(db, run_a, run_b)[1]} joined or left the "
            f"organisational boundary")


def base_year_recalculation(db: Session, base_run, current_run=None) -> Optional[str]:
    """A reason the target must be RE-BASED (GHG Protocol Ch.5), or None.

    Two kinds of trigger. STRUCTURAL, between the base and the current run: organic
    growth (same entities, more activity) is comparable and returns None, but a change of
    consolidation approach, or an entity acquired, divested or restated, is not — the
    base year must be recalculated, and a trajectory measured across it is meaningless
    (the same failure mode as comparing across GWP vintages). Asked only when
    `current_run` is given.

    And a base year that no longer matches its OWN data: activity data in the base
    period corrected after the base run was computed (a late or re-dated bill, an edited
    quantity, a re-mapped line). GHG Protocol ch.5 lists the discovery of a significant
    error as a recalculation trigger, and SBTi C8.3 tests a >= 5% change in any scope;
    both start from the base year as the data now stands, which the frozen run does not
    describe. Asked always — it is the target's own anchor. When the base period has
    already been recomputed, the refusal names that run so the remedy is one call.

    Detection only: a filed run is never restated.
    """
    if current_run is not None:
        code = boundary_difference(db, base_run, current_run)
        if code == "legacy":
            return ("the base run or the current run predates the GHGP organisational-boundary "
                    "dimension — recompute both so the trajectory is measured on the same boundary")
        if code == "approach":
            return (f"the consolidation approach changed from {base_run.consolidation_approach} "
                    f"(base year) to {current_run.consolidation_approach} (now) — a change to the "
                    f"inventory boundary. GHG Protocol Ch.5: re-base the target; a trajectory is "
                    f"not comparable across consolidation approaches")
        if code == "moved":
            return (f"{_moved(db, base_run, current_run)} between the base year and now, so "
                    f"what they emitted is in one total and not, or for less of the period, in "
                    f"the other: the trajectory would show a change of ownership as a change in "
                    f"emissions. GHG Protocol Ch.5 has the base year recalculated for it, which "
                    f"computing the runs again does not do: re-base the target on the run of a "
                    f"period with the same entities inside throughout (POST /targets with its "
                    f"base_run_id)")
        if code == "entities":
            return ("the organisational boundary changed between the base year and now — an entity "
                    "was acquired, divested, or its ownership/control restated. GHG Protocol Ch.5: "
                    "this structural change triggers a base-year recalculation; re-base the target "
                    "rather than comparing a trajectory across boundaries (organic growth would not)")
    # Lazy: run_integrity reads calc, and calc imports this module at load time.
    from .run_integrity import (base_period_recomputation, recompute_call, run_staleness,
                                whose_dates)
    st = run_staleness(db, base_run)
    if st["assessable"] and not st["stale"]:
        return None
    what = ("is STALE — the activity data of its period changed after it was computed, so "
            "the base year it states is not the base year the data now shows"
            if st["assessable"] else
            "predates the current activity-fingerprint scheme, so whether the base year "
            "still matches its own data cannot be determined")
    fresh = base_period_recomputation(db, base_run)
    if fresh is not None:
        remedy = (f"run #{fresh.id} is a sound, current recomputation of "
                  f"{whose_dates(db, base_run, fresh)} — re-base the target on it (POST "
                  f"/targets with base_run_id={fresh.id})")
    elif base_run.reporting_period_id:
        # The period AND the GWP set: the recomputation is found by both, so a call
        # naming only the period computes an AR6 run that never becomes the recomputation
        # of an AR5 base, and this refusal would repeat after the remedy was followed.
        remedy = (f"{recompute_call(db, base_run, what='base period')} and re-base the "
                  f"target on the new run (POST /targets with its base_run_id)")
    else:
        remedy = (f"scope the base year to a reporting period, compute it (POST "
                  f"/calculate/run with that reporting_period_id and "
                  f"gwp_set={base_run.gwp_set}) and re-base the target on that run (POST "
                  f"/targets with its base_run_id)")
    return (f"the base run #{base_run.id} {what}. GHG Protocol Ch.5 and SBTi C8.3 treat a "
            f"corrected base year as a recalculation trigger: {remedy}")


def boundary_comparable(db: Session, run_a, run_b, *, label_a: str, label_b: str,
                        quantity: str) -> Optional[str]:
    """A reason a difference between two runs' totals is not attributable to abatement
    because their organisational boundaries differ, or None.

    Same detection as `base_year_recalculation`, said in the voice of a renderer that is
    subtracting two runs rather than tracking a target: a boundary change shows up in the
    delta as a reduction (a divestment) or an increase (an acquisition) that no
    decarbonisation caused. `quantity` names the figure at risk ("the 305-5 reduction").
    """
    code = boundary_difference(db, run_a, run_b)
    if code == "legacy":
        return (f"the {label_a} run or the {label_b} run predates the GHGP "
                f"organisational-boundary dimension, so their boundaries cannot be shown "
                f"to match — recompute both before publishing {quantity}")
    if code == "approach":
        return (f"the consolidation approach changed from {run_a.consolidation_approach!r} "
                f"({label_a}) to {run_b.consolidation_approach!r} ({label_b}) — a change to "
                f"the inventory boundary moves the totals on its own, so {quantity} would "
                f"report a boundary change as abatement; restate the {label_a} run on one "
                f"approach first (GHG Protocol Ch.5)")
    if code == "moved":
        behind = (f". An entity's facts were restated between the two runs too: restate the "
                  f"{label_a} run on the current boundary first")
        return (f"{_moved(db, run_a, run_b)} between the {label_a} period and the {label_b} "
                f"period, or during one of them: what they emitted is in one total and not, or "
                f"for less of the period, in the other, so {quantity} would report a change of "
                f"ownership as abatement (GHG Protocol Ch.5). Computing either run again does "
                f"not change that: compare runs of two periods with the same entities inside "
                f"throughout, and set a target on such a run (POST /targets with its "
                f"base_run_id)" + (behind if boundary_days.compare(db, run_a, run_b)[0] else ""))
    if code == "entities":
        return (f"the entity population changed between the {label_a} run and the "
                f"{label_b} run — an entity was acquired, divested, or its "
                f"ownership/control restated. {quantity} would report that structural "
                f"change as abatement (organic growth would not); restate the {label_a} "
                f"run on the current boundary first (GHG Protocol Ch.5)")
    return None


def live_entities(db: Session, organisation_id: int):
    """THE organisation's boundary as it stands: a query of its declared entities, in id
    order, less those withdrawn (services/entity_withdrawal.py). Whoever asks what the
    boundary is now asks here; what a RUN's boundary was is in RunEntityBoundary, and a
    reader that names an entity by id finds a withdrawn one too."""
    from ..models import ReportingEntity
    return db.query(ReportingEntity).filter(
        ReportingEntity.organisation_id == organisation_id,
        ReportingEntity.withdrawn_at.is_(None)).order_by(ReportingEntity.id)


def live_boundary_fingerprint(db: Session, organisation_id: int) -> str:
    """The boundary as it is declared now, hashed as a run freezes it."""
    from ..models import Organisation
    org = db.get(Organisation, organisation_id)
    return consolidation_fingerprint(
        (org.consolidation_approach or "operational_control") if org else None,
        org.consolidation_approach_reason if org else None,
        live_entities(db, organisation_id).all())


def boundary_matches(db: Session, run, *, live: Optional[str] = None) -> Optional[bool]:
    """Whether the boundary declared now is, over the run's period, the one `run` froze; None
    for a run that predates the fingerprint, which cannot be compared. `live`:
    `live_boundary_fingerprint`, for a caller asking it of many runs.

    The fingerprint hashes every entity and its days, so it also differs when a company is
    bought after the period, or sold: no edit of the boundary this run states."""
    if not run.consolidation_fingerprint:
        return None
    if (live or live_boundary_fingerprint(db, run.organisation_id)
            ) == run.consolidation_fingerprint:
        return True
    approach, reason = remedies.approach_now(db, run)
    return (run.consolidation_approach == approach
            and (run.consolidation_reason or "").strip() == (reason or "").strip()
            and boundary_days.as_declared(db, run, live_entities(db, run.organisation_id)))


def boundary_edited_since_run(db: Session, run) -> Optional[str]:
    """B7: the LIVE boundary no longer matches the one this run froze, as the blocker
    message; None when it still matches (or the run predates the fingerprint).

    A LIVE comparison by design — it exists to see an edit made after the run. It is its
    own function so a reader that must stay stable for the life of a run (the evidence
    pack's content_hash) can tell this one blocker apart from the frozen verdicts beside
    it, and report it as current state instead.
    """
    from .run_integrity import recompute_remedy
    if boundary_matches(db, run) is not False:
        return None
    return ("the organisational boundary has been EDITED since this run froze it — the filed "
            "figures no longer match the declared boundary. A change of consolidation "
            "approach is a change to the inventory boundary and triggers a GHG Protocol Ch.5 "
            "base-year recalculation assessment (organic growth does not). "
            + recompute_remedy(db, run))


def boundary_completeness(db: Session, run, *, as_computed: bool = False) -> dict:
    """Blockers + warnings for one run's organisational boundary, from FROZEN state, each
    with the call that clears it.

    `as_computed` is the statement the evidence pack's content_hash covers: the texts as
    they were filed (`remedies.GateTexts`, the calls beside them), without B7, which
    compares the run with the boundary now."""
    gate = _boundary_gate(db, run, as_computed=as_computed)
    return gate if as_computed else remedies.served(gate)


def _boundary_gate(db: Session, run, *, as_computed: bool = False) -> dict:
    from ..models import RunEntityBoundary

    blockers, warnings = remedies.GateTexts(), remedies.GateTexts()
    again = remedies.Recompute(db, run, _boundary_gate)
    # B1 — legacy run: never render a boundary claim it never made.
    if not run.boundary_version:
        blockers.refuse("legacy", "run predates the GHGP organisational-boundary dimension",
                        lambda: again("legacy"),
                        filed=" — recompute to produce a consolidation statement (GHGP Ch.3)")
        return {"assessable": False, "blockers": blockers, "warnings": warnings}

    rows = db.query(RunEntityBoundary).filter(RunEntityBoundary.run_id == run.id).all()
    declared = len([r for r in rows if r.entity_key != "self"])
    # Nothing below is asked of an entity inside the boundary on no day of the period, unless
    # the run counted lines or removals of it all the same.
    counted = boundary_days.counted_outside(db, run, rows)
    apart = [r for r in boundary_days.outside(db, run, rows) if r not in counted]
    rows = [r for r in rows if r not in apart]

    # B2 — unknown approach.
    if run.consolidation_approach not in APPROACHES:
        blockers.refuse("approach",
                        f"unknown consolidation approach {run.consolidation_approach!r} — "
                        f"must be one of {list(APPROACHES)}",
                        lambda: again("approach", remedies.state_approach(db, run)))

    # B3/B4/B5 — an unresolved share. The emissions are IN the total at 100% (never
    # understated), but the boundary cannot be honestly disclosed.
    unresolved = [r for r in rows if not r.resolved]
    if unresolved:
        not_found = [r for r in unresolved if r.share_basis == "unresolved_entity_not_found"]
        others = [r for r in unresolved if r.share_basis != "unresolved_entity_not_found"]
        if not_found:
            blockers.refuse(
                "not_found",
                f"{len(not_found)} activity group(s) point at an entity that does not exist for "
                f"this organisation — their emissions are included at 100% (never understated) "
                f"but cannot be attributed",
                lambda: again("not_found", remedies.attribute(db, run)),
                filed="; fix the activity attribution")
        if others:
            names = sorted({r.entity_name for r in others})
            bases = sorted({r.share_basis for r in others})
            blockers.refuse(
                "unresolved",
                f"entities {names} have an UNRESOLVED share under {run.consolidation_approach} "
                f"({bases}) — their emissions are included at 100% (never understated) but the "
                f"boundary cannot be disclosed",
                lambda: again("unresolved", remedies.state_share(
                    db, run, [r.entity_id for r in others])),
                filed="; assert the missing fact")

    # B10 — no financial-statement consolidation status: the S2/ESRS disaggregation
    # between the accounting group and other investees is not derivable.
    unclassified = [r for r in rows if r.group_class == "unclassified"]
    if unclassified:
        blockers.refuse(
            "unclassified",
            f"entities {sorted(r.entity_name for r in unclassified)} have no "
            f"financial-statement consolidation status "
            f"asserted — IFRS S2 29(a)(iv) requires Scope 1 and 2 to be disaggregated between "
            f"the consolidated accounting group and other investees",
            # An entity that does not exist states nothing: its activities are attributed.
            lambda: again("unclassified", remedies.steps(
                remedies.state_group(db, run, [r.entity_id for r in unclassified]),
                remedies.attribute(db, run))))

    # B6 — the reason for the approach. Fail-closed ONLY where the approach actually
    # determines the number (the org holds entities); a single-entity org whose
    # approach changes nothing gets a warning, not a false blocker.
    has_entities = any(r.entity_key != "self" for r in rows)
    if is_boilerplate(run.consolidation_reason):
        msg = (f"the consolidation approach ({run.consolidation_approach}) is declared without a "
               f"reason for the choice (>= {MIN_JUSTIFICATION_CHARS} chars) — GHG Protocol Ch.3 "
               f"asks a company to state and justify its chosen approach")
        if has_entities:
            msg += ("; required because your boundary spans multiple entities, so the approach "
                    "determines the reported figures")
        (blockers if has_entities else warnings).refuse(
            "reason", msg, lambda: again("reason", remedies.state_approach(db, run)))

    # B7 — forgery-by-edit: the boundary changed since the run froze it.
    edited = None if as_computed else boundary_edited_since_run(db, run)
    if edited:
        blockers.append(edited)

    # B8 — the residual has no Scope 3 home. Applying a share without re-routing the
    # excluded operations creates a REAL completeness hole; the platform measures it
    # and refuses to file, but will NOT invent the routing (a wrong category is worse
    # than a declared gap).
    residual = run.total_co2e_non_consolidated or 0.0
    if residual > 0:
        from ..models import RunScope3Declaration
        decls = {d.category: d for d in db.query(RunScope3Declaration)
                 .filter(RunScope3Declaration.run_id == run.id).all()}
        # Only entities that actually contributed an excluded residual: a declared
        # entity with no activities in this run has nothing to re-route, so demanding
        # a Scope 3 declaration for it would be a false blocker.
        excluded = [r for r in rows
                    if r.entity_key != "self" and r.gross_co2e > r.consolidated_co2e]
        needed = sorted({_RESIDUAL_SCOPE3_CATEGORY.get(r.accounting_category, 15)
                         for r in excluded})
        # "Included" is the declaration; the figure is what the run holds. Declaring the
        # category included with nothing in it cleared this blocker while the residual
        # appeared nowhere.
        from .scope3_quantified import quantified_categories
        quantified = quantified_categories(db, run)
        unquantified = [c for c in needed if decls.get(c) is not None
                        and decls[c].status == "included" and c not in quantified]
        undeclared = [c for c in needed
                      if decls.get(c) is None
                      or decls[c].status not in ("included", "not_material")
                      or c in unquantified]
        if undeclared:
            names = sorted({r.entity_name for r in excluded})
            blockers.append(
                f"{round(residual, 3)} kgCO2e were EXCLUDED from the inventory by the "
                f"{run.consolidation_approach} boundary ({names}). Scope 3 Standard section 5.2: "
                f"operations excluded by the boundary move to the Scope 3 inventory "
                f"(category {undeclared}). This platform does NOT auto-route them — declare and "
                f"quantify the category, or the inventory is incomplete"
                + (f"; category {unquantified} is declared included but this run holds "
                   f"nothing in it" if unquantified else ""))

    # B9 — an entity counted though inside the boundary on no day of the period, or inside
    # for only part of it.
    if counted:
        blockers.refuse(
            "outside", boundary_days.says(db, run, counted),
            lambda: again("outside", remedies.place_in_time(
                db, run, [r.entity_id for r in counted])))
    blockers.extend(boundary_days.for_part_of(db, run, [r for r in rows if r not in counted]))

    # --- warnings ---
    for r in rows:
        if r.entity_key != "self" and r.line_count == 0:
            warnings.append(f"entity {r.entity_name} is declared but has no activities in this "
                            f"run — a data-attribution gap?")
        if r.equity_share_pct is not None and is_boilerplate(r.equity_share_basis):
            warnings.append(f"entity {r.entity_name} asserts an equity share with no basis — GHG "
                            f"Protocol: economic substance overrides legal ownership; record why")
        if (r.accounting_category == "lease_finance"
                and run.consolidation_approach == "equity_share"
                # `or 0` would read an UNASSERTED share as 0% and warn about a fact the
                # preparer never gave — the unasserted case is already a blocker.
                and r.equity_share_pct is not None
                and r.equity_share_pct < 100):
            warnings.append(f"entity {r.entity_name} is a finance lease with an equity share below "
                            f"100% under equity_share — check the capitalisation basis")

    return {"assessable": True, "blockers": blockers, "warnings": warnings,
            "approach": run.consolidation_approach,
            "entities": declared,
            "non_consolidated_kg": residual}

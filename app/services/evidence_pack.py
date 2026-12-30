"""The assurance evidence pack: one frozen, hash-stamped bundle per run.

An assuror does not receive a dashboard. They receive a working-paper file, and
until now everything in that file existed in this platform but scattered across a
dozen endpoints — the inventory statement here, the boundary there, factor lineage
inside a per-line JSON blob, exclusions in `run.notes`. This assembles them into
the artefact that is actually handed over, and stamps it so the handover is
provable.

REPRODUCTION CONTRACT: every section reads only what the run froze. Re-generating
a pack for a filed run years later yields the same `content_hash` even after
activities are re-mapped, factors corrected or the organisation renamed. The one
field deliberately outside the hash is `generated_at` — a timestamp that changed
the hash would make the pack unverifiable by construction.

WHAT IT DOES NOT CONTAIN is as important as what it does, and is stated in
`evidence_gaps` rather than left for the assuror to discover. The platform's
auth model is an organisation-scoped API key with no concept of a person, so
"reviewer identity" was once unproducible — every human judgement record now names
the authenticated principal that made it, and the gap is MEASURED on the judgements
the run rests on, frozen with the run, rather than asserted (see `_identity_gap` and
services/attribution.py). Every gap that is measured reads what the run froze, so
nothing done after the run moves content_hash but the freezing of its period (section
2); what has changed since is reported under `current_state`. Historically, the mapping override endpoint
overwrites `factor_id` without journalling the prior value, so there is no
before/after override log; and no field on ActivityRecord carries a GL account or
cost centre, so no reconciliation to a trial balance is possible. Each is named
with what would be needed to close it. An evidence pack that quietly omitted them
would be worse than useless — it would look complete.
"""
import hashlib
import json
from typing import Optional

from sqlalchemy.orm import Session

from .biogenic import pool_remedy, run_pool as biogenic_pool
from .dates import date_note
from .frozen import corrupt_details, parse_detail, run_exclusions
from .method_shares import share_reason
from .run_coverage import coverage_reason, was_rounded_up
from ..models import (
    ActivityRecord, CalculationRun, EmissionFactor, EmissionLineItem,
    Organisation, ReportingPeriod, RunEntityBoundary,
)

# Bumped when the pack's CONTENT or hashing changes in a way that would alter the
# content_hash of an unchanged run. Frozen into every pack so an old hash stays
# attributable to the assembler that produced it.
# evp-v6: section 10 gained the Scope 2 over-declaration check, which alters the
# content_hash of an unchanged run. Old packs keep evp-v5 and stay verifiable against
# the assembler that produced them.
# evp-v7: the reviewer-identity gap (inside the hash) is measured across EVERY judgement
# record, not only the mapping journal, and carries a per-record breakdown — so the gap
# list of an unchanged run reads differently. Old packs keep evp-v6.
# evp-v8: every MEASURED gap (reviewer identity, override log, reviewer timestamp) is read
# from what the run FROZE, never measured live; the live B7 boundary-drift blocker leaves
# section 9; and everything measured now moves under current_state / current_state_hash.
# The content_hash of an unchanged run therefore changes once, here, and then stops moving.
# evp-v9: section 8 states which band includes classification-chain (crosswalk) error and
# whose mapping error is in neither, and adds a second band with the declared chains'
# variance when a line carries one. The pedigree-only `monte_carlo` band is unchanged key
# for key, but section 8 is inside content_hash, so the hash of an unchanged run moves
# once. Old packs keep evp-v8.
# evp-v10: the reviewer-identity gap (inside the hash) reads NOT MEASURED for a run whose
# statement was frozen before crosswalk rows were counted (attr-v3) and whose own lines
# rest on the organisation's own crosswalk rows (#149 changed that under evp-v9); and its
# remedies for rows naming no person, and for a hop cut at the frozen cap, name every step
# that closes them: a new version holding every row the chains need, added by a person,
# chains pinned to the old version re-declared against the new one, and a recompute; and
# each remedy saying a recompute freezes who added each crosswalk row, or who made each
# judgement, states the per-hop cap (attribution_crosswalk.MAX_FROZEN_ROWS_PER_HOP) that
# the run applies to crosswalk rows.
# The stamp is inside content_hash, so the hash of every unchanged run moves once, here.
# Old packs keep evp-v9.
# evp-v11: the identity gap reads OPEN over hops no row answered or chains unread; was evp-v10.
# evp-v12: section 8 names the pedigree compilation its bands rest on (pedigree_method)
# and warns when it is not the current one, and both bands are drawn under propagation
# mc-v2: an unscored line takes its category's all-poor sigma on its run's pedigree
# scale and the seed covers the compilation, so every band is reseeded once, and each
# band's reproducibility names its propagation version. No frozen figure moves. Section
# 8 is inside content_hash, so the hash of an unchanged run moves once, here. Old packs
# keep evp-v11.
# evp-v13: section 7's Scope 3 completeness refuses a Cat 15 declared included that froze
# no financed position, and section 9's B8 counts a routed category only when it holds a
# figure, so both alter the content_hash of an unchanged run. Old packs keep evp-v12.
# No bump for `_as_computed`: a run that is not stale has the hash it had, and a stale one
# has again the hash it was filed with. Nor for section 10's check on today's boundary, listed
# only where it fails and never stamped. A pack drawn under evp-v13 WHILE its run was stale
# stamped the staleness too, so its hash differs from this assembler's; its own section 7
# says `stale: true`. The same goes for the Scope 3 screen edited, or a financed position
# recorded, after the run: such a pack's own section 7 lists the blocker. The freeze of the
# reporting period stays inside the hash (section 2): leaving it out would move the hash of
# every run whose pack was drawn after its period was frozen.
PACK_VERSION = "evp-v13"
# evp-v14, for runs with NOTHING TO TAKE A SHARE OF only. Over no activity records, section
# 7 states the coverage as null with the reason (it said 0.0, a measured share of nothing)
# and section 10's completeness check says so; over lines that total 0 kgCO2e, section 8
# does the same with the primary-data and spend-based shares. The figures were wrong, so
# those runs' content_hash moves, and an evp-v13 hash of one stays attributable to the
# assembler that wrote 0.0. The pack of every other run is byte for byte evp-v13, so it
# keeps that stamp: the stamp is inside content_hash, and moving it would move the hash of
# every filed run for a change none of them saw.
NOTHING_MEASURED_PACK_VERSION = "evp-v14"
# evp-v15, for runs that froze a calculation method in ANOTHER SPELLING only
# ('Supplier_Specific') and whose shares it moved: section 8's primary-data and spend-based
# shares left those lines out, and now count them and name the spelling
# (method_types_reread).
METHOD_REREAD_PACK_VERSION = "evp-v15"
# evp-v16, for runs that froze an entity STATING joint financial control, or the basis of
# its equity share, only: section 3 left both out, so a joint venture counted at 50% showed
# the 50% and neither the judgement that decides it nor what justifies it. Section 3 now
# prints them for each entity of such a run, null for one that states neither; the pack of
# every other run is byte for byte the one it was, under the stamp it had.
# More than one of evp-v14, v15 and v16 can hold of one run. The stamp is the latest that
# does, since each assembler does all that the earlier ones did; which others hold is read
# from the keys they added (coverage_pct_reason or share_pct_reason, method_types_reread).
BOUNDARY_FACTS_PACK_VERSION = "evp-v16"
# evp-v17, for runs that froze an entity inside the boundary on NO day of their period only:
# section 9 refused such a run as holding it "for only part of the reporting period", and
# asked for facts and activities of it, over a year it was no part of. Section 3 now says of
# each entity of such a run whether it was inside (inside_boundary_in_period).
OUT_OF_PERIOD_PACK_VERSION = "evp-v17"
# evp-v18, for runs that asked of an entity inside for only PART of their period whether what
# they counted of it falls on its days, only: section 9 refused every such run and asked for the
# period to be split, which no split answers. Section 3 now prints how much does not
# (off_days_count, null for an entity it is not asked of). A run frozen before it was asked keeps
# the texts it was filed with.
PART_OF_PERIOD_PACK_VERSION = "evp-v18"
# evp-v19, for runs that left out so few of their activity records (1 in 20,000 or fewer) that
# section 7 stated a coverage of 100.0, only. It states the share to as many decimals as it takes
# to be less.
COVERAGE_SHORT_PACK_VERSION = "evp-v19"
# evp-v20, for runs whose list of the activities they left out cannot be read, only, while
# their counters say that there were some: section 7 stated an empty list and a count of 0
# beside them. It states neither now, and why (exclusions_note). The next change to every pack
# is evp-v21.
EXCLUSIONS_LOST_PACK_VERSION = "evp-v20"


def _pack_version(sections: dict) -> str:
    """The stamp these sections are filed under, the latest whose condition holds, read from
    the keys and reasons they state. Not from the nulls: `finite.sanitise` nulls a figure
    that is not finite, which evp-v13 did too."""
    if "exclusions_note" in sections.get("7_completeness_controls", {}):
        return EXCLUSIONS_LOST_PACK_VERSION
    if was_rounded_up(sections.get("7_completeness_controls", {}).get("coverage_pct")):
        return COVERAGE_SHORT_PACK_VERSION
    entities = sections.get("3_organisational_boundary", {}).get("entities", ())
    if any("off_days_count" in e for e in entities):
        return PART_OF_PERIOD_PACK_VERSION
    if any("inside_boundary_in_period" in e for e in entities):
        return OUT_OF_PERIOD_PACK_VERSION
    if any("joint_financial_control" in e for e in entities):
        return BOUNDARY_FACTS_PACK_VERSION
    if "method_types_reread" in sections.get("8_data_quality_and_uncertainty", {}):
        return METHOD_REREAD_PACK_VERSION
    if ("coverage_pct_reason" in sections.get("7_completeness_controls", {})
            or "share_pct_reason" in sections.get("8_data_quality_and_uncertainty", {})):
        return NOTHING_MEASURED_PACK_VERSION
    return PACK_VERSION


# Transaction detail is the largest section by far and an inventory can carry tens
# of thousands of lines. It is capped, and a truncated pack SAYS SO in its own
# section rather than presenting a partial ledger as the whole one.
DEFAULT_MAX_LINES = 5_000


# One parser for every frozen blob in the platform — see services/frozen.py.
_detail = parse_detail


def _s1_inventory_statement(db: Session, run: CalculationRun) -> dict:
    """The figures being assured, on the bases the run actually computed.

    A biogenic pool the run froze as NOT DETERMINED carries its reason. The key is added
    only for such a run, so the content_hash of every run frozen before is unchanged.
    """
    _biogenic = biogenic_pool(db, run)
    return {
        "run_id": run.id,
        "status": run.status,
        "computed_at": run.created_at,
        "gwp_set": run.gwp_set,
        "total_co2e_kg_location_based": run.total_co2e,
        "total_co2e_kg_market_based": run.total_co2e_market,
        "biogenic_co2e_kg_reported_separately": run.total_biogenic_co2e,
        **(_biogenic.reason_entry("biogenic_co2e_reason")
           if _biogenic.undetermined_lines else {}),
        "total_co2e_kg_non_consolidated": run.total_co2e_non_consolidated,
        "note": "Biogenic CO2 is a separate pool under ISO 14067 and is never netted "
                "into the totals above.",
    }


def _s2_reporting_period(db: Session, run: CalculationRun) -> dict:
    if run.reporting_period_id is None:
        return {"period_scoped": False,
                "note": "This run is not period-scoped: it covers every activity held "
                        "for the organisation, not a declared reporting period."}
    p = db.query(ReportingPeriod).filter(
        ReportingPeriod.id == run.reporting_period_id).first()
    if p is None:
        return {"period_scoped": True, "resolved": False,
                "reporting_period_id": run.reporting_period_id,
                "note": "The run references a reporting period that no longer exists."}
    return {"period_scoped": True, "resolved": True, "id": p.id,
            "label": p.label, "start_date": p.start_date, "end_date": p.end_date,
            "frozen": bool(p.frozen)}


def _s3_organisational_boundary(db: Session, run: CalculationRun) -> dict:
    """The entity population and every weight, exactly as frozen onto the run.

    Includes entities weighted 0.0 and entities that contributed nothing: those
    rows ARE the "excluded from the consolidation, and why" list an assuror asks
    for, and dropping them would turn a complete population into an assertion.

    Joint control decides a joint venture's share under financial control, and the basis
    justifies the percentage. Both are printed for every entity once one states either, and
    for none otherwise: a key added to every pack would move every filed content_hash. So is
    whether each was inside the boundary in the period, once one was on no day of it, and how
    much is counted of it on other days than its own, once one was inside for part of it.
    """
    from .boundary_days import outside
    rows = (db.query(RunEntityBoundary)
            .filter(RunEntityBoundary.run_id == run.id)
            .order_by(RunEntityBoundary.id).all())
    stated = any(r.joint_financial_control is not None or (r.equity_share_basis or "").strip()
                 for r in rows)
    apart, asked = outside(db, run, rows), any(r.off_days_count is not None for r in rows)
    return {
        "entity_count": len(rows),
        "consolidation_approach": rows[0].approach if rows else None,
        "boundary_version": rows[0].boundary_version if rows else None,
        "frozen_at": rows[0].frozen_at if rows else None,
        "entities": [{
            "entity_key": r.entity_key,
            "entity_id": r.entity_id,
            "entity_name": r.entity_name,
            "entity_ref": r.entity_ref,
            "accounting_category": r.accounting_category,
            "group_class": r.group_class,
            "share_factor": r.share_factor,
            "share_basis": r.share_basis,
            "share_resolved": r.resolved,
            "line_count": r.line_count,
            "equity_share_pct": r.equity_share_pct,
            "financial_control": r.financial_control,
            "operational_control": r.operational_control,
            "in_consolidated_accounting_group": r.in_consolidated_accounting_group,
            "control_rationale": r.control_rationale,
            "effective_from": r.effective_from,
            "effective_to": r.effective_to,
            **({"joint_financial_control": r.joint_financial_control,
                "equity_share_basis": r.equity_share_basis} if stated else {}),
            **({"inside_boundary_in_period": r not in apart} if apart else {}),
            **({"off_days_count": r.off_days_count} if asked else {}),
        } for r in rows],
        "note": "Rows weighted 0.0 or carrying no activity are retained deliberately: "
                "they are the excluded-entity population, not padding.",
    }


def _s4_transaction_detail(db: Session, run: CalculationRun, max_lines: int) -> dict:
    """Every emission line joined to its source record and its frozen factor lineage."""
    q = (db.query(EmissionLineItem, ActivityRecord)
         .join(ActivityRecord, ActivityRecord.id == EmissionLineItem.activity_id)
         .filter(EmissionLineItem.run_id == run.id)
         .order_by(EmissionLineItem.id))
    total = q.count()
    rows = q.limit(max_lines).all()

    lines = []
    for li, a in rows:
        d = _detail(li.details)
        dq = d.get("data_quality") or {}
        lines.append({
            "line_id": li.id,
            "scope": li.scope,
            "method": li.method,
            "co2e_kg": li.co2e,
            "source_record": {
                "activity_id": a.id, "date": a.date,
                "coverage_start": a.coverage_start, "coverage_end": a.coverage_end,
                "category": a.category, "subcategory": a.subcategory,
                "description": a.description,
                "quantity_as_recorded": a.quantity, "unit": a.unit, "geo": a.geo,
                "source_file": a.source_file, "upload_hash": a.upload_hash,
                # The row is still this line's source; only a voided one says so.
                **({"voided_at": a.voided_at} if a.voided_at is not None else {}),
                **date_note(a.date, d),
            },
            "factor_lineage": {
                "factor_id": d.get("factor_id"),
                "factor_unit": d.get("factor_unit"),
                "activity_unit": d.get("activity_unit"),
                "quantity_used": d.get("quantity"),
                "calc_method": d.get("calc_method"),
                "method_type": d.get("method_type"),
                "lca_boundary": d.get("lca_boundary"),
                "gwp_set_applied": d.get("gwp_set_applied") or d.get("gwp_set"),
                "gwp_values": d.get("gwp_values"),
                "gases_kg_per_unit": d.get("gases_kg_per_unit"),
                "factor_value": d.get("factor_value"),
                "temporal_proration": d.get("temporal_proration"),
                "spend_normalization": d.get("spend_normalization"),
            },
            "consolidation": d.get("consolidation"),
            "data_quality": {
                "overall": dq.get("overall"), "rating": dq.get("rating"),
                "indicators": dq.get("indicators"), "sigma_log": dq.get("sigma_log"),
            },
        })

    out = {"line_count_total": total, "line_count_included": len(lines),
           "truncated": total > len(lines), "lines": lines}
    if out["truncated"]:
        out["truncation_note"] = (
            f"{total - len(lines)} of {total} lines are omitted from this section at the "
            f"{max_lines}-line cap. The inventory statement, factor register and "
            f"completeness controls still describe ALL {total} lines — only this "
            f"line-by-line listing is bounded. Raise max_lines to obtain the full ledger.")
    return out


def _s5_factor_register(db: Session, run: CalculationRun) -> dict:
    """The distinct factors this run used, resolved from FROZEN line lineage.

    Deliberately NOT joined through ActivityRecord.factor_id: a later re-map would
    otherwise rewrite an immutable run's factor register.
    """
    rows = db.query(EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run.id).all()
    counts = {}
    for (d,) in rows:
        fid = _detail(d).get("factor_id")
        if fid is not None:
            counts[fid] = counts.get(fid, 0) + 1

    register, unresolved = [], []
    for fid in sorted(counts):
        f = db.get(EmissionFactor, fid)
        if f is None:
            unresolved.append({"factor_id": fid, "lines": counts[fid]})
            continue
        register.append({
            "factor_id": f.id, "lines_using": counts[fid],
            "source": f.source, "version": f.version, "vintage_year": f.year,
            "geography": f.geography, "category": f.category,
            "subcategory": f.subcategory, "unit": f.unit,
            "gwp_set": f.gwp_set, "value": f.value,
            "method_type": f.method_type, "lca_boundary": f.lca_boundary,
            "supersedes_id": getattr(f, "supersedes_id", None),
        })
    out = {"distinct_factors": len(counts), "factors": register}
    if unresolved:
        out["unresolved"] = unresolved
        out["unresolved_note"] = (
            "These factor ids are frozen on the run's lines but no longer exist in the "
            "catalogue. The run's figures are unaffected — they were computed from the "
            "frozen values — but the register cannot restate the factor's metadata.")
    return out


def _s6_mapping_decisions(db: Session, run: CalculationRun, max_lines: int) -> dict:
    """How each activity came to be bound to its factor: auto, approved or overridden."""
    ids = [r[0] for r in db.query(EmissionLineItem.activity_id).filter(
        EmissionLineItem.run_id == run.id).distinct().all()]
    acts = (db.query(ActivityRecord)
            .filter(ActivityRecord.id.in_(ids))
            .order_by(ActivityRecord.id).limit(max_lines).all()) if ids else []

    by_status = {}
    for a in acts:
        by_status[a.mapping_status or "unmapped"] = \
            by_status.get(a.mapping_status or "unmapped", 0) + 1

    return {
        "activities_in_run": len(ids),
        "activities_listed": len(acts),
        "truncated": len(ids) > len(acts),
        "by_status": by_status,
        "human_decisions": sum(v for k, v in by_status.items()
                               if k in ("approved", "overridden")),
        "decisions": [{
            "activity_id": a.id,
            "mapping_status": a.mapping_status,
            "mapping_basis": a.mapping_basis,
            "mapping_confidence": a.mapping_confidence,
            "bound_factor_id": a.factor_id,
            "suggested_factor_id": a.suggested_factor_id,
        } for a in acts],
        "note": "mapping_status/basis are read LIVE from the activity, not frozen onto "
                "the run, so a re-map after this run changes this section while the "
                "run's figures stay fixed. The frozen per-line factor_id in section 4 "
                "is the authoritative record of what was actually calculated.",
    }


def _s7_completeness_controls(db: Session, run: CalculationRun, summary_payload: dict,
                              scope3_gate: dict) -> dict:
    """Coverage, every excluded activity with its reason, and the Scope 3 statement."""
    cov = summary_payload.get("coverage") or {}
    held = run_exclusions(run)
    exclusions = held.pop("exclusions")
    scope3 = (summary_payload.get("scope3_ghgp") or {}).get("completeness")
    if scope3:              # what changed since is LIVE, and in the header (_scope3_since)
        scope3 = dict(scope3, **_as_filed(scope3_gate))
    return {
        "coverage_pct": cov.get("coverage_pct"),
        **coverage_reason(cov),
        "coverage_basis": cov.get("coverage_basis"),
        "activities_total": cov.get("activities_total"),
        "activities_calculated": cov.get("activities_calculated"),
        "stale": cov.get("stale"),
        "counters": {"mapped": run.mapped, "unmapped": run.unmapped,
                     "unit_errors": run.unit_errors, "data_errors": run.data_errors,
                     "gwp_mismatch": run.gwp_mismatch},
        "excluded_activities": exclusions,
        "excluded_count": None if exclusions is None else len(exclusions),
        **held,                             # exclusions_note, where they cannot be read
        "partial": summary_payload.get("partial"),
        "partial_reasons": summary_payload.get("partial_reasons"),
        # Frozen blobs parse defensively so one corrupt row cannot take down every
        # report — but failing soft is only defensible when something counts. This
        # is that count: it stops "the pack rendered" being mistaken for "every
        # line was legible".
        "line_detail_integrity": corrupt_details(db, run.id),
        "scope3_completeness": scope3,
        "activities_fingerprint": run.activities_fingerprint,
    }


def _as_filed(gate: dict) -> dict:
    """A gate's texts in the words the run was filed in: what a section states of it. The
    call that clears each is in current_state.remedies, where moving is expected, so a better
    sentence does not move content_hash."""
    return {"blockers": list(gate["blockers"]), "warnings": list(gate["warnings"])}


def _remedies(gates: list) -> list:
    """What clears each blocker and warning of the frozen sections, asked of the data now.
    `gates`: (the section that states it, the gate)."""
    return [{"section": section, **r} for section, gate in gates
            for kind in ("blockers", "warnings") for r in gate[kind].remedies()]


def _scope3_since(scope3_gate: dict, summary_payload: dict) -> list:
    """The Scope 3 blockers that rest on something done AFTER the run: its screen edited, or
    a financed position recorded. Section 7 states the run's own, which content_hash covers;
    these moved it."""
    now = ((summary_payload.get("scope3_ghgp") or {}).get("completeness") or {}).get("blockers")
    was = scope3_gate["blockers"].served()
    return [b for b in now or [] if b not in was]


_PEDIGREE_BAND = "monte_carlo"
_CROSSWALK_BAND = "monte_carlo_with_crosswalk"


def _reproduce_with(mc: Optional[dict], include_crosswalk: bool) -> Optional[dict]:
    """Every argument needed to re-draw one band bit-for-bit, the crosswalk flag included.

    The flag is part of the seed, so a band whose flag is not recorded cannot be
    reproduced: the same run, iterations and confidence give a different draw. None
    for a band that was not drawn — there is nothing to reproduce.
    """
    if not mc or not mc.get("available"):
        return None
    rep = mc["reproducibility"]
    return {
        "endpoint": f"GET /runs/{mc['run_id']}/uncertainty",
        "method": mc["method"], "correlation": mc["correlation"],
        "confidence": mc["confidence"], "iterations": rep["iterations"],
        "include_crosswalk": include_crosswalk,
        "seed": rep["seed"], "input_fingerprint": rep["input_fingerprint"],
    }


def _width(mc: Optional[dict]):
    if not mc or not mc.get("available"):
        return None
    return (mc.get("interval") or {}).get("relative_half_width_pct")


def _crosswalk_disclosure(xw: dict, mc: dict, mcx: Optional[dict]) -> dict:
    """Which band includes what, in plain words, and whose mapping error is in neither.

    The status is read from the counts, never from the absence of a band: a run whose
    lines could not be counted is `not_determined`, not "no chains declared".
    """
    bands = {
        _PEDIGREE_BAND: {
            "includes": "Factor-and-activity pedigree uncertainty only. "
                        "Classification-chain (crosswalk) error is NOT included.",
            "include_crosswalk": False,
            "reproduce_with": _reproduce_with(mc, False),
        },
        "pedigree.approx_ci95_low/high": {
            "includes": "Pedigree only, in closed form, assuming fully correlated line "
                        "errors. Classification-chain error is NOT included.",
        },
    }
    pedigree_sentence = (
        f"'{_PEDIGREE_BAND}' (like the closed-form pedigree.approx_ci95 band) covers "
        "factor-and-activity pedigree uncertainty only. It leaves out the error of the "
        "classification chains (crosswalks) the preparer declared, and is kept exactly "
        "as earlier packs computed it so they stay comparable.")
    if not xw.get("available"):
        return {
            "status": "not_determined",
            "statement": "Whether any line declares a classification chain could not be "
                         f"determined ({xw.get('reason')}). No statement is made about "
                         "classification-chain error, and no crosswalk band is given.",
            "bands": bands, "chain_coverage": None,
        }

    n = xw["lines"]
    q, z = xw["lines_with_quantified_chain"], xw["lines_with_chain_quantified_at_zero"]
    u, k = xw["lines_declared_but_unquantifiable"], xw["lines_without_a_declared_chain"]
    share = xw["share_of_line_co2e_pct"]
    tail = []
    if u:
        tail.append(f"{u} line(s) ({share['declared_but_unquantifiable']}% of line CO2e) "
                    "declare a chain that could not be quantified: their mapping error is "
                    "unknown, not zero, and is in neither band.")
    if z:
        tail.append(f"{z} line(s) declare a chain measured at exactly zero variance (every "
                    "hop one-to-one), which adds nothing to any band.")
    if k:
        tail.append(f"{k} line(s) ({share['no_declared_chain']}% of line CO2e) declare no "
                    "chain: their mapping error is unquantified, not absent, and is in "
                    "neither band.")

    if q:
        status = "quantified"
        bands[_CROSSWALK_BAND] = {
            "includes": "Pedigree uncertainty PLUS the measured variance of each line's "
                        "declared classification chain, added on the log scale and "
                        "frozen when the run was computed.",
            "include_crosswalk": True,
            "reproduce_with": _reproduce_with(mcx, True),
        }
        if mcx and mcx.get("available"):
            w0, w1 = _width(mc), _width(mcx)
            widths = (f" Relative half-width: ±{w1}% with the declared chains, against "
                      f"±{w0}% without." if w0 is not None and w1 is not None else "")
            head = ("Two Monte Carlo bands are given. " + pedigree_sentence +
                    f" '{_CROSSWALK_BAND}' adds the declared chains' measured error; it is "
                    "the band that includes it." + widths)
        else:
            head = ("One Monte Carlo band is given. " + pedigree_sentence +
                    f" '{_CROSSWALK_BAND}', which would add the declared chains' measured "
                    "error, could not be computed: "
                    f"{(mcx or {}).get('reason') or 'it was not drawn'}.")
        tail.insert(0, f"{q} of {n} line(s) carry a quantified chain "
                       f"({share['quantified_chain']}% of line CO2e).")
    elif xw["lines_with_declared_chain"]:
        status = "declared_no_measured_variance"
        head = ("One Monte Carlo band is given. " + pedigree_sentence +
                " No declared chain carries a measured variance to add, so a crosswalk "
                f"band would restate '{_PEDIGREE_BAND}' and none is given.")
    else:
        status = "none_declared"
        head = ("One Monte Carlo band is given. " + pedigree_sentence +
                " No line in this run declares a classification chain, so there is no "
                "crosswalk variance to add and no second band. That is not a finding of "
                f"no crosswalk error: for all {n} line(s) it is unquantified, not absent.")
        tail = []      # the head already says it for every line
    return {
        "status": status,
        "statement": " ".join([head] + tail),
        "bands": bands,
        "chain_coverage": {key: v for key, v in xw.items() if key != "available"},
    }


def _s8_data_quality_and_uncertainty(db: Session, run: CalculationRun,
                                     summary_payload: dict, iterations: int) -> dict:
    from .uncertainty import crosswalk_coverage, pedigree_compilation, propagate
    dq = summary_payload.get("data_quality") or {}
    # PEDIGREE ONLY, exactly as every earlier pack drew it: same call, same keys. Packs
    # already delivered are compared against this band, so it moves only with the
    # propagation version, which moves PACK_VERSION with it.
    mc = propagate(db, run.id, method="location", iterations=iterations)
    block = {
        "pedigree": {
            "emissions_weighted_score": dq.get("emissions_weighted_score"),
            "scale": dq.get("scale"),
            "co2e_by_rating": dq.get("co2e_by_rating"),
            "approx_ci95_low": dq.get("approx_ci95_low"),
            "approx_ci95_high": dq.get("approx_ci95_high"),
        },
        # summary nests both under "method_split"; reading them from the top level
        # published null for two figures the run had actually determined — in the file
        # an assuror reads to judge how much of the inventory rests on primary data.
        "primary_data_share_pct": (summary_payload.get("method_split") or {})
                                  .get("primary_data_share_pct"),
        "spend_based_share_pct": (summary_payload.get("method_split") or {})
                                 .get("spend_based_share_pct"),
        **share_reason(summary_payload.get("method_split") or {}),
        # The scale every sigma in both bands is on, stated even when no band is drawn.
        **pedigree_compilation(db, run, "location"),
    }
    if mc.get("available"):
        block["monte_carlo"] = {
            "interval": mc["interval"],
            "correlation": mc["correlation"],
            "correlation_bounds": mc["correlation_bounds"],
            "coverage": mc["coverage"],
            "sensitivity": mc["sensitivity"],
            "reproducibility": mc["reproducibility"],
        }
    else:
        block["monte_carlo"] = {"available": False, "reason": mc.get("reason")}

    # The declared classification chains' error is ADDED as a second band, never folded
    # into the first. It is drawn only when some line carries a measured chain variance:
    # otherwise it would be the first band under another seed, and the disclosure says
    # why there is none instead.
    xw = crosswalk_coverage(db, run.id, "location")
    mcx = None
    if xw.get("available") and xw["lines_with_quantified_chain"]:
        mcx = propagate(db, run.id, method="location", iterations=iterations,
                        include_crosswalk=True)
        if mcx.get("available"):
            block[_CROSSWALK_BAND] = {
                "interval": mcx["interval"],
                "correlation": mcx["correlation"],
                "correlation_bounds": mcx["correlation_bounds"],
                "coverage": mcx["coverage"],
                "sensitivity": mcx["sensitivity"],
                "reproducibility": dict(
                    mcx["reproducibility"], include_crosswalk=True,
                    method=mcx["method"], correlation=mcx["correlation"],
                    confidence=mcx["confidence"]),
            }
        else:
            block[_CROSSWALK_BAND] = {"available": False, "reason": mcx.get("reason")}
    block["crosswalk"] = _crosswalk_disclosure(xw, mc, mcx)
    return block


def _s9_gates(db: Session, run: CalculationRun, summary_payload: dict) -> dict:
    """What section 9 states of the run's boundary, its market-based Scope 2 figure and a
    scope the engine assumed, each in the words the run was filed in."""
    from ..reports.summary import assumed_scope
    from .boundary import boundary_completeness
    from .instruments import over_declaration_gate
    from .residual_mix import scope2_residual_mix_completeness
    return {"consolidation": boundary_completeness(db, run, as_computed=True),
            "residual_mix": scope2_residual_mix_completeness(db, run, as_computed=True),
            "declared_volume": over_declaration_gate(db, run, as_computed=True),
            "scope_assumptions": assumed_scope(
                db, run, bool(summary_payload.get("scope_assumptions")))}


def _s9_methodology(run: CalculationRun, summary_payload: dict, gates: dict) -> dict:
    """The methodology the run was computed under, as frozen.

    The consolidation block comes from the summary every renderer reads, and that block
    includes B7 — a LIVE comparison of today's boundary against the one the run froze. In
    a disclosure that is the point. In this section it moved content_hash whenever an
    entity was declared after the run, so an assuror holding the stamp read "not this
    run" for a run that had not changed. The gate `as_computed` leaves B7 out, and it is
    reported under current_state.boundary_drift, where moving is expected.

    The summary prints each text with the call that clears it; here each is as filed.
    """
    from ..reports.summary import NO_BOUNDARY_FILED
    consolidation = summary_payload.get("consolidation")
    if isinstance(consolidation, dict):
        consolidation = dict(consolidation, **(
            _as_filed(gates["consolidation"]) if "blockers" in consolidation
            else {"note": NO_BOUNDARY_FILED}))
    scope2 = dict(summary_payload["scope2"])
    for block in ("residual_mix", "declared_volume"):
        scope2[block] = dict(scope2[block], **_as_filed(gates[block]))
    assumed = summary_payload.get("scope_assumptions")
    if assumed:
        assumed = dict(assumed, note=gates["scope_assumptions"]["warnings"][0])
    return {
        "gwp_set": run.gwp_set,
        "ghgp_standard_version": run.ghgp_standard_version,
        "ghgp_map_version": run.ghgp_map_version,
        "ghgp_boundary_policy_version": run.ghgp_boundary_policy_version,
        "scope3_temporal_basis_version": run.scope3_temporal_basis_version,
        "scope2_residual_mix_version": run.scope2_residual_mix_version,
        "consolidation": consolidation,
        "consolidation_note": "Frozen verdicts only. Whether the boundary has been edited "
                              "since this run froze it is a live question, answered in the "
                              "pack header (pack.changed_since_this_run) and under "
                              "current_state.boundary_drift.",
        "scope2": scope2,
        "residual_mix": summary_payload.get("residual_mix"),
        "scope_assumptions": assumed,
        "note": "NULL version sentinels mean the run PREDATES that requirement and its "
                "gate only warned. They are never back-filled — a NULL here is evidence "
                "about the run, not a missing value.",
    }


def _s10_readiness_and_standard(db: Session, run: CalculationRun) -> dict:
    """The readiness checks. The one about the boundary AS IT STANDS NOW is listed only where
    it fails, so the section of a run nothing has happened to is the one it was filed with;
    where it fails the section says so, and `_as_computed` leaves it out of the stamp. The one
    about entities counted outside their days reads what the run froze: listed where it fails,
    which is a pack of evp-v17 or v18, and stamped."""
    from .assurance import BOUNDARY_CHECK, readiness_assessment
    from .boundary_days import DAYS_CHECK
    r = readiness_assessment(db, run, as_computed=True)
    return {"ready": r["ready"],
            "checks": [c for c in r["checks"]
                       if c["check"] not in (BOUNDARY_CHECK, DAYS_CHECK) or not c["pass"]],
            "applicable_standard": r.get("assurance_standard"),
            "note": r["note"]}


def _s11_screening_register(c: dict) -> dict:
    """The exception register frozen onto the run — the misstatement ledger.

    ISSA 5000 para 161 requires the engagement file to contain "all misstatements
    accumulated during the engagement, other than those that are clearly trivial
    ... and whether they have been corrected". This is that table, pre-built.
    """
    return {
        "assessable": c["assessable"], "legacy": c["legacy"], **_as_filed(c),
        "statement": c["statement"],
        "note": "ISAE 3410 paras 50-56 / ISSA 5000 paras 153-161: accumulate every "
                "non-trivial misstatement, record whether it was corrected or "
                "accepted uncorrected, and evaluate the accumulated uncorrected "
                "effect against materiality. A finding whose effect could not be "
                "quantified is counted separately and never treated as nil.",
    }


def _s12_mapping_audit(db: Session, run: CalculationRun) -> dict:
    """The append-only journal of factor-binding decisions.

    Live-read like section 6 and for the same reason: the journal accumulates
    after the run. What it adds over section 6 is the ability to answer what a
    binding WAS at a moment in time, which an in-place status column cannot.
    """
    from .mapping_audit import history, summary
    return {
        "summary": summary(db, run.organisation_id),
        "events": history(db, run.organisation_id),
        "note": "Read LIVE, not frozen: the journal accumulates after the run. Its "
                "value is that it can answer what an activity was bound to on the "
                "day an opinion was issued — the question an in-place status column "
                "cannot.",
    }


# Assembled in a fixed order so the hash cannot move with dict iteration order.
_SECTION_ORDER = (
    "1_inventory_statement", "2_reporting_period", "3_organisational_boundary",
    "4_transaction_detail", "5_factor_register", "6_mapping_decisions",
    "7_completeness_controls", "8_data_quality_and_uncertainty",
    "9_methodology", "10_readiness_and_standard", "11_screening_register",
    "12_mapping_audit",
)

# WHICH SECTIONS DESCRIBE THE RUN, AND WHICH DESCRIBE THE CATALOGUE TODAY.
#
# The pack used to stamp ONE hash over everything and call it a reproduction guarantee.
# Four of the twelve sections read live tables — the factor register carries live factor
# metadata, transaction detail reads live activity fields, mapping decisions read live
# mapping status, and the audit journal is org-wide — so editing a factor moved the hash
# of a run that had not changed. An assuror comparing two packs for one run saw a
# mismatch and could not tell "the run was restated" (impossible; runs are immutable)
# from "somebody renamed a factor".
#
# Those sections are the right thing to show — seeing that a factor was edited under a
# filed run is exactly what an assuror is looking for. The defect was labelling them as
# frozen. So there are two stamps: one an assuror can hold the run to, and one that is
# expected to move.
_FROZEN_SECTIONS = (
    "1_inventory_statement", "2_reporting_period", "3_organisational_boundary",
    "7_completeness_controls", "8_data_quality_and_uncertainty",
    "9_methodology", "10_readiness_and_standard", "11_screening_register",
)
_CURRENT_STATE_SECTIONS = (
    "4_transaction_detail", "5_factor_register", "6_mapping_decisions",
    "12_mapping_audit",
)


def _journal_gap(coverage: Optional[dict], item: str, expected_by: str,
                 closed_text: str) -> dict:
    """A control is CLOSED only if this run's own journal shows it operating.

    `coverage` is the one FROZEN onto the run when it was computed. It used to be measured
    live, inside content_hash, so a re-map after the run moved the stamp of a run that had
    not changed. None means the run predates the freeze: NOT MEASURED, never a guess.
    """
    if coverage is None:
        return {"item": item, "expected_by": expected_by,
                "why_absent": f"NOT MEASURED for this run: it was computed before journal "
                              f"coverage was frozen onto runs, and measuring the journal "
                              f"today would describe today, not the run. "
                              f"current_state.journal_coverage shows it as it stands now. "
                              f"{closed_text}",
                "what_would_close_it": "Recompute the run, which freezes its coverage."}
    bound, journalled = coverage["bound_activities"], coverage["journalled_activities"]
    if bound and journalled >= bound:
        return {"item": item, "expected_by": expected_by,
                "why_absent": f"CLOSED, and measured on this run: all {bound} bound "
                              f"activities carry a journal entry. {closed_text}",
                "what_would_close_it": "Already closed."}
    if not bound:
        return {"item": item, "expected_by": expected_by,
                "why_absent": "NOT APPLICABLE to this run: it binds no activities, so "
                              "there is no binding decision to journal.",
                "what_would_close_it": "Not applicable."}
    return {"item": item, "expected_by": expected_by,
            "why_absent": f"OPEN on this run: {bound - journalled} of {bound} bound "
                          f"activities have no journal entry, so the audit trail is "
                          f"incomplete for them. {closed_text}",
            "what_would_close_it": "Re-run automatic mapping, or record the missing "
                                   "decisions, so every bound activity is journalled."}


# The keys `_identity_gap` cannot do without. Read by name, never defaulted: a dict
# that lacks one is NOT MEASURED, because `.get(k) or 0` would turn an absent count into
# a zero and a zero into NOT APPLICABLE — a gate passing over a figure nobody supplied.
def _attribution_counts():
    from .attribution import KIND_KEYS
    return ("judgements",) + tuple(k for k, _ in KIND_KEYS)


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _attribution_unusable(attribution) -> Optional[str]:
    """Why these counts cannot be read, or None. Fails CLOSED on anything odd."""
    if attribution is None:
        return ("this run was computed before the judgements it rests on were frozen onto "
                "it, and measuring the records today would describe today, not the run. "
                "current_state.judgement_attribution shows them as they stand now")
    if not isinstance(attribution, dict):
        return "the judgement attribution counts were not supplied"
    counts = _attribution_counts()
    for k in counts:
        if not _is_count(attribution.get(k)):
            return f"the attribution count {k!r} is missing or not a count"
    nc = attribution.get("not_captured")
    if not isinstance(nc, dict) or not _is_count(nc.get("activities")):
        return "the count of uncaptured activity declarations is missing"
    parts = sum(attribution[k] for k in counts[1:])
    if parts != attribution["judgements"]:
        # Shown counts must reconcile: kinds that do not sum to the total mean one of the
        # figures is wrong, and nothing here can tell which.
        return (f"the attribution counts do not reconcile ({parts} by kind against "
                f"{attribution['judgements']} judgements)")
    return None


def _issuance_sentence(attribution: dict) -> str:
    """DISCLOSED, never a verdict: how far each named person's credentials are from a
    credential naming no person, followed transitively, and any unrecorded link."""
    iss = attribution.get("credential_issuance") or {}
    traced = iss.get("traced_to_a_credential_naming_no_person") or 0
    hops = iss.get("by_hops_to_a_credential_naming_no_person") or {}
    unrecorded = iss.get("passing_through_an_unrecorded_minter") or 0
    out = ""
    if traced:
        parts = []
        for k, n in hops.items():
            parts.append(f"{n} at 1 hop — the shared organisation key (or another "
                         f"credential naming no person) minted that person's own token or "
                         f"account" if k == "1" else
                         f"{n} at {k} hops — through {int(k) - 1} person(s) it vouched for")
        out += (f" DISCLOSED, as how this tenant's identities were bootstrapped rather than "
                f"as an accusation: {traced} of the judgements naming a person trace back "
                f"to a credential naming no person ({'; '.join(parts)}). Whoever holds that "
                f"credential can act as anyone it vouched for, so the fewer the hops, the "
                f"less stands between the judgement and the shared key.")
    if unrecorded:
        out += (f" DISCLOSED: {unrecorded} pass through a minter or creator that was never "
                f"recorded, so who vouched for them is unknown.")
    return out


def _activity_declarations(attribution: dict):
    """(whether the statement counts activity declarations at all, and — by declaration —
    those whose decider is not a named person). An attr-v2 statement counts none and
    yields (False, []), so it renders exactly as it did when it was frozen."""
    from .attribution import ACTIVITY_RECORDS
    rows = [r for r in (attribution.get("by_record") or [])
            if r.get("record") in ACTIVITY_RECORDS]
    named = []
    for r in rows:
        parts = [f"{r.get(k)} {phrase}" for k, phrase in (
            ("no_actor_recorded", "with no actor recorded"),
            ("by_an_impersonal_credential", "by a credential naming no person"),
            ("by_the_engine", "by the engine")) if r.get(k)]
        if parts:
            nobody = (r.get("judgements") or 0) - (r.get("by_a_named_person") or 0)
            named.append(f"{r.get('label')} — {nobody} of {r.get('judgements')} name no "
                         f"person ({', '.join(parts)})")
    return bool(rows), named


def _identity_gap(attribution: Optional[dict], crosswalk_not_measured: Optional[dict] = None,
                  crosswalk_unresolved: Optional[dict] = None) -> dict:
    """Reviewer identity, MEASURED on the judgements THIS RUN rests on, as frozen.

    History, because each step corrected the one before. Hard-coded OPEN while there was
    no concept of a person; measured on the mapping journal (#114); "attributed" made to
    mean a named person (#115); widened to every judgement record (#117). A review of
    that last step then showed a LIVE measurement misstates a filed run: a re-declaration
    rewrote an older run's verdict, an `unset` removed a declaration the run had used, and
    a disposition or opinion recorded later moved the run's content_hash. So the counts
    now come from `CalculationRun.attribution_statement`, frozen at computation by
    `services/attribution.freeze_statement`, and nothing measured live reaches this entry.

    A run computed before that freeze is NOT MEASURED. Measuring it today and calling the
    answer the run's would be the live-for-frozen substitution this replaces.

    An activity's declarations (scope, GHGP category, entity, window, chain) recorded
    nobody, so until attr-v3 a run carrying one stayed OPEN whoever declared it. A v3
    statement counts each as a judgement with its frozen decider and names, by
    declaration, those made by no person. A statement frozen before that carries no such
    record and renders exactly as it always did, so a filed run's content_hash holds.

    attr-v4 counts the rows of the organisation's own chart-of-accounts crosswalks the
    run's lines rested on (services/attribution_crosswalk.py), and names those added by
    no person. A statement frozen before that renders as it always did unless the run's
    own lines show a hop the organisation's table answered (`crosswalk_not_measured`). That,
    or a hop no row answered (`crosswalk_unresolved`), keeps a measured gap OPEN.
    """
    from .attribution_crosswalk import MAX_FROZEN_ROWS_PER_HOP, gap_clauses, without_frozen_author
    item = "Reviewer identity"
    expected_by = "ISSA 5000 / ISAE 3410 — who made each judgement"
    why_not = _attribution_unusable(attribution)
    if why_not:
        return {"item": item, "expected_by": expected_by,
                "why_absent": f"NOT MEASURED for this run: {why_not}.",
                "what_would_close_it": f"Recompute the run, which freezes who made each "
                                       f"judgement it rests on (crosswalk rows: up to "
                                       f"{MAX_FROZEN_ROWS_PER_HOP} per hop)."}
    total = attribution["judgements"]
    named = attribution["by_a_named_person"]
    impersonal = attribution["by_an_impersonal_credential"]
    engine = attribution["by_the_engine"]
    unknown = attribution["no_actor_recorded"]
    xw = gap_clauses(attribution, crosswalk_not_measured, crosswalk_unresolved)
    unresolved = xw.get("unresolved")
    # Rows the run's lines do not name the author of are worded by `xw`, not as records
    # made before the platform captured who made them: the table did capture it.
    unknown_other = max(0, unknown - without_frozen_author(attribution))
    nc = attribution["not_captured"]
    uncaptured = nc["activities"]
    by_record = [{k: r.get(k) for k in ("record", "label", "judgements", "by_a_named_person",
                                        "by_an_impersonal_credential", "by_the_engine",
                                        "no_actor_recorded")}
                 for r in (attribution.get("by_record") or []) if r.get("judgements")]
    counts_declarations, declarations_naming_no_person = _activity_declarations(attribution)
    live_only = attribution.get("measured_live_only") or []
    basis = (" Measured on the judgements this run rests on, frozen when it was computed: "
             "Scope 3 screens and entity assertions from the run's own frozen copies"
             + (" and activity declarations from its own lines" if counts_declarations
                else "")
             + xw["basis"]
             + ", which carry their decider; bindings, dispositions and the consolidation "
             "approach have no per-row frozen copy, so their decider was captured into this "
             "statement at computation.")
    if live_only and all(r.get("why") for r in live_only):
        groups = {}
        for r in live_only:
            groups.setdefault(r.get("why"), []).append(r.get("label"))
        basis += (" Measured live under current_state rather than here: "
                  + "; ".join(f"{'; '.join(labels)} ({why})" for why, labels in groups.items())
                  + ".")
    elif live_only:
        basis += (f" Made only after a run, and so measured live under current_state "
                  f"rather than here: {'; '.join(r.get('label') for r in live_only)}.")
    disclosure = _issuance_sentence(attribution)
    common = {"judgements_by_record": by_record,
              "credential_issuance": attribution.get("credential_issuance"),
              "frozen_at": attribution.get("frozen_at")}
    if crosswalk_not_measured:
        common["not_measured_for_this_run"] = [crosswalk_not_measured]
    common.update({"unresolved_chart_of_accounts_hops": unresolved} if unresolved else {})

    if total == 0 and uncaptured == 0 and not crosswalk_not_measured and not unresolved:
        return {"item": item, "expected_by": expected_by,
                "why_absent": "NOT APPLICABLE to this run: it rests on no human judgement "
                              "— no binding by a person, disposition, Scope 3 screen or "
                              "boundary declaration — so there is none to attribute." + basis,
                "what_would_close_it": "Not applicable.", **common}

    if impersonal or engine or unknown or uncaptured or crosswalk_not_measured or unresolved:
        why = (f"OPEN on this run, and measured: {named} of {total} judgements it rests on "
               f"name the individual who made them.")
        if unknown_other:
            why += (f" {unknown_other} name no actor at all — made before the platform "
                    f"captured who made them (a binding a person made before the journal "
                    f"existed counts here), and not back-filled: inventing a decider for a "
                    f"filed run is the answer this gap exists to refuse.")
        if impersonal:
            why += (f" {impersonal} were made with a credential that names no person — "
                    f"the tenant's shared organisation key, or a token issued to a firm "
                    f"rather than an individual. Reporting those as a reviewer would "
                    f"record an ORGANISATION as though it were a person, which is the "
                    f"misleading answer this gap was kept open to avoid.")
        if engine:
            why += (f" {engine} were written by the engine — a machine, such as the demo "
                    f"seed, not a credential and not a person, so nobody made them.")
        if declarations_naming_no_person:
            why += (" By declaration, the activity declarations naming no person: "
                    + "; ".join(declarations_naming_no_person) + ".")
        why += xw["why"]
        if uncaptured:
            why += (f" {uncaptured} activities in this run carry a preparer-declared scope, "
                    f"GHGP category or entity attribution, and the platform does not "
                    f"record who declares those at all.")
        remedy = []
        if unknown_other:
            remedy.append("Nothing, for judgements already recorded without an actor: "
                          "the information was never captured.")
        if impersonal:
            remedy.append("For future judgements, have people act under their own user "
                          "credential rather than the shared organisation key.")
        if engine:
            remedy.append("Have a person make, or re-make, the judgements the engine "
                          "wrote.")
        if declarations_naming_no_person:
            remedy.append("Re-declare those activity declarations under a person's own "
                          "credential and recompute: the next run freezes who made each. "
                          "One declared before deciders were recorded is never back-filled.")
        if uncaptured:
            remedy.append("An append-only declaration journal recording who declares an "
                          "activity's scope, GHGP category and entity — not built.")
        remedy.extend(xw["remedy"])
        return {"item": item, "expected_by": expected_by,
                "why_absent": why + disclosure + basis,
                "closed_from": attribution.get("earliest_attributed_at"),
                "decisions_naming_a_person": named,
                "decisions_naming_no_person": impersonal + engine + unknown,
                "activity_declarations_not_captured": uncaptured,
                "what_would_close_it": " ".join(remedy), **common}

    kinds = ", ".join(f"{r['judgements']} {r['label']}" for r in by_record)
    return {"item": item, "expected_by": expected_by,
            "why_absent": f"CLOSED, and measured on this run: all {total} judgements it "
                          f"rests on ({kinds}) name the INDIVIDUAL who made them, none of "
                          f"them is the tenant's shared key, an impersonal token or the "
                          f"engine, and no activity in it carries a declaration whose "
                          f"decider goes unrecorded." + disclosure + basis,
            "closed_from": attribution.get("earliest_attributed_at"),
            "decisions_naming_a_person": named,
            "what_would_close_it": "Already closed.", **common}


def _evidence_gaps(coverage: Optional[dict] = None,
                   attribution: Optional[dict] = None,
                   *crosswalk: Optional[dict]) -> list:
    """What an ISAE 3410 / ISSA 5000 file expects that this platform cannot produce.

    Named explicitly, with the reason and the change that would close each. A pack
    that silently omitted these would read as complete to the one reader who most
    needs to know it is not.

    A gap marked CLOSED is now MEASURED against this run, not asserted. The override-log
    gap said "CLOSED — journals every binding decision" while the automatic binding path
    wrote nothing, so an inventory with an empty journal carried a written statement that
    its audit trail was complete. Claiming a control exists is exactly the failure this
    list was built to prevent, and the list was committing it.
    """
    return [
        _identity_gap(attribution, *crosswalk),
        _journal_gap(
            coverage, "Override log with before/after values",
            "Audit trail of changes to the mapping",
            "services/mapping_audit.py journals every binding decision append-only "
            "with from_factor_id and to_factor_id; see section 12 and "
            "GET /mappings/audit."),
        _journal_gap(
            coverage, "Reviewer timestamp",
            "When each judgement was made",
            "Every journalled decision carries `at`, and GET /mappings/audit/as_at "
            "answers what an activity was bound to at a given moment."),
        {
            "item": "GL account and cost centre per transaction",
            "expected_by": "Reconciliation of the inventory to the financial ledger",
            "why_absent": "ActivityRecord carries no financial coding fields; ingestion "
                          "is CSV with a fixed canonical schema.",
            "what_would_close_it": "Financial coding columns on the activity plus an "
                                   "ingestion path that populates them.",
        },
        {
            "item": "Reconciliation to trial balance",
            "expected_by": "Tying spend-based activity to the accounts it came from",
            "why_absent": "Follows from the above — with no GL coding there is nothing "
                          "to reconcile against.",
            "what_would_close_it": "GL coding, plus a ledger import to reconcile to.",
        },
        {
            "item": "Restatement log",
            "expected_by": "Prior-period adjustments and their triggers",
            "why_absent": "Base-year recalculation and boundary difference are computed "
                          "ON DEMAND between two runs (services/boundary.py) rather than "
                          "journalled as events, so there is no standing log to attach. "
                          "Compare any two runs to obtain the same information.",
            "what_would_close_it": "Persisting each recalculation verdict as an event "
                                   "when it is first determined.",
        },
    ]


def _hash_over(sections: dict, keys, run_id: int, extra=None,
               extra_key: str = "evidence_gaps") -> str:
    """SHA-256 over a named subset of the pack — never over its generation time.

    `generated_at` is excluded deliberately: a hash that moved every time the pack was
    rendered could not verify anything, which is the whole purpose of stamping it.
    """
    payload = {"v": _pack_version(sections), "run": run_id,
               "sections": {k: sections[k] for k in keys if k in sections}}
    if extra is not None:
        payload[extra_key] = extra
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _content_hash(sections: dict, gaps: list, run_id: int) -> str:
    """The stamp an assuror can hold the RUN to.

    Covers only sections derived from frozen run state, so it is stable for the life of
    the run: two calls years apart return the same value, but for the freeze of the run's
    reporting period, which section 2 states and which happens once. See _FROZEN_SECTIONS
    for why the other four are excluded.
    """
    return _hash_over(_as_computed(sections), _FROZEN_SECTIONS, run_id, extra=gaps)


def _as_computed(sections: dict) -> dict:
    """The sections as content_hash reads them: whether the run still matches the CURRENT
    data, or the boundary declared now, is not part of what it froze.

    Sections 7 and 10 state it, so any row uploaded, voided or re-mapped after a run moved
    the stamp of the run already filed, which the pack says nothing done after it does
    (evp-v8). The pack SERVES what is true now, a stale run that is not ready; the stamp
    reads the three answers as they were when the run was computed over the data it matched:
    `stale` false, the reproducibility check passed, and `ready` from the checks. The check on
    today's boundary is left out of it altogether: it is in section 10 only where it fails. So
    is the one on an entity's days, where the run was never asked.
    So a run nothing has happened to is stamped as it always was, and any other as before it
    happened.
    """
    from .assurance import BOUNDARY_CHECK
    from .boundary_days import DAYS_CHECK, NOT_ASKED
    stale = sections.get("7_completeness_controls", {}).get("stale") is True
    ready = sections.get("10_readiness_and_standard", {})
    checks = [c for c in ready.get("checks", []) if c["check"] != BOUNDARY_CHECK
              and not (c["check"] == DAYS_CHECK and NOT_ASKED in c["detail"])]
    if not stale and len(checks) == len(ready.get("checks", [])):
        return sections
    if stale:
        sections = {**sections, "7_completeness_controls": dict(
            sections["7_completeness_controls"], stale=False)}
        checks = [dict(c, **{"pass": True, "detail": "stale=False"})
                  if c["check"] == "reproducibility" else c for c in checks]
    return {**sections, "10_readiness_and_standard": dict(
        ready, checks=checks, ready=all(c["pass"] for c in checks))}


def _current_state_hash(sections: dict, run_id: int,
                        current_state: Optional[dict] = None) -> str:
    """The stamp over what the CATALOGUE says today.

    Expected to move: it changes when a factor is edited, an activity re-mapped or the
    journal appended to. Comparing it between two packs for one run is how an assuror
    sees that something moved underneath a filed figure — which is the reason those
    sections are in the pack at all. A release that words those sections differently moves
    it too, over records nobody touched, and hash_note says so. It also covers
    `current_state`: everything the pack MEASURES NOW (who made each judgement as the
    records stand, the journal's coverage, whether the boundary has been edited since the
    run) — stamped, but by the stamp that is supposed to move.
    """
    return _hash_over(sections, _CURRENT_STATE_SECTIONS, run_id, extra=current_state,
                      extra_key="current_state")


def build_evidence_pack(db: Session, run: CalculationRun, *,
                        max_lines: int = DEFAULT_MAX_LINES,
                        uncertainty_iterations: int = 10_000) -> dict:
    """The full working-paper file for one immutable run, hash-stamped.

    TWO STAMPS, because the pack contains two kinds of thing.

    `content_hash` covers the sections derived from frozen run state. It is stable for the
    life of the run: two calls years apart agree, because a run cannot change, so a
    mismatch means the pack is not of that run. One act after the run moves it, once: the
    freezing of its reporting period, which section 2 states.

    `current_state_hash` covers the sections that deliberately describe the CURRENT
    catalogue — the factor register, transaction detail, live mapping status and the
    org-wide journal. Those belong in the pack: seeing that a factor was edited under a
    filed run is exactly what an assuror is looking for. But they move, and a single hash
    over both meant an edit to the catalogue moved the stamp of an immutable run, so an
    assuror comparing two packs could not tell "this is a different run" from "somebody
    renamed a factor".
    """
    from ..reports.summary import summary
    from .calc import _utcnow_iso

    from .attribution import judgement_attribution
    from .assurance import BOUNDARY_CHECK
    from .boundary import boundary_edited_since_run
    from .gap_remedies import gap_remedies, statement_and_gaps
    from .ghgp import scope3_completeness
    from .screening import completeness as screening_completeness

    org = db.get(Organisation, run.organisation_id)
    summary_payload = summary(db, organisation_id=run.organisation_id, run_id=run.id)
    # LIVE by design (B7), so it is lifted out of the frozen section 9 and reported under
    # current_state instead.
    boundary_drift = boundary_edited_since_run(db, run)
    # Each gate as the run was filed under it, with the call that clears each text beside it.
    scope3_gate = scope3_completeness(db, run, as_computed=True)
    s9_gates = _s9_gates(db, run, summary_payload)
    screening_gate = screening_completeness(db, run, as_computed=True)

    sections = {
        "1_inventory_statement": _s1_inventory_statement(db, run),
        "2_reporting_period": _s2_reporting_period(db, run),
        "3_organisational_boundary": _s3_organisational_boundary(db, run),
        "4_transaction_detail": _s4_transaction_detail(db, run, max_lines),
        "5_factor_register": _s5_factor_register(db, run),
        "6_mapping_decisions": _s6_mapping_decisions(db, run, max_lines),
        "7_completeness_controls": _s7_completeness_controls(
            db, run, summary_payload, scope3_gate),
        "8_data_quality_and_uncertainty": _s8_data_quality_and_uncertainty(
            db, run, summary_payload, uncertainty_iterations),
        "9_methodology": _s9_methodology(run, summary_payload, s9_gates),
        "10_readiness_and_standard": _s10_readiness_and_standard(db, run),
        "11_screening_register": _s11_screening_register(screening_gate),
        "12_mapping_audit": _s12_mapping_audit(db, run),
    }
    # EVERY MEASURED GAP READS WHAT THE RUN FROZE. The three gaps that are measured rather
    # than stated — reviewer identity, the override log, the reviewer timestamp — are
    # inside content_hash, and were measured LIVE: a disposition, a re-map, a Scope 3
    # screen for another period or the opinion on this very run each moved the stamp of a
    # run that had not changed. They now read `attribution_statement`, frozen when the run
    # was computed; a run that predates it reads NOT MEASURED.
    # Rows an attr-v3 statement cannot count, and hops no row answered: read from the lines.
    statement, gaps = statement_and_gaps(db, run, _evidence_gaps)

    # What the pack MEASURES NOW: the same questions, against the records as they stand.
    # Shown, because an assuror needs to see what has changed since the run — and stamped
    # by current_state_hash, which is expected to move, never by content_hash.
    from ..models import ActivityRecord, MappingAuditEvent
    from .activity_void import live, voided_since
    _bound = {a for (a,) in db.query(ActivityRecord.id).filter(
        ActivityRecord.organisation_id == run.organisation_id, live(),
        ActivityRecord.factor_id.isnot(None)).all()}
    _journalled = {a for (a,) in db.query(MappingAuditEvent.activity_id).filter(
        MappingAuditEvent.organisation_id == run.organisation_id).distinct().all()
        if a in _bound}
    current_state = {
        "judgement_attribution": judgement_attribution(db, run.organisation_id),
        "journal_coverage": {
            "bound_activities": len(_bound),
            "journalled_activities": len(_journalled),
            "unjournalled_activities": len(_bound) - len(_journalled),
            "note": "Measured NOW on this organisation's bound activities.",
        },
        "boundary_drift": boundary_drift,
        "note": "Measured NOW, so expected to change, and covered by current_state_hash — "
                "never by content_hash. Includes the judgements that only exist after a "
                "run (an assuror's findings, their resolution, the opinion) and any "
                "judgement re-made since this run was computed.",
    }
    # Activities this run covers that were voided since: said here, in the header below and
    # in the stamp's note, and only of a run that has one.
    voids = [{"activity_id": a.id, "voided_at": a.voided_at} for a in voided_since(db, run)]
    void_note = None
    if voids:
        current_state["activities_voided_since"] = voids
        n, named = len(voids), ", ".join(str(v["activity_id"]) for v in voids[:20])
        named += f" and {n - 20} more" if n > 20 else ""
        void_note = (
            f"{'activity' if n == 1 else 'activities'} {named}, which this run covers, "
            f"{'was' if n == 1 else 'were'} voided after it was computed: no later run "
            f"counts {'it' if n == 1 else 'them'}, and this run's figures stay as they were "
            f"computed (GET /activities says who voided each, when and why)")
    scope3_since = _scope3_since(scope3_gate, summary_payload)
    if scope3_since:
        current_state["scope3_blockers_since"] = scope3_since
    remedies = _remedies([("7_completeness_controls", scope3_gate),
                          *(("9_methodology", g) for g in s9_gates.values()),
                          ("11_screening_register", screening_gate)]
                         ) + gap_remedies(db, run, gaps, statement, _evidence_gaps)
    pool = biogenic_pool(db, run)
    if pool.undetermined_lines:
        remedies.append({"section": "1_inventory_statement", "says": pool.reason,
                         "remedy": pool_remedy(db, run)})
    if remedies:
        current_state["remedies"] = remedies
    stale = sections["7_completeness_controls"]["stale"] is True
    stale_note = None
    if stale:
        current_state["run_is_stale"] = True
        stale_note = ("the activity data this run covers is no longer what it was computed "
                      "from (a row was added, voided, erased, re-mapped or re-declared): its "
                      "figures stay as they were computed, and sections 7 and 10 say it is "
                      "stale")

    boundary_checked = any(c["check"] == BOUNDARY_CHECK
                           for c in sections["10_readiness_and_standard"]["checks"])

    pack = {
        "pack": {
            "pack_version": _pack_version(sections),
            "run_id": run.id,
            "organisation": {"id": org.id if org else run.organisation_id,
                             "name": org.name if org else None},
            "content_hash": _content_hash(sections, gaps, run.id),
            "current_state_hash": _current_state_hash(sections, run.id, current_state),
            "generated_at": _utcnow_iso(),
            "hash_note": "TWO stamps, because the pack contains two kinds of thing. "
                         "content_hash covers the sections derived from FROZEN run state "
                         f"({', '.join(_FROZEN_SECTIONS)}) plus the evidence-gap list: it "
                         "is stable for the life of the run but for one act, the freezing "
                         "of its reporting period, which section 2 states; any other "
                         "mismatch means the pack is not of that run. Every gap in that list "
                         "that is MEASURED reads what the run froze. "
                         "current_state_hash covers the sections "
                         f"describing the catalogue TODAY ({', '.join(_CURRENT_STATE_SECTIONS)}) "
                         "and the current_state block (judgements, journal coverage, "
                         "boundary drift, the Scope 3 statement and the call that clears "
                         "each blocker or warning, as they stand now): "
                         "it is EXPECTED to move when a factor is edited, an activity "
                         "re-mapped or the journal appended to, and comparing it between "
                         "two packs for one run is how you see that something moved "
                         "underneath a filed figure. It also moves when a later version of "
                         "this platform describes the same records differently, so a move "
                         "alone does not say that a record changed: compare the sections it "
                         "covers. generated_at is excluded from both — "
                         "a hash that moved on every render could verify nothing."
                         + (" This run is stale: the data under it changed after it was "
                            "computed, which is not a change to the run, so content_hash is "
                            "taken as it was computed. To derive it from this body, read "
                            "section 7's stale as false, and section 10's reproducibility "
                            "check as passed with detail stale=False and its ready as "
                            "whether every check then passes." if stale else "")
                         + (f" Section 10 lists the check {BOUNDARY_CHECK}, which asks about "
                            f"the boundary as it stands now and is not in content_hash: to "
                            f"derive the hash from this body, leave that check out and read "
                            f"ready as whether every other check passes."
                            if boundary_checked else ""),
            "hashed_sections": {"content_hash": list(_FROZEN_SECTIONS),
                                "current_state_hash": list(_CURRENT_STATE_SECTIONS)},
            "section_order": list(_SECTION_ORDER),
            # The FIRST thing a reader sees, so a live change does not hide in
            # current_state. Plain statements, empty when nothing has changed; derived from
            # current_state (stamped by current_state_hash), never part of content_hash.
            "changed_since_this_run": [d for d in (stale_note, boundary_drift, void_note,
                                                   *scope3_since) if d],
        },
        "sections": sections,
        "evidence_gaps": gaps,
        # The FROZEN measurements the gaps quote, in full (None for a run computed before
        # they were frozen). Inside content_hash through the gaps that read them.
        "journal_coverage": (statement or {}).get("journal_coverage"),
        "judgement_attribution": statement,
        "current_state": current_state,
        "note": "Assembled from the run's frozen state plus, where an assuror needs to "
                "see it, the CURRENT catalog and mapping state (sections 4, 5, 6, 12). "
                "This is the evidence an assuror "
                "works from; it is not an assurance opinion, and evidence_gaps names "
                "what this platform cannot currently supply.",
    }
    # A figure that is not finite (a run stored before services/finite.guard_run) is
    # served as null, so it is stamped as null: an assuror re-derives each stamp from the
    # body served. A pack with none is returned as built, its stamps exactly as before.
    from .finite import sanitise
    clean = sanitise(pack)
    if clean is not pack:
        clean["pack"]["content_hash"] = _content_hash(
            clean["sections"], clean["evidence_gaps"], run.id)
        clean["pack"]["current_state_hash"] = _current_state_hash(
            clean["sections"], run.id, clean["current_state"])
    return clean

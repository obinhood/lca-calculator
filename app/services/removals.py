"""GHG Protocol Land Sector and Removals Guidance (LSRG) — the removals gate.

Inventory removals are the org's OWN carbon removals within its boundary
(technological: DAC+storage, BECCS, enhanced weathering; land-based: afforestation,
soil carbon, biochar). They are reported SEPARATELY from gross emissions — never
netted into total_co2e — and are distinct from a purchased offset credit (CarbonCredit)
and from biogenic-CO2 flux.

This gate reads ONLY frozen run state (run columns + run_removal_lines) and, like the
Scope 3 and boundary gates, fails closed: a removal with no permanence/monitoring
basis, a removal also sold as a credit, an as_of that fabricates a zero, or a ledger
edited after filing all BLOCK the disclosure. Permanence is disclosed as recorded and
NEVER used to discount or credit — the engine refuses to overclaim durability.
"""
import json

from sqlalchemy.orm import Session
from .frozen import parse_detail


def _net_removals_kg(run) -> float:
    """Gross removals minus reversals booked this period (may be negative)."""
    if run.total_removals_co2e is None:
        return 0.0
    return run.total_removals_co2e - (run.removals_reversed_co2e or 0.0)


def removals_completeness(db: Session, run) -> dict:
    """Blockers + warnings for one run's inventory removals, from FROZEN state."""
    from ..models import RemovalRecord, RunRemovalLine, CarbonCredit
    from ..services.calc import _removals_fingerprint
    from .credit_identity import held_credit, recorded_as_sold, removal_hash_of

    # Scope to the run's period EXACTLY as compute_co2e's auto-detect does (calc.py),
    # so "does this run have removals it should have evaluated?" matches reality. Org-
    # wide here would false-flag a modern FY25 run as "legacy" merely because an FY24
    # removal exists in another period — and recompute could never clear it.
    # A VOIDED record is in no run (calc.py leaves it out the same way), so a run that
    # froze one no longer matches the ledger below (R5).
    rq = db.query(RemovalRecord).filter(RemovalRecord.organisation_id == run.organisation_id,
                                        RemovalRecord.voided_at.is_(None))
    if run.reporting_period_id is not None:
        rq = rq.filter(RemovalRecord.reporting_period_id == run.reporting_period_id)
    org_records = rq.all()

    # R1 — legacy: a run computed before the dimension existed, for a period that DOES
    # hold removal records. (No version + no in-period records = nothing to assess.)
    if not run.removals_lsrg_version:
        if org_records:
            return {"assessable": False,
                    "blockers": ["run predates the GHGP Land Sector & Removals dimension — "
                                 "recompute to produce a removals statement"],
                    "warnings": []}
        return {"assessable": True, "blockers": [], "warnings": [], "has_removals": False}

    blockers, warnings = [], []

    # R2 — false zero: the dimension was evaluated but an as_of excluded every record.
    if run.total_removals_co2e is None:
        blockers.append(f"the removals as_of {run.removals_as_of} excluded every removal record "
                        "although the org holds some — recompute with a valid as_of; a false zero "
                        "cannot be filed")
        return {"assessable": True, "blockers": blockers, "warnings": warnings}

    lines = db.query(RunRemovalLine).filter(RunRemovalLine.run_id == run.id).all()
    # The org's live credits by serial IDENTITY (credit_identity): 'PURO' and ' puro' are
    # one registry, as the register itself compares them.
    held = {}
    for c in (db.query(CarbonCredit.id, CarbonCredit.registry_key, CarbonCredit.serial_key)
              .filter(CarbonCredit.organisation_id == run.organisation_id,
                      CarbonCredit.voided_at.is_(None), CarbonCredit.serial_key.isnot(None))
              .order_by(CarbonCredit.id)):
        held.setdefault((c.registry_key, c.serial_key), c.id)

    for ln in lines:
        d = parse_detail(ln.details)
        # R3 — permanence: a land-based removal with no monitoring OR no reversal
        # accounting is not reportable (LSRG Ch.7). Technological is a warning (lower bar).
        if ln.removal_category == "land_based" and ln.record_kind == "removal":
            missing = [k for k in ("monitoring_method", "reversal_accounting")
                       if not (d.get(k) or "").strip()]
            if missing:
                blockers.append(f"land-based removal (record {ln.removal_record_id}) is missing "
                                f"{missing} — a land-based removal without monitoring and reversal "
                                f"accounting is not reportable (GHGP LSRG Ch.7)")
        # R4 — double count: the removed carbon must not ALSO be sold as a credit. A serial
        # it was sold under says it was sold, whatever the attribute_retained default says.
        rid, reg, ser = (ln.removal_record_id, d.get("credit_registry"),
                         d.get("credit_serial_if_sold"))
        if recorded_as_sold(d.get("attribute_retained"), ser):
            said = ("has attribute_retained=false" if d.get("attribute_retained") is False
                    else f"records the credit serial it was sold under ({reg} {ser}), "
                         f"whatever attribute_retained says")
            blockers.append(f"removal record {rid} {said} — the removed carbon was "
                            f"transferred/sold as a credit and cannot also be counted in the "
                            f"inventory (double claim). If it was not sold, void it (POST "
                            f"/removals/{rid}/void) and record it again")
        match = held_credit(held, reg, ser)
        if match is not None:
            blockers.append(f"removal record {rid} carries a credit serial ({reg} {ser}) that "
                            f"matches a carbon credit held by this org (credit id {match}) — "
                            f"the same tonne is claimed as both an inventory removal and a "
                            f"credit")

    # R5 — forgery: the live removals ledger was edited since the run froze it. The
    # fingerprint hashes attribute_retained + credit_serial too, so a POST-FILING SALE
    # (recording the removed tonne as also sold, to escape R4's frozen-detail reads)
    # moves the fingerprint and is caught here — recompute then trips R4.
    if run.removals_fingerprint:
        rem_as_of = run.removals_as_of
        included = [r for r in org_records
                    if rem_as_of is None or (r.as_of_date or "") <= rem_as_of]
        if _removals_fingerprint(included) != run.removals_fingerprint:
            blockers.append("the removals ledger changed since this run froze it — the run's "
                            "removals figure no longer matches; recompute")

    # R6 — flux is period-bound.
    if run.reporting_period_id is None:
        blockers.append("removals were evaluated but the run is not scoped to a reporting period — "
                        "a removal/sequestration flux is inherently period-bound")

    # Warnings (technological lower bar; missing durability metadata).
    for ln in lines:
        d = parse_detail(ln.details)
        if ln.removal_category == "technological" and ln.record_kind == "removal":
            if not (d.get("monitoring_method") or "").strip():
                warnings.append(f"technological removal (record {ln.removal_record_id}) has no "
                                f"monitoring_method recorded")
            if d.get("quantification_method") != "metered":
                warnings.append(f"technological removal (record {ln.removal_record_id}) is not "
                                f"metered ({d.get('quantification_method')}) — a lower-rigour basis")
        if d.get("expected_durability_years") is None:
            warnings.append(f"removal record {ln.removal_record_id} has no expected_durability_years "
                            f"— durability tier is unstated")
    # Records counted here that repeat one submission field for field: stored before a
    # replayed POST /removals was refused, so the migration could not tell a copy from a
    # second real removal and left both counted (6a0c3e1d9b42).
    counted, repeats = {ln.removal_record_id for ln in lines}, {}
    for r in org_records:
        if r.id in counted:
            repeats.setdefault(removal_hash_of(r), []).append(r.id)
    for ids in (sorted(v) for v in repeats.values() if len(v) > 1):
        warnings.append(f"removal records {', '.join(map(str, ids))} repeat one submission "
                        f"field for field and each is counted: if a copy was entered by "
                        f"mistake, void it (POST /removals/{ids[-1]}/void) and recompute")

    return {"assessable": True, "blockers": blockers, "warnings": sorted(set(warnings)),
            "has_removals": True,
            "gross_removals_kg": run.total_removals_co2e,
            "reversed_kg": run.removals_reversed_co2e or 0.0,
            "net_removals_kg": _net_removals_kg(run)}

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
from typing import Optional

from sqlalchemy.orm import Session
from . import remedies, run_integrity
from .frozen import parse_detail


def counted_by_as_of(records, as_of):
    """The removal records a run with this as-of counts, and those it cannot place:
    `(counted, undetermined)`. One rule for compute_co2e, which freezes the figure, and for
    R5 below, which re-derives the set the frozen fingerprint covers.

    Compared as DAYS (calc._parse_iso_date, which every range check uses): as text,
    '20250615' sorts after '2025-06-30' and '2025-07-15' before '20250630', and a row
    stored before POST /removals wrote the day YYYY-MM-DD may hold either spelling. A
    record with no as_of_date is its period's own, and counted; with no as-of, every
    record is. When a day cannot be read, whether it falls on or before the as-of cannot
    be determined: the record is not counted, and the gate blocks on it."""
    from .calc import _parse_iso_date
    if as_of is None:
        return list(records), []
    cutoff, counted, undetermined = _parse_iso_date(as_of), [], []
    for r in records:
        if not (r.as_of_date or "").strip():
            counted.append(r)
            continue
        day = _parse_iso_date(r.as_of_date)
        if day is None or cutoff is None:
            undetermined.append(r)
        elif day <= cutoff:
            counted.append(r)
    return counted, undetermined


def _net_removals_kg(run) -> float:
    """Gross removals minus reversals booked this period (may be negative)."""
    if run.total_removals_co2e is None:
        return 0.0
    return run.total_removals_co2e - (run.removals_reversed_co2e or 0.0)


def removals_completeness(db: Session, run, *, statement: bool = False) -> dict:
    """Blockers + warnings for one run's inventory removals, from FROZEN state.

    `statement=True` is for the removals STATEMENT itself (GET /reports/removals and its
    export), which publishes the run's gross and a net derived from it. That gross must
    be a sound measurement of the period — complete, non-empty and current against the
    data it covers (services.run_integrity) — or the net is a claim over missing or
    superseded figures; a partial run's statement was ready at 1,840 kg against a true
    3,540 kg. And it must be the gross of the boundary declared now: one corrected since
    the run moves the gross, and each removal, counted at its entity's share. Over either the
    gross is UNKNOWN, and the statement gives null for it and for the net
    (`run_integrity_blockers` says why). The frameworks that fold these removal blockers
    into their own list (ESRS E1, ISSB S2) ask the run's integrity and boundary
    themselves, so they leave it False.

    And the gross must have measured something: a run whose every record is a zero
    quantity computes a 0.0 gross, and a net after removals stated against it is a claim
    over nothing measured (`run_integrity.zero_quantity_gate`).
    """
    g = _removal_gates(db, run)
    # Sorted as served: the texts of one kind are listed together.
    g = {**remedies.served(g), "warnings": sorted(set(g["warnings"].served()))}
    if not statement:
        return g
    from .restated_removals import not_carried_warning
    from .run_integrity import boundary_gate, run_integrity_gate, zero_quantity_gate
    integrity = run_integrity_gate(db, run, label="reporting",
                                   quantity="the removals statement", select="run_id")
    edited = boundary_gate(db, run, label="reporting", quantity="the removals statement")
    if edited:
        integrity.append(edited)
    zero = zero_quantity_gate(db, run, label="reporting",
                              quantity="the removals statement")
    return {**g, "blockers": integrity + ([zero] if zero else [])
            + list(g.get("blockers", [])),
            "warnings": g["warnings"] + list(filter(None, [
                not_carried_warning(db, run), _left_out_warning(db, run)])),
            "run_integrity_blockers": integrity}


def _left_out_warning(db: Session, run) -> Optional[str]:
    """The statement's warning that its figures leave out removals recorded in the run's own
    period and dated after its last day. They were in no figure and in no text once one other
    removal was counted. The gate the evidence pack stamps does not have it: a run filed over
    such a record keeps its hash."""
    from ..models import ReportingPeriod
    from .calc import _parse_iso_date
    from .remedy_steps import out_of_reach, removals_in_reach
    if run.total_removals_co2e is None or run.reporting_period_id is None:
        return None                     # nothing was counted, and that is refused

    def left(r) -> tuple:
        return out_of_reach(db, db.get(ReportingPeriod, r.reporting_period_id))
    late, end = left(run)
    # One on no day that can be read is refused by name.
    ids = [r.id for r in late if _parse_iso_date(r.as_of_date)]
    if not ids:
        return None
    again = run_integrity.recompute_remedy(
        db, run, select="run_id", clears=lambda r: not left(r)[0],
        first=removals_in_reach(db, run))
    s, are, them = ("", "is", "it") if len(ids) == 1 else ("s", "are", "them")
    return (f"removal record{s} {remedies.named(ids)} {are} of this reporting period and dated "
            f"after its last day, {end}, so no run of it counts {them} and this statement leaves "
            f"{them} out. {again}")


def _removal_gates(db: Session, run) -> dict:
    from ..models import RemovalRecord, RunRemovalLine, CarbonCredit
    from ..services.calc import _removals_fingerprint
    from .remedy_steps import removals_in_reach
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

    blockers, warnings = remedies.GateTexts(), remedies.GateTexts()
    again = remedies.Recompute(db, run, _removal_gates)

    def recompute(key, first=None):
        return again(key, first, select="run_id")

    # R1 — legacy: a run computed before the dimension existed, for a period that DOES
    # hold removal records. (No version + no in-period records = nothing to assess.)
    if not run.removals_lsrg_version:
        if org_records:
            blockers.refuse(
                "legacy", "run predates the GHGP Land Sector & Removals dimension, so it has no "
                          "removals statement",
                lambda: recompute("legacy"))
            return {"assessable": False, "blockers": blockers, "warnings": warnings}
        return {"assessable": True, "blockers": blockers, "warnings": warnings,
                "has_removals": False}

    for r in counted_by_as_of(org_records, run.removals_as_of)[1]:
        blockers.append(f"removal record {r.id} is not counted: its as_of_date "
                        f"{r.as_of_date!r} is not a readable day, so whether it falls on or "
                        f"before the removals as-of {run.removals_as_of} cannot be "
                        f"determined — void it (POST /removals/{r.id}/void) and record it "
                        f"again with the day written YYYY-MM-DD")

    # R2 — false zero: the dimension was evaluated but an as_of excluded every record.
    if run.total_removals_co2e is None:
        blockers.refuse(
            "none counted", f"the removals as_of {run.removals_as_of} excluded every removal "
                            f"record although the org holds some — a false zero cannot be filed",
            lambda: recompute("none counted", removals_in_reach(db, run)))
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
        included = counted_by_as_of(org_records, run.removals_as_of)[0]
        if _removals_fingerprint(included) != run.removals_fingerprint:
            blockers.refuse(
                "ledger", "the removals ledger changed since this run froze it — the run's "
                          "removals figure no longer matches",
                lambda: recompute("ledger"))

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
        key = f"copies {ids}"
        warnings.refuse(
            key, f"removal records {', '.join(map(str, ids))} repeat one submission field for "
                 f"field and each is counted",
            lambda key=key, ids=ids: recompute(key, (
                f"if a copy was entered by mistake, void it (POST /removals/{ids[-1]}/void, "
                f"with a reason)")))

    return {"assessable": True, "blockers": blockers, "warnings": warnings,
            "has_removals": True,
            "gross_removals_kg": run.total_removals_co2e,
            "reversed_kg": run.removals_reversed_co2e or 0.0,
            "net_removals_kg": _net_removals_kg(run)}

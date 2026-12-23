"""Turning a supplier's PACT footprint into primary data in our own inventory.

This is where the exchange pays off, and the design decision that makes it cheap
is to change NOTHING in the calculation engine. A received PCF is materialised as
an ordinary ``EmissionFactor`` carrying ``method_type="supplier_specific"``, and
every existing mechanism then applies to it unmodified:

  * ``services/dq.py`` maps supplier_specific to reliability 1 — the BEST pedigree
    score, against 5 for spend_based — so the line's lognormal sigma narrows and
    the Monte Carlo interval tightens without a line of new uncertainty code.
  * the primary-data share in the summary counts it automatically.
  * the GWP-vintage guard, the unit conversion, the boundary metadata, the frozen
    per-line lineage and the evidence pack all behave as they do for any factor.

Forking `compute_co2e` to special-case supplier footprints would have duplicated
all of that and then drifted from it.

THREE REFUSALS, because a factor is a live input to every future run:

1. A DECLARED UNIT WE CANNOT CONVERT IS NOT MATERIALISED. PACT's unit vocabulary
   is not ours; each is mapped explicitly and an unmapped one refuses. Guessing a
   mapping is an order-of-magnitude error waiting to happen, and it would be
   invisible — the number would simply be wrong.

2. A GWP SET WE DO NOT SUPPORT IS NOT MATERIALISED. The engine's gwp_mismatch
   guard compares the run's set against the factor's; a factor carrying an
   unrecognised set would slip past it, silently mixing AR5 and AR6 in one total.

3. A DEPRECATED FOOTPRINT IS NOT MATERIALISED. Under v3 a Deprecated PCF has been
   superseded by its author. Turning one into a live factor would put a figure the
   supplier has withdrawn into next year's inventory.

AND A FACTOR MINTED BEFORE ITS FOOTPRINT WAS SUPERSEDED PRICES NOTHING NEW. Refusing at
materialisation alone left the factor minted from the old footprint usable: bound by
POST /pact/factors/{id}/bind, by POST /mappings/{id}/override, by approving a suggestion
made while it was Active, and automatically by an upload's exact match, since the
resolver excluded only catalogue supersession (`supersedes_id`), which PACT never sets.
`withdrawn_footprint` is the one rule every one of those paths asks, and
`usable_factor_clause` is the same rule in SQL for the resolver. A line bound while the
footprint was Active is released for review (`release_withdrawn_bindings`) rather than
left to price every later run with the withdrawn figure as best-pedigree primary data.
"""
import json
from typing import Optional

from sqlalchemy import exists, func, literal, or_
from sqlalchemy.orm import Session

from ..models import EmissionFactor, ProductFootprint
from .gwp import SUPPORTED_GWP_SETS

# PACT declared units -> the unit strings this engine's converter understands.
# Verified against services/units.convert rather than assumed: "square meter" maps
# to "m**2" because the bare "m2" form is not dimensionally understood by pint,
# and a factor whose unit only ever matches itself silently stops converting.
DECLARED_UNIT_MAP = {
    "kilogram": "kg",
    "liter": "L",
    "cubic meter": "m3",
    "kilowatt hour": "kWh",
    "megajoule": "MJ",
    "ton kilometer": "tkm",
    "square meter": "m**2",
    "hour": "hour",
    "megabit second": "Mb*s",
    # A count, not a physical dimension: pint cannot convert it to anything else,
    # so an activity must be recorded in exactly this unit to match. That is
    # correct behaviour — "3 pieces" and "3 kg" are not interchangeable — but it
    # is disclosed rather than left to be discovered.
    "piece": "piece",
}

DIMENSIONLESS_UNITS = {"piece"}

# A PACT PCF is cradle-to-gate by definition of the methodology.
PACT_LCA_BOUNDARY = "cradle_to_gate"
PACT_FACTOR_SOURCE = "PACT"


def _gwp_set_from(doc_factors) -> Optional[str]:
    """The GWP vintage a PCF was characterised with, e.g. ['AR6'] -> 'AR6'."""
    if not isinstance(doc_factors, list):
        return None
    for raw in doc_factors:
        if isinstance(raw, str) and raw.strip().upper() in SUPPORTED_GWP_SETS:
            return raw.strip().upper()
    return None


def _year_from(iso: Optional[str]) -> Optional[int]:
    """The vintage year, from the reference period END — the latest activity data.

    Drives the temporal pedigree indicator, so it must reflect how recent the
    supplier's data actually is, not when we happened to import it.
    """
    if not isinstance(iso, str) or len(iso) < 4 or not iso[:4].isdigit():
        return None
    return int(iso[:4])


def materialisation_verdict(db: Session, row: ProductFootprint) -> dict:
    """Whether a held footprint can become a factor, and what that factor would be.

    Separated from the act of creating one so a caller can see the answer — and
    the reason for a refusal — without writing anything.
    """
    problems = []

    if row.status == "Deprecated":
        problems.append(
            "the footprint is Deprecated: its author has superseded it, and "
            "materialising it would put a withdrawn figure into a future inventory")

    unit = DECLARED_UNIT_MAP.get(row.declared_unit)
    if unit is None:
        problems.append(
            f"declared unit {row.declared_unit!r} has no mapping to this engine's unit "
            f"vocabulary. Guessing one is an order-of-magnitude error that would be "
            f"invisible in the result; supported: {sorted(DECLARED_UNIT_MAP)}")

    try:
        doc = json.loads(row.document)
    except (ValueError, TypeError):
        doc = {}
    cf = doc.get("pcf") or {}
    gwp_set = _gwp_set_from(cf.get("ipccCharacterizationFactors"))
    if gwp_set is None:
        problems.append(
            f"the footprint's ipccCharacterizationFactors "
            f"({cf.get('ipccCharacterizationFactors')!r}) is not a GWP set this engine "
            f"supports {list(SUPPORTED_GWP_SETS)}. The run's GWP-mismatch guard "
            f"compares vintages, and an unrecognised one would slip past it — mixing "
            f"AR5 and AR6 inside a single total")

    value = row.kg_co2e_per_unit_excl_biogenic
    if value is None:
        problems.append("no per-unit figure could be derived from the footprint")
    elif value < 0:
        problems.append(
            "the per-unit figure is negative; a negative factor would net a removal "
            "into the gross total. Removals belong in RemovalRecord, reported separately")

    year = _year_from(row.reference_period_end)
    geography = row.geography_value or "Global"

    return {
        "can_materialise": not problems,
        "problems": problems,
        "factor_preview": None if problems else {
            "source": PACT_FACTOR_SOURCE,
            "version": row.pf_id,
            "unit": unit,
            "value": value,
            "gwp_set": gwp_set,
            "year": year,
            "geography": geography,
            "method_type": "supplier_specific",
            "lca_boundary": PACT_LCA_BOUNDARY,
            "dimensionless": row.declared_unit in DIMENSIONLESS_UNITS,
        },
    }


def materialise(db: Session, row: ProductFootprint, *,
                category: Optional[str] = None,
                subcategory: Optional[str] = None) -> dict:
    """Create (or return) the emission factor for a held footprint.

    Idempotent by (source, version): the PACT id is the factor's version, so
    materialising twice returns the same factor rather than minting a duplicate
    that would split a portfolio across two identical rows.
    """
    verdict = materialisation_verdict(db, row)
    if not verdict["can_materialise"]:
        return {"materialised": False, "problems": verdict["problems"],
                "reason": "; ".join(verdict["problems"])}

    p = verdict["factor_preview"]
    # Scoped to the importing tenant: two buyers of the same supplier legitimately
    # hold the same pf_id, and an unscoped check would hand the second one the
    # first one's private row instead of minting their own.
    existing = db.query(EmissionFactor).filter(
        EmissionFactor.source == PACT_FACTOR_SOURCE,
        EmissionFactor.version == row.pf_id,
        EmissionFactor.organisation_id == row.organisation_id).first()
    if existing is not None:
        return {"materialised": False, "idempotent": True, "factor_id": existing.id,
                "pf_id": row.pf_id,
                "reason": "a factor already exists for this footprint id"}

    factor = EmissionFactor(
        # A supplier's PCF is commercially confidential and usually under NDA. It is
        # the tenant who received it who may read it, nobody else.
        organisation_id=row.organisation_id,
        source=p["source"], version=p["version"],
        geography=p["geography"], year=p["year"],
        # The category defaults to the supplier's product name so the factor is
        # recognisable in a review queue; a caller who knows the buyer-side
        # category can supply it.
        category=(category or (row.product_name or "supplier_product")).strip().lower(),
        subcategory=(subcategory or row.company_name or "").strip(),
        unit=p["unit"], gwp_set=p["gwp_set"], value=p["value"],
        method_type="supplier_specific", lca_boundary=PACT_LCA_BOUNDARY)
    db.add(factor)
    db.commit()
    db.refresh(factor)

    return {
        "materialised": True, "factor_id": factor.id, "pf_id": row.pf_id,
        "factor": {
            "id": factor.id, "source": factor.source, "version": factor.version,
            "category": factor.category, "subcategory": factor.subcategory,
            "unit": factor.unit, "value": factor.value, "gwp_set": factor.gwp_set,
            "year": factor.year, "geography": factor.geography,
            "method_type": factor.method_type, "lca_boundary": factor.lca_boundary,
        },
        "effect": {
            "method_type": "supplier_specific",
            "pedigree_reliability": 1,
            "note": "Binding an activity to this factor moves its calculation method "
                    "from average_data or spend_based to supplier_specific. That is "
                    "the BEST pedigree reliability score (1, against 5 for "
                    "spend_based), so the line's lognormal sigma narrows, the Monte "
                    "Carlo interval tightens, and the primary-data share rises — all "
                    "through the existing machinery, with no special case in the "
                    "calculation engine.",
        },
        "dimensionless_unit_note": (
            f"The declared unit {row.declared_unit!r} is a count, not a physical "
            f"dimension. An activity must be recorded in exactly '{p['unit']}' to "
            f"match it; no conversion is possible to or from any other unit."
        ) if p["dimensionless"] else None,
    }


def bind_activities(db: Session, organisation_id: int, factor_id: int,
                    activity_ids: list, *, actor=None, actor_user_id=None) -> dict:
    """Bind activities to a materialised supplier factor: all of them, or none. Any
    activity that is not this organisation's, or whose unit cannot convert to the
    footprint's, is returned in `skipped` with why, and nothing is bound.

    An explicit, per-activity decision — never an automatic match on product name.
    The buyer knows which of their purchases the supplier's product actually is;
    a fuzzy match would put someone else's footprint on their line and there would
    be nothing in the result to reveal it.
    """
    from ..models import ActivityRecord

    from ..models import factor_visible_to
    factor = db.query(EmissionFactor).filter(
        EmissionFactor.id == factor_id,
        factor_visible_to(organisation_id)).first()
    if factor is None or factor.source != PACT_FACTOR_SOURCE:
        # Same answer whether the id is absent, someone else's, or not a PACT row —
        # a distinguishable response would be an existence oracle over the table.
        return {"bound": 0, "reason": "factor_id is not a materialised PACT factor"}
    # The footprint first: a withdrawn figure refuses the whole batch, whatever the units.
    withdrawn = withdrawn_footprint(db, factor)
    if withdrawn is not None:
        return {"bound": 0, "activity_ids": [], "skipped": [], "withdrawn": withdrawn,
                "reason": f"nothing was bound: {withdrawn['reason']}"}

    # ALL OR NOTHING: every activity is checked before any is bound. The buyer named
    # these purchases as this supplier's product; binding some leaves that decision half
    # made under a 200, and each binding is a reviewer decision the evidence pack counts.
    from .units import convert, UnitConversionError
    chosen, skipped = [], []
    for aid in activity_ids:
        a = db.query(ActivityRecord).filter(
            ActivityRecord.id == aid,
            ActivityRecord.organisation_id == organisation_id).first()
        if a is None:
            skipped.append({"activity_id": aid, "reason": "not found for this organisation"})
            continue
        # The unit must be convertible NOW, at bind time, rather than failing later
        # inside a run where it becomes an excluded row in a coverage counter.
        try:
            convert(a.quantity if a.quantity is not None else 1.0, a.unit, factor.unit)
        except UnitConversionError as exc:
            skipped.append({"activity_id": aid,
                            "reason": f"unit {a.unit!r} cannot convert to the "
                                      f"footprint's {factor.unit!r}: {exc}"})
            continue
        chosen.append(a)
    if skipped:
        return {"bound": 0, "activity_ids": [], "skipped": skipped,
                "reason": f"nothing was bound: {len(skipped)} of the "
                          f"{len(activity_ids)} activities named cannot be bound to this "
                          f"footprint (see skipped). Name only the others, or fix these "
                          f"first."}
    from .mapping_audit import record as _audit
    bound = []
    for a in chosen:
        prev_factor, prev_status = a.factor_id, a.mapping_status
        a.factor_id = factor.id
        a.mapping_status = "overridden"
        a.mapping_basis = "exact"
        a.mapping_confidence = 1.0
        # `pact_bound` is one of the three actions the evidence pack counts as a
        # REVIEWER decision, because the buyer is asserting that this purchase is that
        # supplier's product. So it carries the principal, like approve and override.
        _audit(db, a, "pact_bound", from_factor_id=prev_factor,
               from_status=prev_status, actor=actor, actor_user_id=actor_user_id,
               note=f"bound to PACT footprint {factor.version}", commit=False)
        bound.append(a.id)
    db.commit()
    return {"bound": len(bound), "activity_ids": bound,
            "skipped": skipped,
            "note": "Binding is an explicit per-activity decision. Matching a "
                    "supplier's footprint to purchases by name would put someone "
                    "else's figure on a line with nothing in the result to reveal it."}


# --- after the supplier supersedes the footprint ----------------------------------------

# The mapping_basis of an activity released for review, so the queue says why it is there.
WITHDRAWN_BASIS = "pact_footprint_withdrawn"


def reproposable():
    """SQL over ActivityRecord: a row the automatic mapping passes may re-propose.

    Not one released by `release_withdrawn_bindings`. The binding it lost was a person's
    assertion that this purchase IS the supplier's product; the next upload's pass would
    replace it with whatever happened to match — an industry average, at basis exact — and
    empty the queue the release put it in. It waits for a person, as the bind did.
    """
    from ..models import ActivityRecord
    return ActivityRecord.mapping_basis.is_distinct_from(WITHDRAWN_BASIS)


def _held_and_active():
    """SQL, correlated to the outer EmissionFactor: the received footprint this factor was
    materialised from is held by the factor's own tenant and is Active."""
    pf = ProductFootprint
    return exists().where(pf.organisation_id == EmissionFactor.organisation_id,
                          pf.direction == "received",
                          pf.status == "Active",
                          func.lower(pf.pf_id) == func.lower(EmissionFactor.version))


def usable_factor_clause():
    """SQL: the factor may price a line. Every factor that is not a PACT factor; a PACT
    factor only while `withdrawn_footprint` would answer None for it.

    The resolver's candidate query reads this, so a withdrawn footprint is never proposed —
    the treatment a catalogue factor superseded through `supersedes_id` already has.
    tests/test_pact_withdrawn_footprint.py pins it against `withdrawn_footprint`.
    """
    return or_(EmissionFactor.source.is_(None),
               EmissionFactor.source != PACT_FACTOR_SOURCE,
               _held_and_active())


def _successors(db: Session, organisation_id: int, row: ProductFootprint) -> list:
    """The received footprints of this tenant naming `row` in precedingPfIds, oldest first.
    Narrowed in SQL on the stored text (a LIKE can only over-match), confirmed exactly —
    the reverse look `pact_store._supersede` makes."""
    from .pact_store import _ids_of
    me = row.pf_id.strip().lower()
    pf = ProductFootprint
    rows = db.query(pf).filter(
        pf.organisation_id == organisation_id, pf.direction == "received", pf.id != row.id,
        func.lower(pf.preceding_pf_ids).like(f"%{me}%")).order_by(pf.id).all()
    return [r for r in rows if me in _ids_of(r.preceding_pf_ids)]


def withdrawn_footprint(db: Session, factor: Optional[EmissionFactor]) -> Optional[dict]:
    """Why a materialised PACT factor may no longer price a line, or None if it may.

    None for any factor that is not a PACT factor, and for a PACT factor whose received
    footprint — same tenant, ``lower(pf_id) == lower(factor.version)`` — is held and
    Active. Otherwise the footprint is Deprecated (its supplier superseded it) or is not
    held at all, and nothing shows the supplier still stands behind the figure: unknown is
    not a yes. The answer names what to use instead:

      pf_id, footprint_id, footprint_status  the footprint (id and status None: not held)
      superseded_by  the footprints naming it in precedingPfIds, v3's own link
      current        the Active footprints reached through those: what to bind instead
      reason         one sentence, for a refusal or a journal note
    """
    if factor is None or factor.source != PACT_FACTOR_SOURCE:
        return None
    pf = ProductFootprint
    same = (pf.organisation_id == factor.organisation_id, pf.direction == "received",
            func.lower(pf.pf_id) == func.lower(literal(factor.version)))
    if db.query(pf.id).filter(*same, pf.status == "Active").first() is not None:
        return None
    row = db.query(pf).filter(*same).order_by(pf.id).first()
    out = {"factor_id": factor.id, "pf_id": row.pf_id if row else factor.version,
           "footprint_id": row.id if row else None,
           "footprint_status": row.status if row else None,
           "superseded_by": [], "current": []}
    if row is None:
        out["reason"] = (
            f"emission factor {factor.id} was materialised from PACT footprint "
            f"{factor.version}, and no received footprint with that id is held for this "
            f"organisation, so nothing shows its supplier still stands behind the figure")
        return out
    direct = _successors(db, factor.organisation_id, row)
    # Walk forward to the chain's current footprint(s): a correction can itself be
    # corrected, and naming a Deprecated successor would only send the caller round again.
    seen, todo, current = {row.pf_id.lower()}, list(direct), []
    while todo:                                   # a cycle terminates: each id is seen once
        r = todo.pop(0)
        if r.pf_id.lower() in seen:
            continue
        seen.add(r.pf_id.lower())
        if r.status == "Active":
            current.append(r)
        else:
            todo.extend(_successors(db, factor.organisation_id, r))
    out["superseded_by"] = [r.pf_id for r in direct]
    out["current"] = [r.pf_id for r in sorted(current, key=lambda r: r.id)]
    why = (f"superseded by {', '.join(out['superseded_by'])}" if direct
           else "Deprecated by its author, and no footprint held names it as superseded")
    then = (f"The current footprint is {', '.join(out['current'])}: materialise it and use "
            f"that factor instead." if current
            else "No current footprint of its chain is held.")
    out["reason"] = (f"PACT footprint {row.pf_id} (emission factor {factor.id}) has been "
                     f"{why}: its supplier withdrew this figure, so it cannot price a line. "
                     f"{then}")
    return out


def release_withdrawn_bindings(db: Session, organisation_id: int) -> list:
    """Unbind every activity of this tenant that still rests on a withdrawn PACT figure.

    Each goes to the review queue — factor and suggestion cleared, `needs_review`, basis
    WITHDRAWN_BASIS — and the journal records it: action `unmapped`, actor `engine`, the
    footprint and its successor in the note. Returns
    ``[{activity_id, factor_id, pf_id}]``. Idempotent. Does NOT commit: the caller commits
    it with what it rests on — the supersession that caused it, or the run it precedes —
    so a refused run releases nothing.

    WHY RELEASE, when a catalogue factor superseded through `supersedes_id` stays bound: a
    newer catalogue vintage leaves the old figure true of its own year, while a supplier's
    superseding PCF withdraws its predecessor, which is why it is not materialised either.
    Leaving the line bound would make every later run report the withdrawn figure as
    best-pedigree, 100% primary data; flagging it inside the run would need a PACT branch
    in the calculation engine, which this module exists not to have. Released, the line is
    one the next run counts as unmapped — an exclusion it reports, never a silent figure —
    and the person who bound it rebinds it to the correction.
    """
    from ..models import ActivityRecord, factor_visible_to
    from .mapping_audit import record as _audit
    withdrawn_factors = db.query(EmissionFactor.id).filter(
        EmissionFactor.source == PACT_FACTOR_SOURCE,
        factor_visible_to(organisation_id), ~_held_and_active())
    acts = db.query(ActivityRecord).filter(
        ActivityRecord.organisation_id == organisation_id,
        ActivityRecord.factor_id.in_(withdrawn_factors)).order_by(ActivityRecord.id).all()
    why, released = {}, []
    for a in acts:
        fid = a.factor_id
        if fid not in why:
            why[fid] = withdrawn_footprint(db, db.get(EmissionFactor, fid))
        w = why[fid]
        if w is None:                 # the two forms of the rule agree; never unbind on doubt
            continue
        before = a.mapping_status
        a.factor_id = a.suggested_factor_id = None
        a.mapping_status, a.mapping_basis, a.mapping_confidence = (
            "needs_review", WITHDRAWN_BASIS, None)
        _audit(db, a, "unmapped", from_factor_id=fid, from_status=before, actor="engine",
               note=f"binding released for review: {w['reason']}", commit=False)
        released.append({"activity_id": a.id, "factor_id": fid, "pf_id": w["pf_id"]})
    if released:
        db.flush()
        # The FK columns are cleared; a relationship loaded earlier in this session would
        # still hand the run the withdrawn factor object.
        for a in acts:
            db.expire(a, ["factor", "suggested_factor"])
    return released

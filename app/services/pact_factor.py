"""Turning a supplier's PACT footprint into primary data in our own inventory.

This is where the exchange pays off, and the design decision that makes it cheap
is to change NOTHING in the calculation engine. A received PCF is materialised as
an ordinary ``EmissionFactor`` carrying ``method_type="supplier_specific"``, and
every existing mechanism then applies to it unmodified:

  * ``services/dq.py`` maps supplier_specific to reliability 1 — the BEST pedigree
    score, against 5 for spend_based — so the line's lognormal sigma narrows and
    the Monte Carlo interval tightens without a line of new uncertainty code.
  * the footprint's own dqi ratings bound the line's technological, geographical and
    temporal indicators, and the primary-data share counts the line at the footprint's
    primaryDataShare (services/pact_quality, read by dq.py and the reports).
  * the GWP-vintage guard, the unit conversion, the boundary metadata, the frozen
    per-line lineage and the evidence pack all behave as they do for any factor.

Forking `compute_co2e` to special-case supplier footprints would have duplicated
all of that and then drifted from it.

FIVE REFUSALS, because a factor is a live input to every future run:

1. A DECLARED UNIT WE CANNOT CONVERT IS NOT MATERIALISED. PACT's unit vocabulary
   is not ours; each is mapped explicitly and an unmapped one refuses. Guessing a
   mapping is an order-of-magnitude error waiting to happen, and it would be
   invisible — the number would simply be wrong.

2. A GWP SET WE DO NOT SUPPORT, OR A BLEND OF TWO, IS NOT MATERIALISED. The engine's
   gwp_mismatch guard compares the run's set against the factor's; a factor carrying an
   unrecognised set, or labelled with one of the several its figure blends, would slip
   past it, silently mixing AR5 and AR6 in one total (services/pact_figures).

3. A DEPRECATED FOOTPRINT IS NOT MATERIALISED. Under v3 a Deprecated PCF has been
   superseded by its author. Turning one into a live factor would put a figure the
   supplier has withdrawn into next year's inventory.

4. A FOOTPRINT THE ORGANISATION PUBLISHED IS NOT MATERIALISED. Only a received one is a
   supplier standing behind a figure (`withdrawn_footprint`), so a factor minted from the
   tenant's own could price nothing. It used to be minted, with a 200.

5. A FIGURE THAT CANNOT BE MADE GROSS IS NOT MATERIALISED. The factor is the footprint's
   gross figure, its declared removals added back and its land-management biogenic CO2
   carried in the separate pool (services/pact_figures); a component of the wrong sign,
   or a figure below the fossil emissions it includes, nets something it does not declare.

AND A FACTOR MINTED BEFORE ITS FOOTPRINT WAS SUPERSEDED PRICES NOTHING NEW. Refusing at
materialisation alone left the factor minted from the old footprint usable: bound by
POST /pact/factors/{id}/bind, by POST /mappings/{id}/override, by approving a suggestion
made while it was Active, and then automatically by an upload's exact match, since the
resolver excluded only catalogue supersession (`supersedes_id`), which PACT never sets.
(Uploads no longer bind a footprint at all: a row naming its supplier is offered it for
review, services/resolver_rules.supplier_footprints.)
`withdrawn_footprint` is the one rule every one of those paths asks, and
`usable_factor_clause` is the same rule in SQL for the resolver. A line bound while the
footprint was Active is released for review (`pact_withdrawal`) rather than left to
price every later run with the withdrawn figure as best-pedigree primary data.
"""
import json
from typing import Optional

from sqlalchemy import func, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import EmissionFactor, ProductFootprint
from .pact_figures import factor_figures, gwp_vintage, vintage_year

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
    # A data quantity times a time. "Mb" is the megabarn, an AREA, to pint: "Mb*s" refused
    # every data-transfer activity and priced a square-metre-second as 1e22 of the unit.
    "megabit second": "Mbit*s",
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


def materialisation_verdict(db: Session, row: ProductFootprint) -> dict:
    """Whether a held footprint can become a factor, and what that factor would be.

    Separated from the act of creating one so a caller can see the answer — and
    the reason for a refusal — without writing anything.
    """
    problems = []

    if row.direction != "received":
        problems.append(
            f"the footprint is one this organisation publishes (direction "
            f"{row.direction!r}), not one a supplier sent it. A factor stands for a supplier "
            f"standing behind its figure, which only a received footprint is: one minted "
            f"from this would be refused by every binding and released at the next run")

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
    # One IPCC vintage, compared as the set section 4.7.2 makes it (services/pact_figures).
    gwp_set, blend = gwp_vintage(cf.get("ipccCharacterizationFactors"))
    if blend:
        problems.append(blend)

    # Gross: the declared removals added back, land-management biogenic CO2 carried apart,
    # read from the document's own figures (services/pact_figures), never netted.
    figures = factor_figures(cf)
    problems.extend(figures["problems"])

    # The year of the last instant INSIDE the reference period, whose end is exclusive.
    year = vintage_year(row.reference_period_end)
    if year is None:
        problems.append(
            f"referencePeriodEnd {row.reference_period_end!r} is not a date, so the "
            f"factor's vintage year (the year of the last instant of the reference period, "
            f"which the temporal pedigree scores) cannot be read")
    geography = row.geography_value or "Global"

    # Valid until validityPeriodEnd, or referencePeriodEnd + 3 years (sections 4.6.1, 7.3):
    # an end that cannot be read shows the footprint valid for no date (services/pact_expiry).
    from .pact_expiry import undetermined, validity
    unreadable = undetermined(row)
    if unreadable:
        problems.append(unreadable)

    return {
        "can_materialise": not problems,
        "problems": problems,
        "factor_preview": None if problems else {
            "source": PACT_FACTOR_SOURCE,
            "version": row.pf_id,
            "unit": unit,
            "value": figures["value"],
            "kg_co2_biogenic": figures["kg_co2_biogenic"],
            "gwp_set": gwp_set,
            "year": year,
            "geography": geography,
            "method_type": "supplier_specific",
            "lca_boundary": PACT_LCA_BOUNDARY,
            "dimensionless": row.declared_unit in DIMENSIONLESS_UNITS,
        },
        "derivation": figures["derivation"],
        "validity": None if unreadable else validity(row),
    }


def _existing_factor(db: Session, organisation_id: int,
                     pf_id: str) -> Optional[EmissionFactor]:
    """The tenant's factor for this footprint, if it has one. Scoped to the importing
    tenant: two buyers of the same supplier legitimately hold the same pf_id, and an
    unscoped check would hand the second one the first one's private row instead of
    minting their own. The pf_id in any letter case (RFC 4122), as `uq_factor_pact_footprint`
    keys it and `withdrawn_footprint` ties a factor to its footprint: compared byte-wise, a
    factor held under another spelling was minted again, two factors for one footprint."""
    return db.query(EmissionFactor).filter(
        EmissionFactor.source == PACT_FACTOR_SOURCE,
        func.lower(EmissionFactor.version) == func.lower(literal(pf_id)),
        EmissionFactor.organisation_id == organisation_id).order_by(
        EmissionFactor.id).first()


def _already(existing: EmissionFactor, pf_id: str) -> dict:
    return {"materialised": False, "idempotent": True, "factor_id": existing.id,
            "pf_id": pf_id, "reason": "a factor already exists for this footprint id"}


def materialise(db: Session, row: ProductFootprint, *,
                category: Optional[str] = None,
                subcategory: Optional[str] = None) -> dict:
    """Create (or return) the emission factor for a held footprint.

    Idempotent by (source, version): the PACT id is the factor's version, so
    materialising twice returns the same factor rather than minting a duplicate
    that would split a portfolio across two identical rows. The look below is not
    what guarantees it: two calls can both look before either inserts. The unique
    index `uq_factor_pact_footprint` refuses the second INSERT, and the call that
    lost is answered as any second call is, `idempotent`, with the winner's id.
    """
    verdict = materialisation_verdict(db, row)
    if not verdict["can_materialise"]:
        return {"materialised": False, "problems": verdict["problems"],
                "reason": "; ".join(verdict["problems"])}

    p = verdict["factor_preview"]
    organisation_id, pf_id = row.organisation_id, row.pf_id
    existing = _existing_factor(db, organisation_id, pf_id)
    if existing is not None:
        return _already(existing, pf_id)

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
        kg_co2_biogenic=p["kg_co2_biogenic"],
        method_type="supplier_specific", lca_boundary=PACT_LCA_BOUNDARY)
    db.add(factor)
    try:
        db.flush()
    except IntegrityError:
        # Another call inserted this footprint's factor after our look. Only that makes
        # this a lost race; any other refusal is raised as it is.
        db.rollback()
        existing = _existing_factor(db, organisation_id, pf_id)
        if existing is None:
            raise
        return _already(existing, pf_id)

    # The answer is read from the flushed row BEFORE the commit: nothing after the commit
    # can fail and leave a factor stored behind a 500.
    answer = {
        "materialised": True, "factor_id": factor.id, "pf_id": row.pf_id,
        "factor": {
            "id": factor.id, "source": factor.source, "version": factor.version,
            "category": factor.category, "subcategory": factor.subcategory,
            "unit": factor.unit, "value": factor.value, "gwp_set": factor.gwp_set,
            "kg_co2_biogenic": factor.kg_co2_biogenic,
            "year": factor.year, "geography": factor.geography,
            "method_type": factor.method_type, "lca_boundary": factor.lca_boundary,
        },
        # How the figure was read from the document: a shown derivation that reproduces it.
        "derivation": verdict["derivation"],
        # It prices no activity ending after this (services/pact_expiry).
        "validity": verdict["validity"],
        "effect": {
            "method_type": "supplier_specific",
            "pedigree_reliability": 1,
            "note": "Binding an activity to this factor moves its calculation method "
                    "from average_data or spend_based to supplier_specific. That is "
                    "the BEST pedigree reliability score (1, against 5 for "
                    "spend_based). The footprint's own dqi ratings bound the line's "
                    "technological, geographical and temporal scores (a rating not "
                    "given scores 5), and its primaryDataShare is the share of the "
                    "line counted as primary data — all through the existing "
                    "machinery, with no special case in the calculation engine.",
        },
        "dimensionless_unit_note": (
            f"The declared unit {row.declared_unit!r} is a count, not a physical "
            f"dimension. An activity must be recorded in exactly '{p['unit']}' to "
            f"match it; no conversion is possible to or from any other unit."
        ) if p["dimensionless"] else None,
    }
    db.commit()
    return answer


def _refused_as_withdrawn(withdrawn: dict) -> dict:
    return {"bound": 0, "activity_ids": [], "skipped": [], "withdrawn": withdrawn,
            "reason": f"nothing was bound: {withdrawn['reason']}"}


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
        return _refused_as_withdrawn(withdrawn)

    # ALL OR NOTHING: every activity is checked before any is bound. The buyer named
    # these purchases as this supplier's product; binding some leaves that decision half
    # made under a 200, and each binding is a reviewer decision the evidence pack counts.
    # Read under the lock the binding's write takes, so an automatic pass binding one of
    # them meanwhile waits for this decision, and the journal starts each from where the
    # line is (services/mapping_pass.read_to_decide).
    from .activity_void import refuse_voided
    from .mapping_pass import read_to_decide
    from .pact_expiry import footprint_of, outside_validity
    from .units import convert, UnitConversionError
    held = read_to_decide(db, organisation_id, activity_ids)
    refuse_voided(db, organisation_id, held)        # one voided since the ids were checked
    footprint = footprint_of(db, factor)
    chosen, skipped = [], []
    for aid in activity_ids:
        a = held.get(aid)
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
        # And the footprint must be valid for it: valid until validityPeriodEnd, or three
        # years after referencePeriodEnd (sections 4.6.1, 7.3, services/pact_expiry).
        expired = outside_validity(footprint, a)
        if expired is not None:
            skipped.append({"activity_id": aid, "reason": expired["reason"],
                            "valid_until": expired["valid_until"]})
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
    # AND AGAIN UNDER THE WRITE: the look above ran before anything was written, and a
    # correction committing since would otherwise leave this batch on the withdrawn figure.
    db.flush()
    withdrawn = withdrawn_footprint(db, factor, lock=True)
    if withdrawn is not None:
        db.rollback()
        return _refused_as_withdrawn(withdrawn)
    from .mapping_decision import bulk_binding_warnings
    warned = bulk_binding_warnings(db, chosen)
    db.commit()
    return {"bound": len(bound), "activity_ids": bound,
            "skipped": skipped, **warned,
            "note": "Binding is an explicit per-activity decision. Matching a "
                    "supplier's footprint to purchases by name would put someone "
                    "else's figure on a line with nothing in the result to reveal it."}


# --- after the supplier supersedes the footprint ----------------------------------------

def _held_and_active(lock: bool = False):
    """SQL, correlated to the outer EmissionFactor: the received footprint this factor was
    materialised from is held by the factor's own tenant and is Active. `lock`: as
    `withdrawn_footprint(lock=True)`, share-locking that footprint (PostgreSQL FOR SHARE)."""
    pf = ProductFootprint
    held = select(pf.id).where(pf.organisation_id == EmissionFactor.organisation_id,
                               pf.direction == "received",
                               pf.status == "Active",
                               func.lower(pf.pf_id) == func.lower(EmissionFactor.version))
    return (held.with_for_update(read=True) if lock else held).exists()


def usable_factor_clause(lock: bool = False):
    """SQL: the factor may price a line. Every factor that is not a PACT factor; a PACT
    factor only while `withdrawn_footprint` would answer None for it.

    The resolver's candidate query reads this, so a withdrawn footprint is never proposed —
    the treatment a catalogue factor superseded through `supersedes_id` already has.
    tests/test_pact_withdrawn_footprint.py pins it against `withdrawn_footprint`.

    `lock=True` is for a statement that WRITES on this condition (the mapping pass's
    compare-and-set, services/mapping_pass.py): the footprint it reads Active stays Active
    until that write commits, as under `withdrawn_footprint(lock=True)`.
    """
    return or_(EmissionFactor.source.is_(None),
               EmissionFactor.source != PACT_FACTOR_SOURCE,
               _held_and_active(lock))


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


def withdrawn_footprint(db: Session, factor: Optional[EmissionFactor], *,
                        lock: bool = False) -> Optional[dict]:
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

    ``lock=True`` is for a caller that has FLUSHED the binding it is about to commit, so
    that the look is taken under its write. The Active footprint is then share-locked
    (PostgreSQL ``FOR SHARE``; SQLite admits one writer at a time anyway), and a correction
    cannot deprecate it before that commit: it waits, and its own release then sees the
    binding. Looked at before the write instead, a correction committing in between left
    the binding on the withdrawn figure, its release having looked before it existed.
    """
    if factor is None or factor.source != PACT_FACTOR_SOURCE:
        return None
    pf = ProductFootprint
    same = (pf.organisation_id == factor.organisation_id, pf.direction == "received",
            func.lower(pf.pf_id) == func.lower(literal(factor.version)))
    held = db.query(pf.id).filter(*same, pf.status == "Active")
    if lock:
        held = held.with_for_update(read=True)
    if held.first() is not None:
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

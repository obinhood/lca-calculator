"""UK SECR (Streamlined Energy & Carbon Reporting) disclosure renderer.

Renders one immutable CalculationRun into the SECR datapoints a large unquoted
UK company / LLP must publish in its directors' report:
  * UK energy use (kWh) — electricity, gas, transport fuel
  * Associated Scope 1 & 2 GHG emissions (tCO2e), Scope 2 dual-reported
  * At least one intensity ratio
  * A methodology statement

Fail-closed disclosure: the report always states whether it is disclosure-ready
and WHY NOT if it isn't (partial run, unmapped activities, stale run) — a
pre-submission validation gate, not a silent pass.
"""
import json
import math

from . import derivation as D
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import ActivityRecord, CalculationRun, EmissionLineItem
from ..services.units import convert_frozen, UnitConversionError
from ..services.boundary import boundary_completeness
from ..services.method_shares import primary_share_shown
from ..services.run_coverage import coverage_blocker, coverage_shown
from ..services.residual_mix import scope2_residual_mix_completeness
from ..services.instruments import over_declaration_gate
from ..services.run_integrity import stale_run_blocker
from ..services.comparability import denominator_period_comparable, period_scope_gate
from ..services.calc import scope_declaration_completeness
from ..services.energy_carriers import COUNTED_CARRIERS, carries_energy
from ..services.run_electricity import ELECTRICITY, ElectricityRead, scope2_lines
from .comparative import comparative_derivations, prior_period_comparative
from .summary import summary, run_factor_sources
from ..services.biogenic import run_pool as biogenic_pool
from ..services.frozen import parse_detail
from ..services.finite import ratio as _ratio

# Energy content used to express transport fuel as kWh for the SECR energy
# figure. DEMO constant (net CV, DEFRA-style); replace with the licensed
# DEFRA value for real use — deliberately named and surfaced in the report.
DIESEL_KWH_PER_LITRE_DEMO = 10.0


def _energy_kwh(db: Session, run: CalculationRun, scopes=None, consolidated: bool = False,
                electricity: Optional[ElectricityRead] = None) -> dict:
    """kWh of energy use per carrier for the activities in this run.

    ``scopes`` filters by the line items' FROZEN scope (e.g. ("1", "2") for
    ESRS E1-5 own-operations energy); None means unscoped (SECR's total UK
    energy use is deliberately scope-agnostic).

    ``consolidated`` selects the BASIS, which differs by framework and must never be
    left implicit — energy reported on a different basis from the emissions beside it
    implies a wrong intensity (a 40% JV's 1000 kWh next to its consolidated 0.2 tCO2e
    implies 0.2 kgCO2e/kWh against a 0.5 factor):
      * False (default) = GROSS physical energy — correct for the site-level regimes.
        SECR reports UK energy USE and ESOS audits significant energy CONSUMPTION at
        the sites you operate; that is a physical quantity, not an equity share of one.
      * True = energy weighted by the GHGP Ch.3 entity share, read from the location
        line's FROZEN share_factor (never the live entity — reproduction contract).
        Correct for ESRS E1-5, whose scope follows the consolidation scope.

    ``electricity`` collects what the total holds of the run's electricity, for a share of
    it (services/run_electricity.py).

    Returns, beside the per-carrier kWh, the ONE completeness verdict every caller must
    publish rather than re-derive (see "Was there anything to measure?" below):
      * ``determinable`` — False when a `scopes` filter was applied over a scope
        classification the run GUESSED, so the figure is whatever the filter happened to
        match. Always True for the unscoped figure.
      * ``complete`` — True (examined rows, omitted none), False (examined rows, omitted
        some: `carriers_omitted` names them), or None when `determinable` is False or
        when lines this build cannot classify might carry energy
        (`carriers_unclassified` names them). NEVER True over an empty measurement.
      * ``blockers`` — the refusal to wire into the caller's own, so the disclosure
        declines to certify the figure instead of certifying an unobserved one.
    """
    # ONE pass over the run's location lines, partitioned by their FROZEN carrier: into
    # the kWh total, or into the `carriers_omitted` caveat below. The carrier filter runs
    # in Python because the category it filters on is the LINE's, not the live
    # ActivityRecord's — a post-run category or unit edit used to change a FILED SECR /
    # ESOS / ESRS E1-5 energy figure, and to move a carrier in or out of the completeness
    # caveat, without the immutable run changing at all.
    # Columns rather than the ORM entity, since every location line is now read and the
    # live values serve only as the pre-freeze fallback.
    q = db.query(ActivityRecord.id, ActivityRecord.category, ActivityRecord.unit,
                 ActivityRecord.quantity, EmissionLineItem.details,
                 EmissionLineItem.scope).join(
        EmissionLineItem, EmissionLineItem.activity_id == ActivityRecord.id)\
        .filter(EmissionLineItem.run_id == run.id,
                EmissionLineItem.method == "location")
    if scopes is not None:
        q = q.filter(EmissionLineItem.scope.in_(scopes))
    rows = q.all()
    scope2 = scope2_lines(db, run)
    electricity = ElectricityRead() if electricity is None else electricity
    out = {c: 0.0 for c in COUNTED_CARRIERS}
    notes = []
    weighted_any = False
    # Any energy-bearing activity OUTSIDE the counted carriers had its emissions counted in
    # Scope 1/2 while its energy silently vanished from the kWh figure. The omission is now
    # detected (services/energy_carriers.py) and disclosed, never converted, which would need
    # an audited calorific value.
    # Restricted to the SAME scopes as the figure it annotates — the `scopes` filter
    # above. Without this it reported a Scope 3 line as an omission from an
    # own-operations total it was never part of, and asserted its emissions sat in
    # Scope 1/2, which was simply false, in a filed CSRD disclosure.
    omitted: dict = {}
    # The FROZEN scope of each omitted line, so the note says where its emissions are.
    # It used to be inferred from the scope filter, and the unscoped call (SECR, ESOS)
    # told a reader a Scope 3 flight's emissions were "in the Scope 1/2 figures".
    omitted_scopes: set = set()
    # Lines whose category this build does not classify, recorded as a mass or volume:
    # each may be a fuel or may not, so the total is neither complete nor short by them.
    unclassified: dict = {}
    for _aid, _live_cat, _live_unit, _live_qty, details, _line_scope in rows:
        _d = parse_detail(details)
        # `in`, not a truthiness test: a run frozen before the category/unit freeze has
        # no better source than the live activity, but a run that froze a NULL category
        # must stay distinguishable from one that froze no category at all.
        cat = _d["activity_category"] if "activity_category" in _d else _live_cat
        unit = _d["activity_unit"] if "activity_unit" in _d else _live_unit
        market = scope2.get(_aid)
        _share = (_d.get("consolidation") or {}).get("share_factor") if consolidated else 1.0
        # What the run priced as electricity IS electricity here, under whatever name: its
        # certificates cover the line, and a total without it gave a renewable share of 800%.
        carrier = (ELECTRICITY if cat is not None and market is not None
                   and market.is_electricity else cat)
        if carrier not in COUNTED_CARRIERS:
            electricity.line(_aid, cat, _line_scope, market, _share)
            # A NULL carrier is in NEITHER bucket: it is not one of the reported carriers,
            # and naming it as an omitted one would assert a carrier nobody recorded.
            # (The SQL `~in_()` this replaced dropped it the same way, via NULL logic.)
            if cat is not None:
                verdict = carries_energy(cat, unit)
                if verdict:
                    omitted[cat] = omitted.get(cat, 0) + 1
                    omitted_scopes.add(_line_scope)
                elif verdict is None:
                    unclassified[cat] = unclassified.get(cat, 0) + 1
            continue
        share = 1.0 if _share is None else _share
        if share != 1.0:
            weighted_any = True
        # The FROZEN quantity, which carries any temporal proration. Reading the live
        # ActivityRecord.quantity put the energy figure on the GROSS basis beside emissions
        # that were prorated — a wrong implied intensity, and 2000 kWh reported across two
        # periods for a 1000 kWh invoice. Falls back for runs frozen before proration
        # existed, whose details carry no `quantity` key, so those stay byte-identical.
        _qty = _d["quantity"] if "quantity" in _d else _live_qty
        # convert_frozen: the line was priced under the unit rules of its run, so a unit
        # a later rule refuses ("gals") keeps the energy figure filed beside it.
        try:
            if carrier == "diesel":
                litres = convert_frozen(_qty, unit, "L")
                out["diesel"] += litres * DIESEL_KWH_PER_LITRE_DEMO * share
                notes.append(f"diesel converted at DEMO constant "
                             f"{DIESEL_KWH_PER_LITRE_DEMO} kWh/L")
            else:
                out[carrier] += convert_frozen(_qty, unit, "kWh") * share
            electricity.line(_aid, cat, _line_scope, market, _share, carrier)
        except UnitConversionError as exc:
            notes.append(f"activity {_aid} excluded from energy figure: {exc}")
            # A reported carrier in a unit this build cannot convert (gas by the cubic
            # metre, diesel by the tonne) is energy the total leaves out, like any other
            # omitted carrier. Excluded with only this note, it left `complete` True.
            omitted[cat] = omitted.get(cat, 0) + 1
            omitted_scopes.add(_line_scope)
            electricity.line(_aid, cat, _line_scope, market, _share, carrier, converted=False)
    if omitted:
        out["carriers_omitted"] = omitted
        _named = sorted(sc for sc in omitted_scopes if sc)
        _where = (f"the Scope {'/'.join(_named)} figures"
                  if _named and None not in omitted_scopes else "this run's totals")
        notes.append(
            f"lines that carry energy ({', '.join(sorted(omitted))}) are NOT in this kWh "
            f"total, which converts only electricity, gas and diesel and only from units "
            f"it can convert, though their emissions ARE in {_where} — the energy figure "
            f"is therefore incomplete")
    if unclassified:
        out["carriers_unclassified"] = unclassified
        notes.append(
            f"{', '.join(sorted(unclassified))} are recorded as a mass or volume under a "
            f"category this build does not classify, so whether they carry energy this "
            f"total leaves out cannot be determined")
    if electricity.unrecorded:
        notes.append(electricity.unrecorded_reason())
    out["total_kwh"] = sum(v for k, v in out.items() if k in COUNTED_CARRIERS)
    out["carriers_reported"] = list(COUNTED_CARRIERS)
    out["basis"] = "consolidated_entity_share" if consolidated else "gross_physical_energy"
    if consolidated and weighted_any:
        notes.append("energy weighted by the GHGP Ch.3 entity share, on the same basis "
                     "as the emissions reported beside it")

    # --- Was there anything to measure? ------------------------------------------------
    # A SCOPE-FILTERED figure rests on the run's scope CLASSIFICATION: the `scopes` filter
    # above decided, line by line, what belongs in the own-operations total. Where that
    # classification was GUESSED (a category outside SCOPE_RULES defaults to Scope 3 and
    # freezes `assumed_scope3`), the filter's verdict is a guess too — so ZERO ROWS MATCHED
    # is not a measurement that no such energy exists, and the `omitted` dict above is
    # empty only because nothing was ever examined. That erasure is what the three
    # own-operations callers published as `complete: True` over a 0.0 kWh total: on the
    # very same run the UNSCOPED figure measures three omitted carriers and reports
    # INCOMPLETE, while the scoped one matches nothing and reports COMPLETE.
    # So `complete` is None — cannot_determine — never True and never False: an empty
    # measurement is neither a complete inventory nor a measured incomplete one. The
    # verdict is computed ONCE here and read by every caller; three callers each
    # re-deriving `not carriers_omitted` is how the published claim drifted away from
    # what was actually measured.
    # The UNSCOPED figure (SECR's and ESOS's deliberately scope-agnostic total energy use)
    # never reads the classification, so it stays determinable — a guessed scope cannot
    # move a line in or out of a total that does not filter on scope.
    blockers: list = []
    determinable = True
    if scopes is not None:
        _gate = scope_declaration_completeness(db, run)
        if _gate["blockers"]:
            determinable = False
            _why = []
            _assumed = _gate["assumed_scope3_by_category"]
            if _assumed:
                _why.append(f"{sum(_assumed.values())} line(s) in categories "
                            f"{dict(sorted(_assumed.items()))} carry an ASSUMED scope")
            if _gate["lines_unassessable"]:
                _why.append(f"{_gate['lines_unassessable']} line(s) predate the "
                            f"scope_source freeze, so whether their scope was DECLARED "
                            f"or ASSUMED is not assessable from this run")
            _msg = (
                f"own-operations energy (Scope {'/'.join(sorted(scopes))}) cannot be "
                f"measured from this run: {'; '.join(_why)}. The kWh total is the sum of "
                f"the line items the scope filter matched, and it matched {len(rows)} "
                f"line item(s) — so {round(out['total_kwh'], 3)} kWh is what the filter "
                f"happened to find, not a measurement that no such energy was "
                f"consumed, and an "
                f"empty omitted-carrier list means nothing was EXAMINED rather than "
                f"nothing omitted. A completeness claim over it would certify a figure "
                f"the engine never observed. Declare the scope (POST /activities/scope) "
                f"or map the category to a scope rule, then recompute")
            blockers.append(_msg)
            notes.append(_msg)
    out["determinable"] = determinable
    out["complete"] = (None if not determinable else False if omitted
                       else None if unclassified else True)
    out["blockers"] = blockers

    out["notes"] = sorted(set(notes))
    return out


def _secr_comparative_figures(db: Session, run: CalculationRun) -> dict:
    """The SECR figures that carry a prior-year comparative, for ONE run.

    Applied by `prior_period_comparative` to the reporting run and the comparative run
    alike, so each figure is only ever compared with itself. Reads the same `summary()`
    the disclosure's own figures come from — a comparative assembled from a second code
    path would be a difference between two code paths as much as between two years.
    """
    s = summary(db, organisation_id=run.organisation_id, run_id=run.id)
    by_scope = {row["scope"]: row["co2e"] for row in s["by_scope"]}
    scope1 = by_scope.get("1", 0.0) / 1000.0
    scope2_loc = s["scope2"]["location_based"] / 1000.0
    electricity = ElectricityRead()
    energy = _energy_kwh(db, run, electricity=electricity)
    return {
        "scope1_tco2e": round(scope1, 6),
        "scope2_location_based_tco2e": round(scope2_loc, 6),
        "scope2_market_based_tco2e": round(s["scope2"]["market_based"] / 1000.0, 6),
        # SECR's mandatory headline, and so the figure a comparative is most needed for.
        "scope1_and_2_location_tco2e": round(scope1 + scope2_loc, 6),
        "total_location_based_tco2e": round((run.total_co2e or 0.0) / 1000.0, 6),
        # Not stated for a run whose total leaves out electricity a newer run counts: the
        # difference would be the counting rule's, not the year's.
        "energy_use_kwh": None if electricity.unrecorded else round(energy["total_kwh"], 6),
    }


def secr_report(db: Session, organisation_id: int, run_id: Optional[int] = None,
                intensity_denominator: Optional[float] = None,
                intensity_denominator_unit: Optional[str] = None,
                intensity_denominator_period_days: Optional[int] = None,
                comparative_run_id: Optional[int] = None) -> dict:
    """SECR disclosure payload for one run (latest for the org by default).

    ``comparative_run_id`` names the run holding the PRIOR period's figures. SECR
    requires the previous year's figures beside the current ones (the first reporting
    year excepted), so the comparative block is always present and says what it knows —
    including, when it cannot be computed, which of the three different reasons applies.
    """
    s = summary(db, organisation_id=organisation_id, run_id=run_id)
    run_info = s.get("run")
    if run_info is None:
        return {"framework": "UK SECR", "disclosure_ready": False,
                "blockers": ["no calculation run exists — upload activities and run a calculation"]}
    run = db.get(CalculationRun, run_info["id"])

    by_scope = {row["scope"]: row["co2e"] for row in s["by_scope"]}
    scope1_kg = by_scope.get("1", 0.0)
    scope2_loc_kg = s["scope2"]["location_based"]
    scope2_mkt_kg = s["scope2"]["market_based"]
    scope3_kg = by_scope.get("3", 0.0)

    # Pre-submission validation gates (fail-closed disclosure).
    blockers = []
    cov = s["coverage"]
    if s.get("partial"):
        blockers.append(f"run is PARTIAL — excluded activities: {s['partial_reasons']}")
    if cov["stale"]:
        blockers.append(stale_run_blocker(db, run))
    _coverage = coverage_blocker(cov)
    if _coverage:
        blockers.append(_coverage)

    # SECR's emissions are consolidated under the GHGP Ch.3 boundary, so an
    # unresolved boundary blocks. Its ENERGY figure stays gross physical energy
    # (UK energy use at operated sites), which is labelled via energy["basis"].
    blockers.extend(boundary_completeness(db, run).get("blockers", []))
    blockers.extend(scope2_residual_mix_completeness(db, run).get("blockers", []))
    # Declared contractual VOLUME, beside the residual-mix treatment: one gate
    # answers how uncovered load was priced, the other whether the covered load
    # was ever consumed. A market-based figure needs both to be publishable.
    blockers.extend(over_declaration_gate(db, run).get("blockers", []))
    # SECR's three MANDATORY figures (Scope 1, Scope 2, intensity ratio) are all built
    # on the scope split, so an ASSUMED scope is not a caveat here — it is the figures.
    # This report used to publish all three as 0.0 with blockers == [] over a run whose
    # every category missed SCOPE_RULES, printing the caveat that named those very
    # activities in the same payload. A zero it inferred now refuses.
    blockers.extend(scope_declaration_completeness(db, run).get("blockers", []))
    # SECR reports a FINANCIAL YEAR. An unscoped run spans the whole uploaded history,
    # which on a two-year upload made the headline exactly 2.0x the true year's figure
    # with nothing in the payload saying so.
    blockers.extend(period_scope_gate(
        db, run, framework="UK SECR",
        requirement="the Scope 1 + 2 figures and the intensity ratio"))

    # The prior financial year, through the ONE shared comparative builder — which asks
    # services.comparability.cross_run_gates the single question "can these two runs be
    # subtracted?" and surfaces every answer.
    _comp = prior_period_comparative(
        db, organisation_id, run, comparative_run_id,
        extract=_secr_comparative_figures,
        clause="SECR prior-year comparative",
        quantity="the year-on-year change",
        measures="a real change in emissions",
        # The one figure a Scope 2 pricing change moves; a refusal on that ground alone
        # withholds it and differences the headline and the rest (comparative.py).
        market_figures=("scope2_market_based_tco2e",))
    comparative = _comp["comparative"]
    blockers.extend(_comp["blockers"])

    energy = _energy_kwh(db, run)

    intensity = None
    if intensity_denominator and math.isfinite(intensity_denominator) and intensity_denominator > 0:
        # SECR's ratio divides a period-scoped total by a per-period quantity. GRI gated
        # this and SECR did not, so one renderer refused the exact denominator the other
        # published a 4x-wrong ratio from.
        _dp = denominator_period_comparable(db, run, intensity_denominator_period_days,
                                            ratio_name="SECR intensity ratio")
        if _dp:
            blockers.append(_dp)
        intensity = {
            "tco2e_scope1_and_2_location": round(_ratio(
                (scope1_kg + scope2_loc_kg) / 1000.0, intensity_denominator,
                "intensity_denominator"), 6),
            "denominator": intensity_denominator,
            "denominator_unit": intensity_denominator_unit or "unit",
        }
    else:
        blockers.append("no intensity ratio denominator supplied "
                        "(SECR requires at least one intensity ratio)")

    # Frozen lineage: NEVER via the live activity->factor mapping (a post-run
    # re-map must not rewrite an immutable run's methodology statement).
    ef_sources = run_factor_sources(db, run)

    methodology = (
        f"Prepared in accordance with the GHG Protocol Corporate Standard using the "
        f"operational approach reflected in the underlying activity data. Emission factors: "
        f"{', '.join(ef_sources) or 'none'}. "
        f"GWP set {run.gwp_set} (IPCC 100-year), applied per gas at calculation time where "
        f"per-gas factors are available. Scope 2 dual-reported (location- and market-based, "
        f"GHG Protocol Scope 2 Guidance, volume-matched instruments). "
        f"Immutable calculation run #{run.id} of {run.created_at}; every figure is traceable "
        f"to source records and pinned factor versions. "
        f"Coverage: {coverage_shown(cov, '{pct}% of activity records ({basis})')}. "
        f"Emissions-weighted data-quality score "
        f"{run.data_quality_score if (run.total_co2e or 0) > 0 else 'n/a'} "
        f"(1 best..5 worst, ecoinvent pedigree); primary-data share "
        f"{primary_share_shown(s['method_split'])}."
    )

    # Worked calculations for every disclosed figure. Terms carry FULL precision while
    # the payload publishes 6dp, which is the correct order — rounding intermediates then
    # aggregating drifts. `display_dp` makes reconciliation check the right thing: that
    # the report rounded the correct underlying number.
    derivations = [
        D.total_of("Scope 1 + 2 (location-based)",
                   [{"k": "Scope 1", "v": scope1_kg / 1000.0},
                    {"k": "Scope 2 (location-based)", "v": scope2_loc_kg / 1000.0}],
                   label_key="k", value_key="v", unit="tCO2e", display_dp=6,
                   stated_value=round((scope1_kg + scope2_loc_kg) / 1000.0, 6),
                   basis=f"{run.gwp_set} GWP-100",
                   note="SECR's headline is Scope 1 + 2 on the LOCATION basis. The "
                        "market-based figure is disclosed alongside, never added to it."),
        D.alternatives("Scope 2 — dual reported",
                       [("Location-based", round(scope2_loc_kg / 1000.0, 6)),
                        ("Market-based", round(scope2_mkt_kg / 1000.0, 6))],
                       reported=round(scope2_loc_kg / 1000.0, 6), unit="tCO2e",
                       note="GHG Protocol Scope 2 Guidance requires both; they measure "
                            "the same electricity two ways and are never summed."),
        D.total_of("Total (location-based)",
                   [{"k": "Scope 1", "v": scope1_kg / 1000.0},
                    {"k": "Scope 2 (location-based)", "v": scope2_loc_kg / 1000.0},
                    {"k": "Scope 3 (voluntary under SECR)", "v": scope3_kg / 1000.0}],
                   label_key="k", value_key="v", unit="tCO2e", display_dp=6,
                   stated_value=round(run.total_co2e / 1000.0, 6), independent=True,
                   note="Scope 3 is voluntary under SECR but is included in this total "
                        "because the run computed it; the mandatory figure is the "
                        "Scope 1 + 2 line above."),
    ]
    if intensity:
        derivations.append(D.ratio(
            "Intensity ratio",
            f"Scope 1 + 2 location-based (tCO2e)",
            (scope1_kg + scope2_loc_kg) / 1000.0,
            f"Denominator ({intensity_denominator_unit or 'unit'})", intensity_denominator,
            unit=f"tCO2e per {intensity_denominator_unit or 'unit'}", display_dp=6,
            stated_value=intensity["tco2e_scope1_and_2_location"],
            note="The denominator is supplied by the preparer. SECR does not prescribe "
                 "one, so confirm it covers the SAME entities and period as the "
                 "emissions numerator — a mismatched boundary is the usual defect here."))
    if energy and energy.get("total_kwh") is not None:
        rows = [{"k": c, "v": energy[c]} for c in COUNTED_CARRIERS if c in energy]
        if rows:
            _om = energy.get("carriers_omitted") or {}
            _note = ("Gross physical energy at operated sites — not converted to, or "
                     "derived from, the emissions figures above.")
            if _om:
                # The arithmetic adds up, but the figure is INCOMPLETE. Saying only that
                # it reconciles would let a tick read as completeness.
                _note += (f" INCOMPLETE: {', '.join(sorted(_om))} carry energy that this "
                          f"total does not include, while their emissions are in the "
                          f"figures above.")
            _un = energy.get("carriers_unclassified") or {}
            if _un:
                _note += (f" COMPLETENESS UNDETERMINED: {', '.join(sorted(_un))} are "
                          f"recorded under a category this build does not classify, so "
                          f"whether they carry energy this total leaves out is not known.")
            derivations.append(D.total_of(
                "Energy use", rows, label_key="k", value_key="v", unit="kWh",
                stated_value=energy["total_kwh"], basis=energy.get("basis"), note=_note))
    # Worked year-on-year differences, or ONE blocked derivation carrying the reason the
    # arithmetic is not shown — never an absent section, which reads as nothing to report.
    derivations.extend(comparative_derivations(
        comparative, unit="tCO2e",
        figures=(("scope1_and_2_location_tco2e", "Scope 1 + 2 (location-based)"),
                 ("total_location_based_tco2e", "Total (location-based)"))))

    _biogenic = biogenic_pool(db, run)   # None + reason if not determined
    return {
        "framework": "UK SECR",
        "derivations": D.summarise(derivations),
        "disclosure_ready": not blockers,
        "blockers": blockers,
        # SECR's mandatory headline is Scope 1 + 2; Scope 3 is voluntary. An activity
        # ASSUMED into Scope 3 is therefore assumed OUT of the mandatory figure, which is
        # exactly the caveat a reader needs beside it. None when nothing was assumed.
        "scope_assumptions": s.get("scope_assumptions"),
        "run": run_info,
        "reporting_period_id": run.reporting_period_id,
        # SECR requires the previous year's figures beside the current ones. ALWAYS
        # present: `status` is "computed" or "cannot_determine", and in the latter case
        # `reason_code` distinguishes a legitimate first-year filing from a prior period
        # that is on file but was not compared, from a pair the gates refused.
        "prior_year_comparative": comparative,
        "emissions_tco2e": {
            "scope1": round(scope1_kg / 1000.0, 6),
            "scope2_location_based": round(scope2_loc_kg / 1000.0, 6),
            "scope2_market_based": round(scope2_mkt_kg / 1000.0, 6),
            "scope1_and_2_location": round((scope1_kg + scope2_loc_kg) / 1000.0, 6),
            "scope3_voluntary": round(scope3_kg / 1000.0, 6),
            "total_location_based": round(run.total_co2e / 1000.0, 6),
            "total_market_based": round(run.total_co2e_market / 1000.0, 6),
            # SECR has no financed-emissions duty; if the org holds financed positions
            # the omission is flagged (visible), never silent.
            "financed_emissions_excluded": run.financed_co2e is not None,
            # Reported separately across ALL renderers (ISO 14067) — omission
            # here would be a silent cross-framework inconsistency.
            "biogenic_co2_separate": _biogenic.tco2,
            **_biogenic.reason_entry("biogenic_co2_separate_reason"),
        },
        "energy_use_kwh": energy,
        "intensity_ratio": intensity,
        "methodology_statement": methodology,
        "coverage": cov,
        "exclusions": s["exclusions"],
    }

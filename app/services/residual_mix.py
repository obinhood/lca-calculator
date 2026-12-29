"""GHG Protocol Scope 2 Guidance: the RESIDUAL MIX for uncovered market-based load.

THE DEFECT THIS CLOSES. Under the market-based method, consumption not covered by a
contractual instrument must be priced at the residual mix — the grid average with the
attributes other purchasers have already claimed removed. The engine previously priced
that remainder at the plain LOCATION-BASED grid average. Residual mix is always >= the
grid average (the clean attributes have been stripped out), so the old behaviour double
counted attributes someone else had claimed and UNDERSTATED the market-based figure —
the failure class this platform privileges above all others.

DOCTRINE
  * fail-open on the NUMBER: when no residual mix resolves, the grid-average arithmetic is
    kept EXACTLY as before. A rate is never invented, never interpolated, never broadened
    from a neighbouring market or year, and never max()-ed up to the grid rate.
  * fail-closed on the DISCLOSURE: the substitution stops being silent. It is frozen per
    (market, year) and the gate says so, quantified in kWh and kg.
  * the severity line is drawn on WHO OWNS THE MISSING FACT. Nobody can conjure a residual
    mix for a market where none is published, and publishers release year Y around mid-Y+1,
    so a filer closing FY2025 in Q1 2026 legitimately has none. Absence therefore WARNS.
    What BLOCKS is org-fixable or provably wrong.
"""
import hashlib
from typing import Optional, Sequence

from sqlalchemy.orm import Session

from ..models import ResidualMixRate, RunResidualMixStatement, CalculationRun
from . import remedies, scope2_steps
from .crosswalk_chain import MAX_INDEXED_CHARS
from .finite import said_apart

RESIDUAL_MIX_VERSION = "s2rm-v1"

# A residual mix below the grid average is arithmetically impossible for a correct rate —
# it is proof of a wrong key, year, unit or row, and it errs in the understating direction.
# The tolerance absorbs honest basis differences (a CO2-only published rate against a CO2e
# location factor), not a real inversion.
RESIDUAL_INVERSION_TOLERANCE = 0.02
_EPS_KWH = 1e-9

# Sentinels. SQLite treats NULLs as DISTINCT in a unique index, so a nullable
# (market_key, year_key) would silently admit duplicate statement rows per run.
MARKET_UNKNOWN = "__unknown__"
YEAR_UNKNOWN = 0
_LONG_MARKET_SHOWN = 120

STATEMENT_STATUSES = (
    "fully_contractual", "org_instrument", "reference_rate", "not_published",
    "unresolved_no_reference_data", "market_unknown", "year_unknown",
)
# Statuses that priced kWh at a residual rate (and therefore MUST carry one).
_PRICED_STATUSES = ("org_instrument", "reference_rate")


def market_key(value: Optional[str]) -> Optional[str]:
    """The market identity used for BOTH instrument matching and residual-mix lookup.

    Extracted verbatim from _InstrumentPool._applies, which already defines market
    equality as ``strip().upper()`` between MarketInstrument.market and the activity's
    geo. Sharing one function is the point: a residual mix must never resolve for a market
    the instrument matcher considers different.

    The key is OPAQUE — there is no hierarchy. 'DE-BW' never resolves 'DE' and 'US-NEWE'
    never resolves 'US'; broadening would be inventing a rate for a grid nobody published.
    """
    v = (value or "").strip().upper()
    return v or None


def statement_market(mkey: str) -> str:
    """The market a run's residual-mix statement is keyed by: `mkey`, or, for one longer
    than its index holds, the start of it and the SHA-256 of the whole.

    An activity's geo has no length limit, and on PostgreSQL every run over one of 6,000
    characters answered 500. The line it is on still computes, and holds the market in
    full (`residual_mix_market_key`). No rate is published for such a market: POST
    /reference/residual_mix_rates refuses one that long."""
    if len(mkey) <= MAX_INDEXED_CHARS:
        return mkey
    digest = hashlib.sha256(mkey.encode("utf-8", "surrogatepass")).hexdigest()
    return f"{mkey[:_LONG_MARKET_SHOWN]}... (SHA-256 {digest})"


def resolve_reference_rate(db: Session, mkey: Optional[str], year: Optional[int],
                           run_gwp_set: Optional[str]) -> dict:
    """Resolve the published residual mix for (market, year) under the run's GWP vintage.

    TWO-PASS and deterministic: an exact GWP-vintage match always beats a vintage-less row,
    regardless of insertion order. A single query ordered by id would let a newer
    vintage-less row shadow an older exact-vintage one purely by when it was typed.

    Returns a snapshot dict; `status` is a STATEMENT_STATUSES value.
    """
    return rate_among([] if not mkey or not year else db.query(ResidualMixRate).filter(
        ResidualMixRate.market == mkey, ResidualMixRate.year == year).order_by(
        ResidualMixRate.id.desc()).all(), run_gwp_set)


def rate_among(rows: Sequence, run_gwp_set: Optional[str]) -> dict:
    """`resolve_reference_rate` over `rows`, the rates on file for one (market, year), newest
    first."""
    row, gwp_match = None, None
    if run_gwp_set:
        row = next((r for r in rows if (r.gwp_set or "").upper() == run_gwp_set.upper()), None)
        if row is not None:
            gwp_match = "matched"
    if row is None:
        # The source states no vintage (AIB publishes a CO2-focused mix with none).
        row = next((r for r in rows if r.gwp_set is None), None)
        if row is not None:
            gwp_match = "matched_gwp_unstated"
    if row is None:
        # Rows exist for this market/year but only under another GWP vintage. Applying one
        # would silently mix vintages, so it prices at grid and warns instead.
        return {"status": "unresolved_no_reference_data", "rate": None,
                "reference_rate_id": None, "reference_rate_kg_per_kwh": None,
                "gwp_match": None, "gas_basis": None, "publisher": None,
                "publication": None, "gwp_vintage_mismatch": bool(rows)}

    if row.status == "not_published":
        # A first-class ATTESTED absence — a fact an assurer needs, not an empty result.
        return {"status": "not_published", "rate": None,
                "reference_rate_id": row.id, "reference_rate_kg_per_kwh": None,
                "gwp_match": gwp_match, "gas_basis": row.gas_basis,
                "publisher": row.publisher, "publication": row.publication,
                "gwp_vintage_mismatch": False}
    return {"status": "reference_rate", "rate": row.kg_co2e_per_kwh,
            "reference_rate_id": row.id,
            "reference_rate_kg_per_kwh": row.kg_co2e_per_kwh,
            "gwp_match": gwp_match, "gas_basis": row.gas_basis,
            "publisher": row.publisher, "publication": row.publication,
            "gwp_vintage_mismatch": False}


def _pct(part: float, whole: float) -> Optional[float]:
    return round(100.0 * part / whole, 2) if whole > 0 else None


def scope2_residual_mix_completeness(db: Session, run, *, as_computed: bool = False) -> dict:
    """Blockers + warnings for one run's Scope 2 residual-mix treatment.

    Reads ONLY frozen state (RunResidualMixStatement), except RM-B5, which deliberately
    re-reads the reference table to detect an in-place edit of append-only data.

    `as_computed`: in the words the run was filed in, which the evidence pack's content_hash
    covers (`remedies.GateTexts`). Without it each text names the call that clears it.
    """
    gate = _residual_gate(db, run)
    return gate if as_computed else remedies.served(gate)


def residual_mix_blockers(db: Session, run) -> list:
    """The blockers alone, for a report that prints no other text of this: what clears each of
    3,000 warnings nobody was shown was worked out as well."""
    return _residual_gate(db, run)["blockers"].served()


def _residual_gate(db: Session, run) -> dict:
    blockers, warnings = remedies.GateTexts(), remedies.GateTexts()
    again, rates = remedies.Recompute(db, run, _residual_gate), scope2_steps.Rates(db, run)
    read, told = {}, {}

    def recompute(key, step=None, *args, **kw):
        """`step`: what is put right first, asked for only when the text is served, and once
        for a gate that says the same of every market or every year. `key`: the kind of text,
        and the market and year it is about."""
        def text() -> str:
            def first() -> Optional[str]:
                asked = (step, args, *kw.items())
                if asked not in read:
                    read[asked] = step(rates, *args, **kw)
                return scope2_steps.spelled_out(told, key, read[asked])
            return again(key, step and first, select="run_id")
        return text
    version = getattr(run, "scope2_residual_mix_version", None)
    rows = db.query(RunResidualMixStatement).filter(
        RunResidualMixStatement.run_id == run.id).order_by(
        RunResidualMixStatement.id).all()

    # LEGACY BRANCH — first and short-circuiting. Every rule below is structurally
    # unreachable for a run frozen before the requirement existed. scope2_residual_mix_
    # completeness is re-evaluated at RENDER time on already-filed runs, so without this
    # the change would retroactively block history — the cliff a previous phase rejected.
    if version is None:
        warnings.refuse(
            "legacy", "this run predates the Scope 2 residual-mix requirement: uncovered "
                      "market-based load was priced at the LOCATION grid average, which double "
                      "counts attributes other purchasers claimed and UNDERSTATES the "
                      "market-based figure",
            recompute("legacy"), filed=" — recompute to price it at the residual mix")
        return {"assessable": True, "legacy": True, "blockers": blockers,
                "warnings": warnings, "statements": []}

    total_kwh = sum((r.kwh_contractual + r.kwh_priced_at_residual + r.kwh_priced_at_grid)
                    for r in rows)
    gap_total = sum(r.gap_consolidated_co2e_kg for r in rows)

    # Which markets carry a rank-0 CONTRACTUAL claim — an org taking credit for attributes
    # in a market. An org-supplied residual_mix instrument is NOT an attribute claim and
    # must not arm RM-B2.
    claimed_markets = {(r.market_key, r.year_key) for r in rows
                       if r.kwh_contractual > _EPS_KWH}

    for r in rows:
        m, y = r.market_key, r.year_key
        where = f"market {m} / {y}"
        if (r.kwh_priced_at_grid > _EPS_KWH
                and (m == MARKET_UNKNOWN or y == YEAR_UNKNOWN)):
            # RM-B1 — org-fixable: the platform cannot look up a market it was not told.
            key, no_market = f"unknown {where}", m == MARKET_UNKNOWN

            def lacks(what: str) -> str:
                return (f"Scope 2: {r.kwh_priced_at_grid:.0f} kWh of uncovered electricity has "
                        f"no {what} — the residual mix cannot be resolved, so it was priced at "
                        f"the grid average and the market-based figure is UNDERSTATED")
            blockers.refuse(key, lacks("market" if no_market else "parseable date"),
                            recompute(key, scope2_steps.market_or_day, market=no_market),
                            was=lacks("market (set activities.geo)") if no_market else None)
        if (r.kwh_priced_at_grid > _EPS_KWH and m != MARKET_UNKNOWN
                and y != YEAR_UNKNOWN and (m, y) in claimed_markets):
            # RM-B2 — the org claims attributes in this market for part of its load while
            # pricing the rest as if the grid still held average attributes. That is the
            # double count, and here it is the org's own claim that creates it.
            key = f"claimed {where}"
            blockers.refuse(
                key, f"Scope 2 ({where}): you claim contractual instruments in this market but "
                f"{r.kwh_priced_at_grid:.0f} kWh of uncovered load was priced at the GRID "
                f"AVERAGE because no residual mix is on file — that double counts the "
                f"attributes others claimed", recompute(key, scope2_steps.residual_rate, m, y),
                filed=". Load the published residual mix, record an attested not_published "
                      "row, or supply your supplier's residual rate")
        if (r.rate_kg_co2e_per_kwh is not None and r.grid_rate_avg_kg_per_kwh
                and r.gwp_match != "unverified"
                and r.rate_kg_co2e_per_kwh
                < r.grid_rate_avg_kg_per_kwh * (1 - RESIDUAL_INVERSION_TOLERANCE)):
            # RM-B3 — arithmetically impossible for a correct residual mix. The rate is
            # still applied AS GIVEN; max()-ing it up to the grid rate would invent a number.
            blockers.refuse("below_grid", **said_apart(
                lambda rate, grid:
                f"Scope 2 ({where}): the applied residual mix "
                f"{rate} is BELOW the grid average "
                f"{grid} kgCO2e/kWh — impossible for a residual "
                f"mix, which has other purchasers' clean attributes removed. Check the "
                f"market key, year, unit and source "
                f"({'org instrument' if r.status == 'org_instrument' else 'reference table'})",
                r.rate_kg_co2e_per_kwh, r.grid_rate_avg_kg_per_kwh, 5))
        _org_rate = r.org_rate_kg_co2e_per_kwh
        if (r.instrument_id is not None and r.reference_rate_kg_co2e_per_kwh is not None
                and _org_rate is not None
                and _org_rate
                < r.reference_rate_kg_co2e_per_kwh * (1 - RESIDUAL_INVERSION_TOLERANCE)):
            # RM-B4 — frozen-vs-frozen: an org rate that undercuts the published one.
            blockers.refuse("below_published", **said_apart(
                lambda own, published:
                f"Scope 2 ({where}): your own residual rate {own} is "
                f"BELOW the published residual mix "
                f"{published} kgCO2e/kWh — substantiate the "
                f"lower rate or price at the published mix",
                _org_rate, r.reference_rate_kg_co2e_per_kwh, 5))
        # Scoped to buckets whose UNCOVERED load actually depended on this row — either
        # priced against it, or relying on its attested absence. A fully-contractual
        # bucket had no uncovered load at all, so an edit to a row it never consulted must
        # not retroactively block a filed run over admin-owned data the org cannot fix.
        if (r.reference_rate_id is not None
                and (r.kwh_priced_at_residual > _EPS_KWH or r.kwh_priced_at_grid > _EPS_KWH)):
            live = db.get(ResidualMixRate, r.reference_rate_id)
            if live is None or live.kg_co2e_per_kwh != r.reference_rate_kg_co2e_per_kwh:
                # RM-B5 — residual_mix_rates is append-only BY CONTRACT. An in-place edit
                # means a filed figure no longer reproduces from the series as entered.
                blockers.append(
                    f"Scope 2 ({where}): the residual-mix row this run priced against "
                    f"(id {r.reference_rate_id}) has been {'DELETED' if live is None else 'EDITED IN PLACE'} "
                    f"— that table is append-only; corrections must be INSERTed so the "
                    f"filed figure still reproduces")

        # RM-W9 — ALLOCATION ORDER SENSITIVITY. A contractual instrument that covers only
        # part of a market's load must be applied to SOME of it, and when the remainder
        # falls back to each line's OWN grid rate (no residual mix on file) the choice of
        # which line was covered moves the disclosed market total. Today that choice is
        # made by row order — arbitrary and undisclosed.
        #
        # The platform does NOT resolve it by picking a favourable order: covering the
        # dirtiest load first would MINIMISE the reported figure, which is precisely the
        # understating direction the doctrine forbids. It discloses the sensitivity and
        # bounds it instead, and names the real resolution — a published residual mix
        # prices ALL uncovered load in the market at one rate, which makes the question
        # disappear entirely.
        _lo, _hi = r.grid_rate_min_kg_per_kwh, r.grid_rate_max_kg_per_kwh
        if (r.kwh_contractual > _EPS_KWH and r.kwh_priced_at_grid > _EPS_KWH
                and _lo is not None and _hi is not None and _hi > _lo):
            _swing = r.kwh_contractual * (_hi - _lo)
            key = f"order {where}"
            warnings.refuse(
                key, f"Scope 2 ({where}): the market total is ORDER-SENSITIVE. A contractual "
                f"instrument covers {r.kwh_contractual:.0f} kWh of this market while "
                f"{r.kwh_priced_at_grid:.0f} kWh falls back to per-line grid rates spanning "
                f"{_lo:.5f}-{_hi:.5f} kgCO2e/kWh, so WHICH load the instrument covered "
                f"moves the figure by up to {_swing:.2f} kgCO2e and that choice is "
                f"currently made by row order", recompute(key, scope2_steps.residual_rate, m, y),
                filed=". Load the published residual mix: it prices all uncovered load in the "
                      "market at one rate and the sensitivity vanishes")

        if r.unpriceable_lines:
            key = f"unit {where}"
            warnings.refuse(
                key, f"Scope 2 ({where}): {r.unpriceable_lines} electricity line(s) could not "
                f"be converted to kWh, so their market-based figure fell back to the location "
                f"factor and no residual mix could be applied",
                recompute(key, scope2_steps.priced_per_line), filed=" — fix the unit")

        # --- warnings ---
        if (r.kwh_priced_at_grid > _EPS_KWH and (m, y) not in claimed_markets
                and m != MARKET_UNKNOWN and y != YEAR_UNKNOWN):
            key = f"unpublished {where}"
            warnings.refuse(
                key, f"Scope 2 ({where}): no residual mix "
                f"{'is published' if r.publisher else 'is on file'} — "
                f"{r.kwh_priced_at_grid:.0f} kWh "
                f"({_pct(r.kwh_priced_at_grid, total_kwh)}% of electricity) priced at the "
                f"grid average. The market-based figure is UNDERSTATED by an amount that "
                f"cannot be quantified without a published rate: the residual mix is "
                f"always >= the grid average, so the shortfall is >= 0 with no computable "
                f"upper bound", recompute(key, scope2_steps.residual_rate, m, y),
                filed=". Load the rate to price and size it")
        if r.gwp_vintage_mismatch:
            key = f"vintage {where}"
            warnings.refuse(
                key, f"Scope 2 ({where}): a residual mix IS on file for this market and year "
                f"but only under a different GWP vintage than this run's {run.gwp_set} — "
                f"it was NOT applied (mixing vintages would be silent), so the load "
                f"priced at the grid average", recompute(key, scope2_steps.residual_rate, m, y),
                filed=f". Load the rate for {run.gwp_set}")
        if r.gwp_match == "matched_gwp_unstated":
            warnings.append(
                f"Scope 2 ({where}): the residual mix states no GWP vintage, so it could "
                f"not be verified against this run's {run.gwp_set}")
        if r.gas_basis == "co2":
            warnings.append(
                f"Scope 2 ({where}): the residual mix is CO2-only while the location "
                f"factor is CO2e — the platform will NOT gross it up; the market figure "
                f"omits the non-CO2 share of the uncovered load")
        if r.status == "org_instrument" and r.instrument_id is not None:
            from ..models import MarketInstrument
            inst = db.get(MarketInstrument, r.instrument_id)
            if inst is not None and not (inst.rate_source or "").strip():
                warnings.append(
                    f"Scope 2 ({where}): your residual rate carries no rate_source — "
                    f"record where it came from (supplier letter, national publication)")

    return {
        "assessable": True,
        "legacy": False,
        "version": version,
        "blockers": blockers,
        "warnings": warnings,
        "kwh_electricity_total": round(total_kwh, 6),
        "understatement_remaining_consolidated_kg": round(gap_total, 6),
        "statements": [{
            "market": None if r.market_key == MARKET_UNKNOWN else r.market_key,
            "year": None if r.year_key == YEAR_UNKNOWN else r.year_key,
            "status": r.status,
            "rate_kg_co2e_per_kwh": r.rate_kg_co2e_per_kwh,
            "reference_rate_kg_co2e_per_kwh": r.reference_rate_kg_co2e_per_kwh,
            "publisher": r.publisher,
            "gwp_match": r.gwp_match,
            "gas_basis": r.gas_basis,
            "kwh_contractual": round(r.kwh_contractual, 6),
            "kwh_priced_at_residual": round(r.kwh_priced_at_residual, 6),
            "kwh_priced_at_grid": round(r.kwh_priced_at_grid, 6),
            "grid_rate_avg_kg_per_kwh": r.grid_rate_avg_kg_per_kwh,
            "grid_rate_min_kg_per_kwh": r.grid_rate_min_kg_per_kwh,
            "grid_rate_max_kg_per_kwh": r.grid_rate_max_kg_per_kwh,
            "allocation_order_sensitive": bool(
                r.kwh_contractual > _EPS_KWH and r.kwh_priced_at_grid > _EPS_KWH
                and r.grid_rate_min_kg_per_kwh is not None
                and r.grid_rate_max_kg_per_kwh is not None
                and r.grid_rate_max_kg_per_kwh > r.grid_rate_min_kg_per_kwh),
            # Understatement still carried, on the CONSOLIDATED basis the disclosed
            # market total uses — an unweighted gap beside a weighted total is the
            # like-for-like error that bit the Cat 11 arithmetic check.
            "understatement_consolidated_kg": round(r.gap_consolidated_co2e_kg, 6),
        } for r in rows],
    }


OWN_RATE = ("residual mix", "org_instrument")


def uncovered_methods(statement) -> set:
    """How a run priced the load of one (market, year) no contractual instrument covered.

    The publisher and gas basis a statement freezes are the reference rate's, stated beside
    the organisation's own where both were on file. They say nothing of the own rate, so two
    years at it were refused as two methods when a mix was published for one of them."""
    x, out = statement, set()
    if x.kwh_priced_at_grid > _EPS_KWH:
        out.add(("grid average",))
    if x.kwh_priced_at_residual > _EPS_KWH:
        out.add(OWN_RATE if x.status == OWN_RATE[1]
                else ("residual mix", x.status, x.publisher, x.gas_basis))
    return out


def _uncovered_pricing(db: Session, run) -> tuple:
    """How a run priced its UNCOVERED Scope 2 load: ({market: {method}}, {(market, year):
    rate} for residual-priced buckets). Contractual kWh is left out on purpose — buying
    instruments is a real market-based change, not a change of method."""
    methods, rates = {}, {}
    for x in db.query(RunResidualMixStatement).filter(
            RunResidualMixStatement.run_id == run.id).all():
        if uncovered_methods(x):
            methods.setdefault(x.market_key, set()).update(uncovered_methods(x))
        if x.kwh_priced_at_residual > _EPS_KWH:
            rates[(x.market_key, x.year_key)] = x.rate_kg_co2e_per_kwh
    return methods, rates


def _describe(methods: set) -> str:
    return " + ".join(sorted(
        m[0] if len(m) == 1 else f"{m[0]} ({m[1]})" if m == OWN_RATE
        else f"{m[0]} ({m[1]}, {m[2] or 'publisher unstated'}, "
             f"{m[3] or 'gas basis unstated'})" for m in methods))


def residual_mix_comparable(db: Session, base_run, run, *, label_a: str = "base",
                            label_b: str = "current", select_a: Optional[str] = None,
                            select_b: Optional[str] = None) -> Optional[str]:
    """Why two runs' MARKET-based totals cannot be compared, or None if they can.

    A year-on-year 'reduction' spanning a residual-mix methodology change is an artefact,
    not abatement — the same trap the GWP-vintage guard closes for GRI 305-5.

    It must fire on EVIDENCE, not on the version stamp. Nothing is back-filled, so every
    pre-existing base run carries a NULL stamp: keying on the stamp alone would block the
    305-5 disclosure of every organisation on the platform — including orgs with no
    electricity at all, and the day-one case where no rate exists so nothing moved.

    It compares the PRICING METHOD per market, never the (market, year) keys. Residual
    mix is published per year, so two annual runs never share a key: a union of the two
    key sets called every year-on-year pair "priced differently" and refused the second-
    year filing of every organisation that prices residual mix. Comparing only the keys
    the runs SHARE is no fix either — a year priced at the grid average has no residual
    key at all, so grid-to-residual, the methodology change this gate exists for, would
    pass. A year's published rate is that year's factor, exactly as a location-based grid
    factor is, so 0.30 one year and 0.35 the next is the grid changing, not the method.
    What is refused:
      * a market the two runs both price, priced by a different method (grid average
        against residual mix, a published mix against the org's own supplier rate, a
        change of publisher or gas basis);
      * the SAME (market, year) priced at two different residual rates (the reference
        table gained a correction between the runs);
      * uncovered load with NO market, once either run prices at a residual — it was
        priced at the grid and cannot be paired with any market, so the gate cannot
        show it was not moved onto a residual between the runs;
      * a change of residual-mix policy version, once either run prices at a residual — a
        run from before the requirement left no statement of how it priced its load.
    Only MARKET-based figures are affected: no residual mix moves a Scope 1 or a
    location-based total, and the message says so.
    """
    (ma, ra), (mb, rb) = _uncovered_pricing(db, base_run), _uncovered_pricing(db, run)
    priced = lambda m: any(x[0] == "residual mix" for v in m.values() for x in v)  # noqa: E731
    if not priced(ma) and not priced(mb):
        return None                     # neither run priced anything at a residual
    va = getattr(base_run, "scope2_residual_mix_version", None)
    vb = getattr(run, "scope2_residual_mix_version", None)
    why = []
    if va != vb:
        why.append(f"the {label_a} run was computed under residual-mix policy "
                   f"{va or 'none (it predates the requirement)'} and the {label_b} run "
                   f"under {vb or 'none (it predates the requirement)'}")
    for m in sorted(set(ma) & set(mb) - {MARKET_UNKNOWN}):
        if ma[m] != mb[m]:
            why.append(f"market {m} was priced at {_describe(ma[m])} in the {label_a} run "
                       f"and at {_describe(mb[m])} in the {label_b} run")
    for k in sorted(set(ra) & set(rb)):
        if ra[k] != rb[k]:
            why.append(f"market {k[0]} / {k[1]} was priced at a residual mix of {ra[k]} "
                       f"kgCO2e/kWh in the {label_a} run and {rb[k]} in the {label_b} run")
    if MARKET_UNKNOWN in ma or MARKET_UNKNOWN in mb:
        why.append("uncovered load with no market (no geo on the activity) was priced at "
                   "the grid average, and it cannot be paired with a market the other run "
                   "priced at a residual mix")
    if not why:
        return None
    from .pair_remedies import one_price        # it reads this module
    return (f"market-based totals are not comparable: uncovered Scope 2 load was priced by "
            f"a different method in the two runs — {'; '.join(why)} — so the difference "
            f"includes a methodology change, not only abatement. Scope 1 and location-"
            f"based figures are unaffected. "
            + one_price(db, (label_a, base_run, select_a), (label_b, run, select_b)))

"""Identity of one market-instrument submission.

Lives in its own module because two places need the same answer and must not drift
apart: the write path, which refuses a replay, and the migration that backfilled rows
written before the column existed.

THE NORMALISATION HAS TO MATCH THE ALLOCATOR. `_InstrumentPool._applies` compares
markets as `.strip().upper()`, so "GB" and "gb" are the SAME market when coverage is
allocated. If identity here were case-sensitive, those two would be different
certificates on the way in and one certificate on the way out — two rows each declaring
the full volume against the same load, which is exactly the double-count this is for.
"""

import hashlib
import json
from typing import Optional

from . import remedies, scope2_steps

#: Bumped if the identifying field set changes. Rows carry the hash their version
#: produced, so a bump must be accompanied by a backfill, not a silent re-interpretation.
IDENTITY_VERSION = "mi-v1"


def market_key(market):
    """The market as the allocator compares it. None stays None — an undeclared market
    is not the empty string, and the two must not collapse into one identity."""
    if market is None:
        return None
    key = market.strip().upper()
    return key or None


def submission_hash(organisation_id: int, instrument_type: str, kg_co2e_per_kwh: float,
                    coverage_kwh, gwp_set, market, start_date, end_date) -> str:
    """Stable identity of one submission, over the NORMALISED identifying fields.

    `description` is deliberately excluded. It is prose attached to the certificate, not
    part of its substance, and including it would let a retry with a corrected typo
    create a second instrument and double the declared coverage. The safe direction of
    error is refusing a genuine second certificate, not accepting a duplicate.
    """
    blob = json.dumps(
        [IDENTITY_VERSION, organisation_id, (instrument_type or "").strip().lower(),
         repr(float(kg_co2e_per_kwh)),
         None if coverage_kwh is None else repr(float(coverage_kwh)),
         (gwp_set or "").strip().upper() or None,
         market_key(market),
         (start_date or None), (end_date or None)],
        separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def find_duplicate(db, model, organisation_id: int, *, instrument_type, kg_co2e_per_kwh,
                   coverage_kwh, gwp_set, market, start_date, end_date):
    """An existing instrument identical in SUBSTANCE, or None.

    Matched on the fields rather than on the stored hash, because a row written before
    the hash column existed carries NULL and would otherwise be invisible — the fix
    would protect only future rows while every instrument already in the database stayed
    freely duplicable. The hash and its unique index remain, for the race a query cannot
    close; this is the part that covers history.
    """
    from sqlalchemy import func

    key = market_key(market)
    q = db.query(model).filter(
        model.organisation_id == organisation_id,
        model.instrument_type == instrument_type,
        model.kg_co2e_per_kwh == kg_co2e_per_kwh,
        model.gwp_set == gwp_set,
        model.start_date.is_(None) if start_date is None else model.start_date == start_date,
        model.end_date.is_(None) if end_date is None else model.end_date == end_date,
    )
    # NULL coverage (unbounded) is its own value, not a wildcard, and NULL != NULL in SQL.
    q = q.filter(model.coverage_kwh.is_(None) if coverage_kwh is None
                 else model.coverage_kwh == coverage_kwh)
    q = q.filter(model.market.is_(None) if key is None
                 else func.upper(func.trim(model.market)) == key)
    return q.first()


def _unidentified_carrier(cov) -> Optional[tuple]:
    """(what a run's frozen statement calls for on Scope 2 load whose energy carrier nothing
    identified, how it ended as filed, those lines' activities), or None.

    Market instruments and the residual mix price electricity alone, and a line the engine
    cannot identify as electricity is priced at the grid average. That is its market figure
    only if it is not electricity. A REC for the whole load, held against 'UK electricity',
    surfaced nowhere (CC-05), and with no instrument held a published residual mix never
    priced 'power' either. Either way the market figure is not known, so it blocks. None
    for a statement that predates the check, or when identifying the carrier could not
    move the figure."""
    u = (cov or {}).get("unidentified_carrier") or {}
    unused = list(u.get("instruments_not_applied") or [])
    residual = list(u.get("residual_mix_not_applied") or [])
    if not (unused or residual):
        return None
    lines = list(u.get("activity_ids") or [])
    named = sorted(set(lines if unused else []) | set(residual))
    routes = ", ".join(f"POST /mappings/{i}/override?factor_id=" for i in named[:5])
    more = f" (and {len(named) - 5} more)" if len(named) > 5 else ""
    why = []
    if unused:
        why.append(f"contractual instrument(s) {unused} were applied to nothing: they are "
                   f"eligible for Scope 2 line(s) {lines}, and no certificate reached that load")
    if residual:
        why.append(f"the residual mix would price uncovered electricity in Scope 2 line(s) "
                   f"{residual}, and it was not applied (or their market or date is unknown, "
                   "so it cannot be ruled out)")
    says = ("market-based Scope 2 priced load at the grid average whose energy carrier "
            "nothing identifies (neither the activity category nor the bound factor names "
            "electricity, heat, steam or cooling), and as electricity it would be priced "
            f"otherwise: {'; '.join(why)}")
    filed = (f". Bind each line to a factor that names its carrier ({routes}{more}): an "
             "electricity factor brings the instruments and the residual mix to it, a heat, "
             "steam or cooling one states that they do not apply. Then recompute.")
    return says, filed, named


def over_declaration_gate(db, run, *, as_computed: bool = False) -> dict:
    """Blockers + warnings for one run's DECLARED contractual volume.

    The shared rule, with every renderer that publishes a market-based figure as a
    caller. It existed with one caller — the assurance readiness checklist — which meant
    a run declaring twice the certificate volume it consumed, and publishing a
    market-based Scope 2 of zero on the strength of it, sailed through all six
    disclosure renderers untouched. The defect was reachable by simply not asking for
    assurance.

    LEGACY RUNS ARE WARNED, NOT BLOCKED. A run frozen before the comparison existed
    carries no statement, and re-evaluating it at render time would retroactively
    invalidate a filing that was correct when made — the cliff
    `scope2_residual_mix_completeness` deliberately refuses, and this follows it.

    The ASSURANCE readiness check is stricter on purpose: there an unevaluated run does
    not pass, because that verdict is forward-looking ("can this be assured") and a
    readiness gate that passes over an absent figure is the failure mode it exists to
    close. A disclosure gate answers a different question about an already-filed run.

    `as_computed` as for `scope2_residual_mix_completeness`: the words content_hash covers.
    """
    gate = _volume_gate(db, run)
    return gate if as_computed else remedies.served(gate)


def _volume_gate(db, run) -> dict:
    blockers, warnings = remedies.GateTexts(), remedies.GateTexts()
    again = remedies.Recompute(db, run, _volume_gate)
    raw = getattr(run, "scope2_coverage_statement", None)
    if not raw:
        warnings.refuse(
            "legacy", "this run predates the Scope 2 declared-volume comparison: whether its "
                      "contractual instruments declared more certificate volume than the load "
                      "they covered was never evaluated",
            lambda: again("legacy", select="run_id"),
            filed=" — recompute to obtain the verdict")
        return {"assessable": False, "legacy": True, "blockers": blockers, "statement": None,
                "warnings": warnings}
    try:
        cov = json.loads(raw)
    except (TypeError, ValueError):
        warnings.append("the frozen Scope 2 declared-volume statement could not be read; treat "
                        "the market-based figure as unverified")
        return {"assessable": False, "legacy": False, "blockers": blockers, "statement": None,
                "warnings": warnings}

    if cov.get("over_declared") is True:
        excess = cov.get("over_declared_kwh")
        blockers.append(
            f"market-based Scope 2 OVER-DECLARED: contractual instruments declare "
            f"{cov.get('declared_contractual_kwh')} kWh against "
            f"{cov.get('load_kwh')} kWh of electricity load"
            + (f" (excess {excess} kWh)" if excess else "")
            + " — more certificate volume is claimed than was consumed, so the "
              "market-based figure overstates the renewable claim. "
            + str(cov.get("reason", "")))
    elif cov.get("determinable") is False:
        # Not "no". An unbounded contractual instrument claims the whole inventory with
        # no volume behind it, which is the shape of the defect, so it cannot publish.
        blockers.append(
            "market-based Scope 2 cannot be verified: contractual instrument(s) "
            f"{cov.get('unbounded_contractual_instruments')} declare no coverage_kwh, "
            "so the volume claimed over this inventory is unbounded and cannot be "
            "compared with the load consumed")
    # The run's own frozen verdict, never one made at render time: a run frozen before
    # the carrier check renders as it always did, so the content_hash of its evidence
    # pack (which holds this block) cannot move under it.
    unidentified = _unidentified_carrier(cov)
    if unidentified:
        says, filed, ids = unidentified
        blockers.refuse("carrier", says, lambda: again(
            "carrier", scope2_steps.name_the_carrier(db, run, ids), select="run_id"), filed=filed)
    return {"assessable": True, "legacy": False, "blockers": blockers,
            "warnings": warnings, "statement": cov}


COVERAGE_CHECK = "scope2_declared_coverage_within_load"


def readiness_check(db, run, kwh_contractual: float, *, as_computed: bool = False) -> tuple:
    """(check, passes, criterion, detail): Scope 2 volume honesty, of assurance.readiness_assessment.

    Frozen onto the run at calculation time, never re-derived from the live instrument table:
    a filed run's verdict must not change because a certificate was added or withdrawn
    afterwards.

    An UNEVALUATED run is not a passing run. A run frozen before this statement existed that
    nonetheless applied contractual instruments has no verdict, and letting it through is
    precisely the failure this check closes — a readiness gate that passes over an absent
    figure. A run that applied none has nothing to over-declare.
    """
    from .frozen import parse_detail
    cov = parse_detail(run.scope2_coverage_statement) if run.scope2_coverage_statement else None
    gate = _volume_gate(db, run)
    if not as_computed:
        gate = remedies.served(gate)
    if cov:
        # `is False` on purpose: None means "could not be decided" (an unbounded
        # contractual instrument), and an undecided claim does not pass.
        ok, why = cov.get("over_declared") is False, cov.get("reason", "")
        # Nor does Scope 2 load whose carrier nothing identified, where a certificate or
        # the residual mix would price it as electricity (CC-05): the renderers' shared
        # gate blocks on it, and readiness is not looser than they are.
        if _unidentified_carrier(cov):
            ok, why = False, gate["blockers"][-1]
    elif kwh_contractual > 0:
        ok, why = False, ("run was frozen before the over-declaration check existed and did "
                          "apply contractual instruments — recompute the run to obtain a "
                          "verdict" if as_computed else gate["warnings"][0])
    else:
        ok, why = True, "no contractual instrument applied to this run"
    return (COVERAGE_CHECK, ok,
            "GHG Protocol Scope 2 Guidance Ch. 4 — a contractual instrument covers at most "
            "the consumption matched to it; declaring more volume than was consumed "
            "overstates the market-based figure", why)

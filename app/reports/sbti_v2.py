"""SBTi V2.0 report over an immutable run.

Reads only what the run froze, like every other renderer, so a filed assessment
does not move when activities are re-mapped.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import CalculationRun, RunScope3Declaration
from ..services.frozen import parse_detail
from ..services.comparability import cross_run_gates
from ..services.calc import scope_declaration_completeness
from ..services.ghgp import PASSING_STATUSES, UNASSIGNED_SOURCES
from ..services.remedies import categorise, steps
from ..services.remedy_steps import screen
from ..services.run_integrity import (
    base_period_recomputation, boundary_gate, currency_gate, period_call, recompute_remedy,
    run_integrity_gate, scope_variation, whose_dates,
)
from ..services.sbti_v2 import (
    SBTI_V2_VERSION, HIGH_INCOME_SCOPE12_TCO2E,
    company_category, significance, target_boundary,
    recalculation_triggers,
    version_applicability,
)


def _scope3_by_category(db: Session, run: CalculationRun) -> tuple:
    """(tCO2e per GHGP Scope 3 category, the unassigned bucket), from FROZEN line detail.

    A Scope 3 line with no category used to be dropped (`if isinstance(cat, int)`), so
    its tonnes left the categories 1-14 denominator and every surviving share grew: a
    20 t car-travel line the engine would not guess between Cat 6 and Cat 7 reported
    the run's largest category at 0%, while /reports/scope3_inventory blocked disclosure
    of the same run. The line now goes to an unassigned bucket `significance()` refuses
    over.

    The predicate is the inventory table's (app/reports/scope3.scope3_by_ghgp_category):
    no frozen category, or a source in UNASSIGNED_SOURCES. A frozen category that is not
    an integer from 1 to 15 is unassigned too, never discarded.
    """
    from ..models import EmissionLineItem
    rows = db.query(EmissionLineItem.details, EmissionLineItem.co2e,
                    EmissionLineItem.activity_id).filter(
        EmissionLineItem.run_id == run.id,
        EmissionLineItem.method == "location",
        EmissionLineItem.scope == "3").all()
    out = {}
    unassigned = {"tco2e": 0.0, "line_count": 0, "lines_with_tonnage": 0,
                  "by_activity_category": {}, "by_source": {}, "candidates": {}, "lines": {}}
    for details, co2e, activity_id in rows:
        d = parse_detail(details)
        cat = d.get("ghgp_category")
        src = d.get("ghgp_category_source") or "unassigned"
        t = (co2e or 0.0) / 1000.0
        if (cat is None or src in UNASSIGNED_SOURCES or isinstance(cat, bool)
                or not isinstance(cat, int) or not 1 <= cat <= 15):
            unassigned["tco2e"] += t
            unassigned["line_count"] += 1
            unassigned["lines_with_tonnage"] += 1 if t else 0
            ac = d.get("activity_category") or "?"
            unassigned["by_activity_category"][ac] = \
                unassigned["by_activity_category"].get(ac, 0) + 1
            unassigned["by_source"][src] = unassigned["by_source"].get(src, 0) + 1
            unassigned["lines"].setdefault(src, []).append((activity_id, ac))
            # None, not []: no candidates recorded means any category, not none.
            cands = d.get("ghgp_category_candidates")
            if cands:
                unassigned["candidates"][ac] = sorted(cands)
            else:
                unassigned["candidates"].setdefault(ac, None)
            continue
        out[cat] = out.get(cat, 0.0) + t
    return out, unassigned


def _decided_categories(db: Session, run: CalculationRun) -> Optional[set]:
    """The categories the run's frozen Scope 3 screen DECIDED on; None if it froze none.

    compute_co2e freezes fifteen rows on every run, a category never screened as
    'undeclared', so the rows alone say nothing: reading them as "inventoried" counted
    every unscreened category as measured at zero. Only a status that can stand in a
    disclosed inventory (ghgp.PASSING_STATUSES) is a decision; 'not_measured' is a
    declared data gap and 'undeclared' is no statement at all.
    """
    rows = db.query(RunScope3Declaration.category, RunScope3Declaration.status).filter(
        RunScope3Declaration.run_id == run.id).all()
    if not rows:
        return None
    return {c for c, s in rows if isinstance(c, int) and s in PASSING_STATUSES}


def _measured(db: Session, run: CalculationRun) -> tuple:
    """(significance over the frozen lines and statuses, the decided set or None, the Scope 3
    lines of no category)."""
    by_cat, unassigned = _scope3_by_category(db, run)
    decided = _decided_categories(db, run)
    return (significance(by_cat, inventoried=decided, unassigned=unassigned), decided,
            unassigned["lines"])


def _left_out(sig: dict) -> bool:
    return bool(sig.get("categories_not_inventoried") or sig.get("unassigned_scope3_lines"))


def _measure_all(db: Session, run: CalculationRun, sig: dict, lines: dict, select: str) -> str:
    """The run whose categories 1-14 are all decided on and all placed."""
    if run.reporting_period_id is None:
        return period_call(run)                 # a screen is of a period
    return recompute_remedy(
        db, run, select=select, clears=lambda r: not _left_out(_measured(db, r)[0]),
        first=steps(screen(db, run), categorise(db, run, lines)))


def _run_significance(db: Session, run: CalculationRun, *, select: str) -> tuple:
    """(significance over the run's frozen lines and screen, the decided set or None).

    A status is a decision only where the product's own completeness gate accepts the
    screen, the rule C4 reads (sbti_criteria.screen_blockers, less B5, which the
    unassigned bucket answers). A category declared INCLUDED with no line under it, or
    excluded on an estimate above its own threshold, counted as decided and so as
    measured at zero: it took a 0% share and left the C14.1 boundary over a run GET
    /reports/scope3_inventory refuses. A run that froze no screen keeps the legacy
    reading (the anti-cliff in sbti_v2_report)."""
    from ..services.sbti_criteria import screen_blockers
    sig, decided, lines = _measured(db, run)
    if _left_out(sig):
        sig["reason"] += f" {_measure_all(db, run, sig, lines, select)}"
    refused = screen_blockers(db, run)[0] if decided is not None else []
    if refused and (sig.get("determinable") or sig.get("denominator_tco2e") == 0.0):
        sig = {
            "determinable": False,
            "reason": "the run's Scope 3 screen is refused by the product's own "
                      "completeness gate (GET /reports/scope3_inventory): "
                      + "; ".join(refused) + ". A category the screen got wrong cannot be "
                      "given a share, so no 5% test stands on it",
            "denominator_tco2e": None, "significant": [], "shares": {},
            "categories_not_inventoried": [], "scope3_screen_blockers": refused,
        }
    return sig, decided


def sbti_v2_report(db: Session, run: CalculationRun, *,
                   turnover_eur: Optional[float] = None,
                   fte: Optional[int] = None,
                   balance_sheet_eur: Optional[float] = None,
                   high_income_country: Optional[bool] = None,
                   base_run: Optional[CalculationRun] = None,
                   covered_categories: Optional[list] = None,
                   covered_basis: Optional[str] = None) -> dict:
    """`covered_categories` is the near-term Scope 3 target boundary the caller supplied
    (app/services/sbti_v2_boundary.py reads it from a named target or a stated list),
    None when none was supplied. None is not [] and is never coerced to it: an unread
    target is not a target that covers nothing."""
    # Which categories the run's FROZEN Scope 3 screen actually decided on. Without this,
    # a category with no lines is indistinguishable from one measured at zero: it left the
    # denominator, took a 0.0% share, and dropped out of the C14.1 required boundary — a
    # positive finding manufactured from an absence. (`_decided_categories` reads the
    # STATUS: every run freezes fifteen rows, so reading their presence decided nothing.)
    #
    # ANTI-CLIFF: a run computed before declarations were frozen has no rows here. Passing
    # an empty set would declare all fourteen categories un-inventoried and retroactively
    # block every legacy run, so the stricter rule applies only where a screen was frozen.
    # A NULL sentinel is evidence about the run, not a missing value.
    computed_sig, declared = _run_significance(db, run, select="run_id")
    # THE SCOPE SPLIT IS NOT AN INPUT TO SIGNIFICANCE — IT DEFINES THE DENOMINATOR.
    # `_scope3_by_category` buckets every line the run froze as scope "3", and an activity
    # category outside SCOPE_RULES is defaulted to Scope 3 and frozen `assumed_scope3`. So
    # on a run whose categories all miss that dict the ENTIRE inventory — purchased steam
    # (really Scope 2) and a refrigerant leak (really Scope 1) included — enters the
    # categories-1-14 denominator as Scope 3 category emissions. Measured on the matched
    # fixture: the denominator reports 43.096 tCO2e with category 1 at a 100% share, where
    # the same sources, quantities and factor values with RECOGNISED categories have no
    # Scope 3 at all. Those are emissions provably not in Scope 3 setting the 5% test.
    #
    # REFUSED, NOT CAVEATED, and the file's own note is the reason why rather than against:
    # significance is determined on the PHYSICAL inventory, so it rests on that inventory's
    # scope split exactly as the mandatory Scope 1 + 2 figure does. A guessed split makes
    # the answer unknown, not merely uncertain, and `target_boundary` turns the 5% set into
    # a conformance verdict — a genuinely significant category screened out as immaterial
    # states the wrong required boundary.
    #
    # The refusal reuses the shape `significance()` already returns when a category was
    # never inventoried, so `target_boundary()` derives its own refusal from it through
    # machinery that exists instead of a second partial copy of the rule. `denominator_tco2e`
    # is None, not 0.0: unknown is a different fact from measured-at-zero, which is what the
    # declared-scope run with no value chain legitimately reports.
    _scope_gate = scope_declaration_completeness(db, run)
    # And the run's total must be a sound measurement of its own period. A run that
    # EXCLUDED a line it could not compute is missing that line's category from both the
    # numerator and the 5% denominator: 600,000 km of car travel excluded on a unit left
    # categories 5 and 6 "significant" at 77% and 23% of a 6.25 t denominator whose true
    # value was 108.85 t, with category 7 — 94% of it — gone. Stale and empty runs are the
    # same refusal for the same reason; one gate asks all three (services.run_integrity).
    # And it must be the total of the boundary declared now. Each entity's Scope 3 is counted
    # at its share, so correcting one moves every category's share of the denominator: a
    # category at 5.17% with a venture counted at 40% is 2.37% with it at 90%.
    _integrity = run_integrity_gate(db, run, label="current",
                                    quantity="the 5% significance test", select="run_id")
    _edited = boundary_gate(db, run, label="current", quantity="the 5% significance test")
    _unsound = " and ".join(
        (["an inventory missing what the run did not cover"] if _integrity else [])
        + (["consolidation shares no longer declared"] if _edited else []))
    if _edited:
        _integrity.append(_edited)
    if _integrity and not _scope_gate["blockers"]:
        sig = {
            "determinable": False,
            "reason": "the run is not a sound measurement of its own period — "
                      + "; ".join(_integrity)
                      + ". Every share and the categories 1-14 denominator would be "
                        f"computed over {_unsound}.",
            "denominator_tco2e": None,
            "significant": [], "shares": {},
            "categories_not_inventoried": [],
            "run_integrity_blockers": _integrity,
        }
    elif _scope_gate["blockers"]:
        sig = {
            "determinable": False,
            "reason": "the scope split this run froze is not a declaration — "
                      + "; ".join(_scope_gate["blockers"])
                      + ". Every line assumed into Scope 3 enters the categories 1-14 "
                        "denominator, so the 5% significance test and the C14.1 target "
                        "boundary derived from it would be computed against a denominator "
                        "inflated by emissions that are not Scope 3 at all.",
            "denominator_tco2e": None,
            "significant": [], "shares": {},
            "categories_not_inventoried": [],
            "scope_declaration_blockers": _scope_gate["blockers"],
            "assumed_scope3_by_category": _scope_gate["assumed_scope3_by_category"],
            "lines_unassessable": _scope_gate["lines_unassessable"],
        }
        if _integrity:
            sig["run_integrity_blockers"] = _integrity
            sig["reason"] += " And: " + "; ".join(_integrity) + "."
    else:
        sig = computed_sig

    # C8.3 recalculation triggers. README listed these as shipped while the function had
    # ZERO callers — measurable, correct, and unreachable. Supplying a base run makes the
    # comparison, and omitting it OMITS THE KEY rather than reporting a bare False: "we
    # were not asked" is not "no recalculation is required".
    recalculation = None
    if base_run is not None:
        base_sig, _ = _run_significance(db, base_run, select="base_run_id")
        # The same question every other two-run comparison has to ask. C8.3 asks which
        # categories CROSSED the 5% line; across a boundary change or a GWP vintage the
        # shares moved for reasons that have nothing to do with the company's emissions,
        # so a "crossing" would be an artefact of the comparison.
        # Without the market-based gate: significance reads Scope 3 lines, which no Scope 2
        # pricing change can move. (The per-scope test below compares the base run with
        # its own recomputation, not with the current run, so this pair's pricing does
        # not enter it; a pricing change between THOSE two runs would show in its
        # market-based Scope 2 line.) Without the pedigree gate: no uncertainty interval
        # is published here. And frozen questions only: a stale base year is MEASURED
        # below, against its recomputation, rather than refused.
        blockers = cross_run_gates(db, base_run, run, label_a="base", label_b="current",
                                   quantity="the C8.3 recalculation test",
                                   measures="a change in significance", market_based=False,
                                   uncertainty=False, live=False, select_a="base_run_id",
                                   select_b="run_id")
        # The current run is judged TODAY, so it must also be current against its data.
        blockers += [b for b in run_integrity_gate(
            db, run, label="current", quantity="the C8.3 recalculation test",
            select="run_id") if b not in blockers]
        # Each run against the boundary declared now, not only against the other
        # (`cross_run_gates`): two that froze one outdated boundary match, and "no
        # recalculation required" is then said of a base year nobody declares any more.
        # Refused, not measured as a stale base year is below: C8.3's test needs both runs
        # on one boundary, so the edited one has to be computed again whatever it showed.
        blockers += [b for b in (
            boundary_gate(db, _r, label=_label, quantity="the C8.3 recalculation test")
            for _label, _r in (("base", base_run), ("current", run))) if b]
        # `cross_run_gates` DOES now carry a scope gate (#106's `scope_basis_comparable`),
        # and it is not this one. That one asks whether the two runs share a scope BASIS,
        # so it fires on declared-vs-assumed and is SILENT when both runs are assumed —
        # the bases match. Verified: cross_run_gates(assumed, assumed) returns zero
        # blockers. Two runs guessed the same way are perfectly comparable to each other
        # and both still wrong, which is the blind spot a per-run question closes and an
        # equality test structurally cannot.
        #
        # So it stays here rather than being folded in: "is this one run's split a guess?"
        # is a different question from "can these two be subtracted?", and a single run can
        # have a guessed split with nothing to compare. Where the bases also differ both
        # fire, which is two true facts about the same pair, not a duplicate.
        #
        # Asked at all because WITHOUT it this block fails open on the refusal above:
        # `recalculation_triggers` withholds its crossing test when a significance
        # result is refused, and a guessed split must refuse every trigger here, not
        # only that one. Every OTHER significance refusal (unassigned Scope 3 tonnes, a
        # category never screened) withholds the crossing test alone, and
        # `recalculation_triggers` answers it three-valued: another trigger that fires
        # still decides, and with none firing the answer is None, not "no
        # recalculation is due".
        for _label, _r, _select in (("base", base_run, "base_run_id"),
                                    ("current", run, "run_id")):
            blockers.extend(
                f"{_label} run: {b}" for b in
                scope_declaration_completeness(db, _r, select=_select)["blockers"])
        # C8.3's per-scope trigger: a >= 5% change in any scope of the BASE YEAR. The
        # base year as the data now stands is a recomputation of its period; a base run
        # the product flags STALE (its data corrected after it was computed) with no
        # such recomputation cannot be measured, and "no recalculation required" over it
        # would be a guess.
        recomputed, variation = None, None
        if currency_gate(db, base_run, label="base", quantity="C8.3") is not None:
            recomputed = base_period_recomputation(db, base_run)
            if recomputed is None:
                # The remedy names the base run's period and GWP set: the recomputation
                # is found by those, so a bare POST /calculate/run (unscoped, AR6) never
                # becomes one and the refusal would only repeat.
                blockers.append(currency_gate(
                    db, base_run, label="base", select="base_run_id",
                    quantity="the C8.3 per-scope test (no recomputation of the base "
                             "period is on file to measure the change against)")
                    + " — the test then measures each scope of the base year against it")
            else:
                variation = scope_variation(db, base_run, recomputed)
        if blockers:
            recalculation = {
                "determinable": False,
                "base_run_id": base_run.id,
                "blockers": blockers,
                "reason": "the base and current runs are not comparable, so a category "
                          "appearing to cross the 5% line cannot be attributed to a "
                          "change in the inventory rather than to the comparison itself",
            }
        else:
            recalculation = recalculation_triggers(base_sig, sig, scope_variation=variation)
            recalculation["base_run_id"] = base_run.id
            recalculation["base_year_recomputation"] = None if recomputed is None else {
                "run_id": recomputed.id,
                # JSON has no infinity: a scope that went from zero is stated in words by
                # the trigger itself, and None here.
                "scope_variation_pct": {
                    k: (round(v * 100, 4) if v not in (float("inf"), float("-inf"))
                        else None) for k, v in variation.items()},
            }
            recalculation["scope_variation_basis"] = (
                f"the base run is stale against its own data, so each scope of the base "
                f"year is compared with run #{recomputed.id}, a sound and current "
                f"recomputation of {whose_dates(db, base_run, recomputed)} under the same "
                f"GWP vintage"
                if recomputed is not None else
                "the base run still matches its own period's data, so the base year has "
                "not varied since it was computed and no per-scope variation is measured")
    # company_category consults the INVENTORY in exactly one place: the A.1 high-income
    # test "scope 1+2 >= 10,000 tCO2e", and only where no turnover/FTE threshold has
    # already settled Category A. `_scope12_tco2e` sums scope IN ("1","2"), which on a run
    # whose split was guessed is a sum over ZERO rows — SQL SUM returns NULL — so the
    # figure arrives as None and that test cannot fire. Verified by execution: a
    # high-income company with a real Scope 1 + 2 of 12,000 tCO2e is Category A; with the
    # same emissions assumed into Scope 3 it falls through to Category B.
    #
    # That is exactly the harm this function's own docstring says it refuses — "defaulting
    # to Category B would let a large company past the Category A criteria that only apply
    # to it". It refuses when NOTHING is supplied; here turnover and FTE ARE supplied, so
    # it answers confidently over the one figure that went missing.
    cat = company_category(turnover_eur=turnover_eur, fte=fte,
                           scope12_tco2e=_scope12_tco2e(db, run),
                           balance_sheet_eur=balance_sheet_eur,
                           high_income_country=high_income_country)
    # All three conjuncts, because only their conjunction rests on the guess. A Category A
    # already established by turnover or FTE is reached before the high-income branch and
    # so is unaffected, and `company_category` consults the Scope 1 + 2 figure ONLY inside
    # that branch — so gating a wider set would refuse answers the guess never touched.
    #
    # `is not False`, not a truth test. The branch that reads the figure is excluded by a
    # DECLARED False and not by an undeclared None: with the country unknown AND the Scope
    # 1 + 2 figure assumed away, a high-income group over 10,000 tCO2e is Category A and
    # nothing in the run can rule that out. `company_category` already refuses an
    # undeclared country where the size tests alone decide it; this covers the case where
    # the emissions route is the decisive one and the emissions are what went missing.
    if ((_scope_gate["blockers"] or _integrity) and high_income_country is not False
            and cat.get("category") == "B"):
        cat = {
            "determinable": False, "category": None,
            "reason": "Category B here rests on a Scope 1 + 2 figure the run never "
                      "produced: " + "; ".join(_scope_gate["blockers"] + _integrity)
                      + ". In a high-income country the A.1 test 'scope 1+2 >= "
                        f"{HIGH_INCOME_SCOPE12_TCO2E:,} tCO2e' is what separates A from B "
                        "at this size, and "
                      + ("every tonne that would answer it was assumed into Scope 3, so B "
                         "cannot be distinguished from an A whose emissions were misfiled"
                         if _scope_gate["blockers"] else
                         f"the run's Scope 1 + 2 total is over {_unsound}, so B cannot be "
                         "distinguished from an A")
                      + ("" if high_income_country else
                         ". high_income_country was not supplied either, so neither half "
                         "of that test is known; pass False to state the group is not in "
                         "a high-income country, or take the steps above"),
            "scope_declaration_blockers": _scope_gate["blockers"],
            "run_integrity_blockers": _integrity,
        }
    from ..models import ReportingPeriod
    period_start = None
    if run.reporting_period_id:
        p = db.query(ReportingPeriod).filter(
            ReportingPeriod.id == run.reporting_period_id).first()
        from ..services.dates import stored_day   # a kept legacy start, as its day
        period_start = stored_day(getattr(p, "start_date", None)) if p else None

    return {
        "framework": "SBTi Corporate Net-Zero Standard V2.0",
        "standard_version": SBTI_V2_VERSION,
        "run": {"id": run.id, "created_at": run.created_at},
        "company_category": cat,
        "significance": sig,
        "recalculation": recalculation,
        "recalculation_note": (
            "C8.3 triggers are computed only when base_run_id is supplied. A null here "
            "means the comparison was not requested, NOT that no recalculation is due."
        ) if recalculation is None else None,
        "significance_basis": (
            "Categories the run's frozen Scope 3 screen decided on; one it never "
            "inventoried suspends the answer rather than counting as zero."
            if declared is not None else
            "This run predates frozen Scope 3 declarations, so an un-inventoried "
            "category cannot be told from one measured at zero. The shares below may be "
            "overstated by however much of categories 1-14 was never screened. "
            + recompute_remedy(
                db, run, select="run_id",
                clears=lambda r: _decided_categories(db, r) is not None)),
        "target_boundary": _boundary(sig, covered_categories, covered_basis),
        "version_applicability": version_applicability(period_start),
        # The gate's own finding, named, so a reader sees WHICH categories were assumed
        # rather than only that something was refused. Always present: on a clean run it
        # is the positive statement that the split was declared, which is not the same
        # fact as a refusal being absent.
        "scope_declaration": _scope_gate,
        "note": "Significance is determined on the PHYSICAL inventory. Market "
                "instruments are accounted separately and never netted into it "
                "(C5.4, C37.4).",
    }


def _boundary(sig: dict, covered: Optional[list], basis: Optional[str]) -> dict:
    tb = target_boundary(sig, covered_categories=covered)
    if basis is not None:
        tb["covered_basis"] = basis
    return tb


def _scope12_tco2e(db: Session, run: CalculationRun) -> Optional[float]:
    from ..models import EmissionLineItem
    from sqlalchemy import func
    v = db.query(func.sum(EmissionLineItem.co2e)).filter(
        EmissionLineItem.run_id == run.id,
        EmissionLineItem.method == "location",
        EmissionLineItem.scope.in_(("1", "2"))).scalar()
    return None if v is None else v / 1000.0

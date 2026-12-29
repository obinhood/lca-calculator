"""SBTi target criteria, each tested as its clause reads and reported as a named result.

`assess_ambition` used to answer one question: is the target's linear rate at or above
the floor of the ambition LABEL the target was given? So a well-below-2°C Scope 1+2
target passed at 2.5%/yr, a 3-year and a 20-year "near-term" target passed, a 2010 base
year passed, a long-term target to 2060 passed, and a company whose Scope 3 was most of
its footprint passed with a Scope 1+2 target alone. Each of those fails a numbered
criterion. The criteria as read here (clause numbers from SBTi Corporate Near-Term
Criteria V5.3.1, "NT", and SBTi Corporate Net-Zero Standard Criteria V1.3.1, "NZ"):

  base_year              NT C13, NZ C16: no earlier than 2015.
  near_term_timeframe    NT C13, NZ C17: 5 to 10 years from the date the target is
                         SUBMITTED for validation. NT/NZ R5: more than 10 years from
                         submission is a long-term target. NT/NZ R7: a 2030 target year
                         is exempt from the 5-10 year window.
  long_term_target_year  NZ C17: no later than 2050. A sector pathway that reaches net
                         zero earlier sets an earlier year; that is not assessed.
  ambition               NT C15/C16, NZ C19/C20: Scope 1 and 2 at a minimum of 1.5°C.
                         NT C18, NZ C22: near-term Scope 3 at a minimum of well-below
                         2°C. NT C20 fn 23, NZ C26: in a combined target each scope's
                         portion meets its own minimum.
  declared_ambition      Not an SBTi clause: a near-term target is also held to the floor
                         of the ambition it DECLARES (1.5C or WB2C). A Scope 3 target
                         labelled 1.5C at 3%/yr meets C18 and falls short of its own
                         label, and the two are reported apart so neither is misnamed.
  scope3_coverage        NT C4, NZ C4: relevant Scope 3 at 40% or more of Scope 1+2+3
                         must be in near-term targets, and NZ C4 puts all relevant Scope 3
                         in long-term targets. NT fn 27: boundary coverage is met
                         company-wide, not target by target, so another target of the
                         same horizon that covers Scope 3 discharges it. Under 40% (or no
                         Scope 3 at all, long-term) is met only over a base-run Scope 3
                         screen the product's own gate (ghgp.scope3_completeness) passes.
                         The share is read only from a base run that still matches its
                         period's data and the boundary declared now: over a STALE one,
                         or one whose boundary was edited since, it is undetermined.

The criteria print no annual rate. The 4.2%/yr (1.5°C) and 2.5%/yr (well-below 2°C)
linear floors, and the 90% depth for a long-term target (the NZ fn 26 worked example),
are this platform's approximations of the scenario minima the clauses refer to. Each is
a gate a target must at least clear, not proof that the SBTi would validate it.

Three-valued throughout: a criterion is met, failed, or undetermined (`met: None`, with
the reason and the input that would settle it). A failure decides the verdict whatever
else is unknown. An unknown that could change the verdict leaves it undetermined. An
input that cannot change it is not asked for.
"""
from typing import Optional

from sqlalchemy.orm import Session

from .finite import percent
from .ghgp import scope3_completeness
from .report_inputs import ReportInputError
from .sbti import (
    NET_ZERO_MIN_REDUCTION, SBTI_MIN_ANNUAL_RATE, _cat15_double_declared,
    implied_annual_rate, run_scoped_emissions_kg, scopes_from_coverage,
)

NT = "Near-Term Criteria V5.3.1"
NZ = "Net-Zero Standard V1.3.1"
EARLIEST_BASE_YEAR = 2015
NEAR_TERM_MIN_YEARS, NEAR_TERM_MAX_YEARS = 5, 10
R7_TARGET_YEAR = 2030
LONG_TERM_LATEST_YEAR = 2050
SCOPE3_TRIGGER_SHARE = 0.40
LONG_TERM_TYPES = ("long_term", "net_zero")
_TOL = 1e-9
# The opening words of ghgp.scope3_completeness's B5 blocker (Scope 3 lines with no GHGP
# category). If that text changes the filter stops matching and B5 leaves C4 open: the
# failure is a refusal, never a pass, and test_sbti_c4_screen pins it.
_B5_PREFIX = "Scope 3 lines carry no GHGP category"


def check_submission_year(submission_year: Optional[int], base_year: Optional[int],
                          target_year: Optional[int]) -> None:
    """Raise ReportInputError (a ValueError: 400 on the report route, its export and its
    checklist alike) unless base_year <= submission_year < target_year.

    C13 counts the near-term window from submission. A target is submitted once its
    base-year inventory exists, and before the year it is due, so a year outside that range
    is not a submission date. Counted anyway, 3000 for a 2035 target read as -965 years
    and failed C13, and 2031 for a 2030 target passed through R7 with the target year
    already gone. The remedy is a corrected input, so it is refused rather than judged."""
    if submission_year is None:
        return
    if base_year is not None and submission_year < base_year:
        raise ReportInputError(
            f"submission_year {submission_year} is before the target's base year "
            f"{base_year}: a target is submitted once its base-year inventory exists")
    if target_year is not None and submission_year >= target_year:
        raise ReportInputError(
            f"submission_year {submission_year} is not before the target year "
            f"{target_year}: a target is submitted for validation before the year it is "
            f"due, so none of it would lie ahead of the submission")


def _c(cid: str, name: str, clause: str, met: Optional[bool], reason: str, **extra) -> dict:
    return {"id": cid, "name": name, "clause": clause, "determinable": met is not None,
            "met": met, "reason": reason, **extra}


def _base_year(base_year: Optional[int], long_term: bool) -> dict:
    clause = f"{NZ} C16" if long_term else f"{NT} C13; {NZ} C16"
    name = "Base year no earlier than 2015"
    if base_year is None:
        return _c("base_year", name, clause, None, "the target has no base year")
    ok = base_year >= EARLIEST_BASE_YEAR
    return _c("base_year", name, clause, ok,
              f"base year {base_year} is {'no earlier than' if ok else 'before'} "
              f"{EARLIEST_BASE_YEAR}")


def _near_term_timeframe(base_year: int, target_year: int,
                         submission_year: Optional[int]) -> dict:
    cid, name = "near_term_timeframe", "Near-term timeframe: 5 to 10 years from submission"
    clause = f"{NT} C13 (R5, R7); {NZ} C17 (R7)"
    extra = {"submission_year": submission_year}
    if target_year == R7_TARGET_YEAR:
        return _c(cid, name, clause, True, "a 2030 target year is exempt from the 5-10 "
                  "year window (R7)", **extra)
    if submission_year is not None:
        # In range: check_submission_year refused a year before the base year or not
        # before the target year, so `years` is at least 1.
        years = target_year - submission_year
        if years < NEAR_TERM_MIN_YEARS:
            return _c(cid, name, clause, False,
                      f"target year {target_year} is {years} year(s) from submission in "
                      f"{submission_year}; C13 requires at least {NEAR_TERM_MIN_YEARS}",
                      years_from_submission=years, **extra)
        if years > NEAR_TERM_MAX_YEARS:
            return _c(cid, name, clause, False,
                      f"target year {target_year} is {years} years from submission in "
                      f"{submission_year}, over C13's {NEAR_TERM_MAX_YEARS}. Under R5 a "
                      f"target more than 10 years from submission is a long-term target, "
                      f"validated only under the Net-Zero Standard",
                      years_from_submission=years, **extra)
        return _c(cid, name, clause, True,
                  f"target year {target_year} is {years} years from submission in "
                  f"{submission_year}, within C13's 5 to 10", years_from_submission=years,
                  **extra)
    span = target_year - base_year
    if span < NEAR_TERM_MIN_YEARS:
        # Submission comes no earlier than the base year, so the target year is at most
        # `span` years from submission, whenever that was.
        return _c(cid, name, clause, False,
                  f"target year {target_year} is {span} year(s) after the base year "
                  f"{base_year}. A target is submitted no earlier than its base year, so "
                  f"it is at most {span} year(s) from submission, and C13 requires at "
                  f"least {NEAR_TERM_MIN_YEARS}", **extra)
    return _c(cid, name, clause, None,
              f"C13 counts 5 to 10 years from the date the target is submitted for "
              f"validation, which is not recorded here. Pass submission_year (the year "
              f"the target was or will be submitted) to have it judged; only a 2030 "
              f"target year (R7) is exempt", **extra)


def _long_term_target_year(target_year: int) -> dict:
    ok = target_year <= LONG_TERM_LATEST_YEAR
    return _c("long_term_target_year", "Long-term target year no later than 2050",
              f"{NZ} C17", ok,
              f"target year {target_year} is {'no later than' if ok else 'after'} "
              f"{LONG_TERM_LATEST_YEAR}. A sector pathway that reaches net zero earlier "
              f"sets an earlier year, which is not assessed here")


def clears_rate_floor(rate: Optional[float], floor: float) -> Optional[bool]:
    """THE comparison of an implied linear rate with a floor, for every consumer: the
    unrounded rate, within _TOL; None when there is no rate. The published
    implied_annual_linear_rate is rounded to 4 dp for display, and compared with the
    floor it passed 20.99% over five years (4.198%/yr) as 4.2%/yr."""
    return None if rate is None else rate + _TOL >= floor


def _near_term_ambition(rate: Optional[float], scopes: Optional[set]) -> dict:
    """The SBTi minimum for each scope covered. The target's own label is not read here:
    it is judged by `_declared_ambition`, which is not an SBTi clause."""
    cid, name = "ambition", "Ambition at the minimum for each scope covered"
    s12 = None if scopes is None else bool(scopes & {"1", "2"})
    s3 = None if scopes is None else "3" in scopes
    refs = (["C15", "C16"] if s12 is not False else []) + (["C18"] if s3 is not False else [])
    if s12 is not False and s3 is not False:
        refs.append("C20 (fn 23)")
    clause = f"{NT} {', '.join(refs) or 'C15, C18'}"
    hi, lo = SBTI_MIN_ANNUAL_RATE["1.5C"], SBTI_MIN_ANNUAL_RATE["WB2C"]
    extra = {"implied_annual_linear_rate": None if rate is None else round(rate, 4)}
    if rate is None:
        return _c(cid, name, clause, None, "the target year is not after the base year, "
                  "so there is no annual rate to judge", minimum_annual_rate=None, **extra)
    if scopes is not None and not scopes:
        return _c(cid, name, clause, None, "the target covers no scope",
                  minimum_annual_rate=None, **extra)
    if scopes is None:
        # Which floor binds depends on scopes nobody stated: a rate at or above the
        # strictest passes any of them, one under the loosest fails all of them.
        if clears_rate_floor(rate, hi):
            return _c(cid, name, clause, True, f"{rate:.2%}/yr clears the strictest "
                      f"floor, {hi:.1%}/yr", minimum_annual_rate=hi, **extra)
        if not clears_rate_floor(rate, lo):
            said = percent(100 * rate, 2, beside=100 * lo)
            return _c(cid, name, clause, False, f"{said}/yr is under every floor that could "
                      f"apply; the loosest is {lo:.1%}/yr", minimum_annual_rate=lo, **extra)
        said = percent(100 * rate, 2, beside=100 * hi)
        return _c(cid, name, clause, None, f"{said}/yr is between the Scope 3 floor "
                  f"({lo:.1%}/yr) and the Scope 1 and 2 floor ({hi:.1%}/yr), and the "
                  f"target's scope coverage was not given", minimum_annual_rate=None, **extra)
    floor = hi if s12 else lo
    why = []
    if s12:
        why.append("Scope 1 and 2 at 1.5°C (C15/C16): 4.2%/yr")
    if s3:
        why.append("Scope 3 at well-below 2°C (C18): 2.5%/yr")
    if s12 and s3:
        why.append("a combined target's percentage applies to each scope it combines, "
                   "and each portion must meet its own minimum (C20 fn 23), so the "
                   "Scope 1 and 2 floor binds")
    ok = clears_rate_floor(rate, floor)
    return _c(cid, name, clause, ok,
              f"{percent(100 * rate, 2, beside=None if ok else 100 * floor)}/yr linear is "
              f"{'at or above' if ok else 'below'} the {floor:.1%}/yr floor "
              f"({'; '.join(why)})", minimum_annual_rate=floor, **extra)


def _declared_ambition(rate: Optional[float], ambition: Optional[str]) -> Optional[dict]:
    """The floor of the ambition the target DECLARES; None when it declares none, and
    undetermined for a label the platform holds no floor for. A target is held to what it
    claims, but the claim is not an SBTi clause: a Scope 3 target labelled 1.5C at 3%/yr meets
    C18's well-below 2°C minimum and falls short of its own label. Folded into `ambition`, that
    shortfall was reported under C18, the one clause the target meets."""
    if not ambition:
        return None
    floor = SBTI_MIN_ANNUAL_RATE.get(ambition)
    cid, name = "declared_ambition", f"Rate at the floor of its declared {ambition} ambition"
    clause = ("the target's own ambition label, at this platform's floor for it; not an "
              "SBTi clause")
    extra = {"implied_annual_linear_rate": None if rate is None else round(rate, 4),
             "label_floor": floor}
    if floor is None:
        # POST /targets stores any string. A label with no floor was skipped in silence,
        # and the target met every criterion it was judged on: unknown, not a pass.
        return _c(cid, name, clause, None,
                  f"the target declares ambition {ambition!r}, for which this platform "
                  f"holds no floor (it holds {', '.join(sorted(SBTI_MIN_ANNUAL_RATE))}); "
                  f"set the target's ambition to one of those for this test to run", **extra)
    if rate is None:
        return _c(cid, name, clause, None, "the target year is not after the base year, "
                  "so there is no annual rate to judge", **extra)
    ok = clears_rate_floor(rate, floor)
    return _c(cid, name, clause, ok,
              f"{percent(100 * rate, 2, beside=None if ok else 100 * floor)}/yr linear is "
              f"{'at or above' if ok else 'below'} the {floor:.1%}/yr floor of the {ambition} "
              f"ambition the target declares. The SBTi minimum for each scope is the "
              f"ambition criterion's", **extra)


def _long_term_ambition(pct: float) -> dict:
    ok = pct + _TOL >= NET_ZERO_MIN_REDUCTION
    said = percent(100 * pct, 0, beside=None if ok else 100 * NET_ZERO_MIN_REDUCTION)
    return _c("ambition", "Long-term reduction depth", f"{NZ} C14, C19, C22 (fn 26)", ok,
              f"an absolute reduction of {said} is {'at or above' if ok else 'below'} "
              f"{NET_ZERO_MIN_REDUCTION:.0%}. The criteria require a residual consistent with "
              f"1.5°C pathways (C14); 90% is the depth in the fn 26 worked example and this "
              f"platform's approximation of it", minimum_reduction_pct=NET_ZERO_MIN_REDUCTION)


def _covers_scope3(coverage: Optional[str]) -> bool:
    try:
        return "3" in scopes_from_coverage(coverage)
    except ValueError:          # a stored coverage that does not parse covers nothing known
        return False


def _scope3_coverage(scopes: Optional[set], ev: Optional[dict], long_term: bool) -> dict:
    cid, name = "scope3_coverage", "Scope 3 in the targets where the criteria require it"
    clause = (f"{NZ} C4 (all relevant Scope 3 in long-term targets)" if long_term else
              f"{NT} C4 (coverage is company-wide, fn 27); {NZ} C4")
    horizon = "long-term" if long_term else "near-term"
    others = list((ev or {}).get("other_targets_covering_scope3") or [])
    # None, not []: a screen nobody checked is not a screen with nothing against it.
    screen = (ev or {}).get("screen_blockers")
    extra = {"covered_by_targets": others, "scope3_share_pct": None,
             "scope3_screen_blockers": screen}
    if ev is not None and not ev.get("scope_split_blockers") and not ev.get("base_run_currency"):
        s12, s3 = float(ev.get("scope12_kg") or 0.0), float(ev.get("scope3_kg") or 0.0)
        if s12 + s3 > 0:
            extra["scope3_share_pct"] = round(100.0 * s3 / (s12 + s3), 4)
    if scopes is not None and "3" in scopes:
        return _c(cid, name, clause, True, "this target covers Scope 3", **extra)
    if others:
        return _c(cid, name, clause, True,
                  f"{horizon} target(s) {others} of this organisation cover Scope 3, and "
                  f"boundary coverage is met company-wide (fn 27). Their own criteria are "
                  f"judged on their own reports", **extra)
    if ev is None:
        return _c(cid, name, clause, None, "no base-run evidence was read, so the Scope 3 "
                  "share is unknown", **extra)
    if ev.get("scope_split_blockers"):
        return _c(cid, name, clause, None,
                  "the base run's scope split is not a declaration ("
                  + "; ".join(ev["scope_split_blockers"]) + "), so its Scope 3 figure "
                  "cannot be read", **extra)
    if ev.get("base_run_currency"):
        return _c(cid, name, clause, None, ev["base_run_currency"], **extra)
    s12, s3 = float(ev.get("scope12_kg") or 0.0), float(ev.get("scope3_kg") or 0.0)
    open_bits = []
    if screen is None:
        open_bits.append("the base run's Scope 3 screen was not checked")
    elif screen:
        open_bits.append("the base run's Scope 3 inventory is refused by the product's own "
                         "completeness gate (GET /reports/scope3_inventory): "
                         + "; ".join(screen))
    if ev.get("financed_double_declared"):
        open_bits.append("Category 15 is declared both through activity lines and a PCAF "
                         "portfolio, so the financed figure is left out of the Scope 3 "
                         "total")
    passed = "over a Scope 3 screen the completeness gate passes" + (
        ". Its lines with no GHGP category are refused for disclosure, but they are in "
        "this Scope 3 total and cannot move the share" if ev.get("screen_unattributed")
        else "")
    if long_term:
        if s3 > 0:
            return _c(cid, name, clause, False,
                      f"the base run holds {s3 / 1000.0:,.6g} tCO2e of Scope 3 and no "
                      f"long-term target of this organisation covers Scope 3", **extra)
        if open_bits:
            return _c(cid, name, clause, None,
                      "the base run measures no Scope 3, but " + "; ".join(open_bits)
                      + ". Over a screen that is not shown complete, relevant Scope 3 "
                        "cannot be ruled out", **extra)
        return _c(cid, name, clause, True,
                  f"the base run measures no Scope 3, {passed}", **extra)
    if s12 + s3 <= 0:
        return _c(cid, name, clause, None, "the base run holds no Scope 1, 2 or 3 "
                  "emissions to take a share of", **extra)
    share = s3 / (s12 + s3)
    if share + _TOL >= SCOPE3_TRIGGER_SHARE:
        return _c(cid, name, clause, False,
                  f"Scope 3 is {share:.2%} of Scope 1+2+3 in the base run "
                  f"({s3 / 1000.0:,.6g} of {(s12 + s3) / 1000.0:,.6g} tCO2e), at or over "
                  f"C4's 40%, and no near-term target of this organisation covers "
                  f"Scope 3", **extra)
    said = percent(100 * share, 2, beside=100 * SCOPE3_TRIGGER_SHARE)
    if open_bits:
        return _c(cid, name, clause, None, f"Scope 3 measures {said} of Scope 1+2+3, under "
                  f"C4's 40%, but {'; '.join(open_bits)}. Over a Scope 3 figure that is not "
                  f"shown complete, the share may be higher", **extra)
    return _c(cid, name, clause, True, f"Scope 3 is {said} of Scope 1+2+3 in the base run, "
              f"under C4's 40%, {passed}", **extra)


def assess_criteria(target_reduction_pct: float, base_year: int, target_year: int,
                    ambition: Optional[str], target_type: str = "near_term", *,
                    scope_coverage: Optional[str] = None,
                    submission_year: Optional[int] = None,
                    scope3_evidence: Optional[dict] = None) -> dict:
    """Every criterion for the target's horizon, and the verdict over all of them.

    Raises ReportInputError for a submission_year outside [base_year, target_year)."""
    check_submission_year(submission_year, base_year, target_year)
    long_term = target_type in LONG_TERM_TYPES
    scopes = None if scope_coverage is None else scopes_from_coverage(scope_coverage)
    rate = implied_annual_rate(target_reduction_pct, base_year, target_year)
    if long_term:
        criteria = [_base_year(base_year, True), _long_term_target_year(target_year),
                    _long_term_ambition(target_reduction_pct),
                    _scope3_coverage(scopes, scope3_evidence, True)]
    else:
        criteria = [_base_year(base_year, False),
                    _near_term_timeframe(base_year, target_year, submission_year),
                    _near_term_ambition(rate, scopes),
                    _declared_ambition(rate, ambition),
                    _scope3_coverage(scopes, scope3_evidence, False)]
        criteria = [c for c in criteria if c is not None]
    failed = [c for c in criteria if c["met"] is False]
    open_ = [c for c in criteria if c["met"] is None]
    meets = False if failed else (None if open_ else True)

    def _list(cs):
        return "; ".join(f"{c['name']} ({c['clause']})" for c in cs)

    if failed:
        summary = f"fails {len(failed)} of {len(criteria)} criteria: {_list(failed)}"
    elif open_:
        summary = (f"cannot be judged on {len(open_)} of {len(criteria)} criteria: "
                   f"{_list(open_)}")
    else:
        summary = f"meets all {len(criteria)} criteria: {_list(criteria)}"
    out = {
        "target_type": target_type,
        "ambition": ambition,
        "scope_coverage": scope_coverage,
        "submission_year": submission_year,
        "implied_annual_linear_rate": round(rate, 4) if rate is not None else None,
        "criterion": summary,
        "criteria": criteria,
        "criteria_failed": [c["id"] for c in failed],
        "criteria_undetermined": [c["id"] for c in open_],
        "meets_minimum": meets,
        "basis": "Each criterion is tested as its cited clause reads. The criteria print "
                 "no annual rate: the 4.2%/yr and 2.5%/yr linear floors and the 90% "
                 "long-term depth are this platform's approximations of the scenario "
                 "minima the clauses refer to, a gate a target must clear and not a "
                 "validation by the SBTi.",
    }
    amb = next(c for c in criteria if c["id"] == "ambition")
    if long_term:
        out["minimum_reduction_pct"] = amb["minimum_reduction_pct"]
    else:
        # The rate meets_minimum asks for: the higher of the SBTi floor for the scopes
        # covered and the floor of the declared label, so a verdict printed beside it
        # reconciles. Each criterion carries its own floor; None when either is unknown.
        floors = [amb["minimum_annual_rate"]] + [
            c["label_floor"] for c in criteria if c["id"] == "declared_ambition"]
        out["minimum_annual_rate"] = None if None in floors else max(floors)
    return out


def screen_blockers(db: Session, run) -> tuple:
    """(the product's Scope 3 completeness blockers over `run` less B5, whether B5 fired).

    Under 40%, C4's share stands only if the base run's Scope 3 figure is complete, which
    is what ghgp.scope3_completeness answers for every disclosure. Counting the screen's
    frozen statuses re-derived part of that gate and skipped the rest: a category declared
    INCLUDED with no lines (B8), or excluded as not material on an estimate above its own
    threshold (B6b), counted as decided, and C4 was met over a run GET
    /reports/scope3_inventory refuses. The gate also covers what the count did: a category
    undeclared or not measured (B3, B4) and a run with no category dimension (B1).
    B5 alone is left out. Scope 3 lines with no GHGP category are in the Scope 3 total
    (run_scoped_emissions_kg sums every Scope 3 line), so they cannot move the share.
    SBTi V2 significance reads the same rule (reports.sbti_v2._run_significance), where
    the unassigned bucket answers B5 on its own terms."""
    gate = scope3_completeness(db, run)
    unattributed = bool(gate.get("unassigned_sources"))
    kept = [b for b in gate.get("blockers", [])
            if not (unattributed and b.startswith(_B5_PREFIX))]
    return kept, unattributed


def _base_run_currency(db: Session, run) -> Optional[str]:
    """None while the base run still matches its period's activity data and the boundary
    declared now, else why its Scope 3 share cannot stand for the base year. A late bill for
    the base period moved the share from 21.37% to 74.93% and C4 stayed met on the frozen
    figure; so did a venture's share corrected from 40% to 90% (29.29% to 44.28%). Read
    through the staleness rule every renderer uses (reports.summary.coverage), and the two
    boundary rules a claim is held to (`run_integrity.boundary_gate`)."""
    from ..reports.summary import coverage
    from .boundary import boundary_edited_since_run
    from .boundary_days import unplaced
    from .remedies import place_in_time
    from .run_integrity import recompute_call
    cov = coverage(db, run)
    whys = []
    if not cov["staleness_assessable"]:
        whys.append("predates the current activity fingerprint, so whether its period's data "
                    "changed since it was computed cannot be checked")
    elif cov["stale"]:
        whys.append("is STALE: activity data of its period changed after it was computed")
    if boundary_edited_since_run(db, run):
        whys.append("froze an organisational boundary that has been edited since")
    apart = unplaced(db, run)
    for key, _, _, rows in apart:
        names = sorted(r.entity_name for r in rows)
        whys.append(f"was computed before it was asked whether all it counts of entities {names} "
                    f"falls on the days they were inside the boundary"
                    if key == "part" and rows[0].off_days_count is None else
                    f"counted entities {names}, inside the boundary on "
                    + ("no day of its period" if key == "outside" else
                       "only some days of its period, on others too"))
    if not whys:
        return None
    first = place_in_time(db, run, [r.entity_id for *_, rows in apart for r in rows])
    why, again = " and ".join(whys), ((f"{first}; then " if first else "")
                                      + recompute_call(db, run, what="base period"))
    return (f"the base run #{run.id} {why}, so its Scope 3 share is not shown to be the "
            f"base year's. {again[0].upper()}{again[1:]} and set the target on the new run "
            f"(POST /targets with base_run_id)")


def scope3_evidence(db: Session, organisation_id: int, target, base_run) -> dict:
    """What the scope3_coverage criterion reads from the base run and the other targets."""
    from ..models import EmissionsTarget
    from .calc import scope_declaration_completeness
    horizon = LONG_TERM_TYPES if target.target_type in LONG_TERM_TYPES else ("near_term",)
    others = db.query(EmissionsTarget).filter(
        EmissionsTarget.organisation_id == organisation_id,
        EmissionsTarget.id != target.id,
        EmissionsTarget.target_type.in_(horizon)).order_by(EmissionsTarget.id).all()
    screen, unattributed = screen_blockers(db, base_run)
    return {
        "base_run_currency": _base_run_currency(db, base_run),
        "scope12_kg": run_scoped_emissions_kg(db, base_run.id, "1+2"),
        "scope3_kg": run_scoped_emissions_kg(db, base_run.id, "3"),
        "screen_blockers": screen,
        "screen_unattributed": unattributed,
        "scope_split_blockers": scope_declaration_completeness(db, base_run).get(
            "blockers", []),
        "financed_double_declared": (base_run.financed_co2e is not None
                                     and _cat15_double_declared(db, base_run.id)),
        "other_targets_covering_scope3": [
            t.id for t in others if _covers_scope3(t.scope_coverage)],
    }

"""Cross-run comparability: the machine-checkable half of "these two totals may be
subtracted".

Five renderers subtract one immutable run's total from another's and publish the
difference as a reduction (GRI 305-5), a trend (EcoVadis Actions), a trajectory
variance (SBTi), or a project abatement (ISO 14064-2). The arithmetic is exact. What
makes the difference MEAN abatement is that the two runs are alike in every dimension
except the abatement — same GWP vintage, same residual-mix methodology, same
organisational boundary, and the same length of ELAPSED TIME.

That last dimension is this module. A 12-month base minus a 3-month current run reports
the missing nine months as a 75% reduction, and no amount of care in the arithmetic can
see it: both totals are correct for what they cover. ISO 14064-2 gated it first; the
gate lives here so the tolerance is declared ONCE and every renderer that subtracts two
runs applies the same one, rather than five copies drifting apart.

The related trap is a period-scoped numerator over an unscoped denominator: a quarter's
emissions divided by annual revenue is a ratio 4x too low, and again both inputs are
individually right. `denominator_period_comparable` is that check.

Throughout: a period that cannot be DETERMINED — an unscoped run, a date that is not
ISO — is never treated as a pass. It is a cannot-determine, and for a comparison a
cannot-determine is a blocker. The delta may well be sound; nothing here can show that
it is, and a gate that fails open on a missing input is not a gate.
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import ReportingPeriod
from .calc import _parse_iso_date
from .boundary import boundary_comparable
from .residual_mix import residual_mix_comparable
from .run_integrity import boundary_gate, period_call, run_integrity_gate

# How far two period lengths may differ before a delta between them is refused. Stated
# as a constant and echoed in every payload that relies on it, because a silent
# tolerance lets up to this share of the base total read as abatement.
PERIOD_TOLERANCE_PCT = 0.05


def period_days(period) -> Optional[int]:
    """Inclusive day count of a reporting period, or None if either date is unparseable.

    None is a cannot-determine, never a zero: every caller treats it as a blocker
    rather than skipping its check.
    """
    if period is None:
        return None
    a, b = _parse_iso_date(period.start_date or ""), _parse_iso_date(period.end_date or "")
    return (b - a).days + 1 if (a and b) else None


def comparable_lengths(d_a: int, d_b: int,
                       tolerance_pct: float = PERIOD_TOLERANCE_PCT) -> bool:
    """Whether periods of `d_a` and `d_b` days are of comparable length."""
    return abs(d_a - d_b) <= max(1, round(tolerance_pct * max(d_a, d_b)))


def run_period(db: Session, run) -> Optional[ReportingPeriod]:
    """The reporting period a run is scoped to, or None for an unscoped run."""
    if run is None or not getattr(run, "reporting_period_id", None):
        return None
    return db.get(ReportingPeriod, run.reporting_period_id)


def period_info(db: Session, run) -> Optional[dict]:
    """Disclosable description of a run's period — None when the run is unscoped.

    Published alongside every cross-run figure so a reader can see the two windows the
    difference spans instead of having to trust that they match.
    """
    p = run_period(db, run)
    if p is None:
        return None
    return {"reporting_period_id": p.id, "label": p.label, "start_date": p.start_date,
            "end_date": p.end_date, "days": period_days(p)}


def period_scope_gate(db: Session, run, *, framework: str, requirement: str) -> list:
    """Reasons a SINGLE run cannot carry a period-bound disclosure, or [].

    The cross-run gates above all presuppose two runs. This is the prior question, and
    nothing was asking it: an ANNUAL disclosure rendered from an unscoped run reports
    whatever history the organisation happens to have uploaded, and the figure is
    correct for that span while being presented as the year's.

    Measured on a two-year upload: the second year's headline came out at exactly 2.0x
    the true year-two figure, with `reporting_period_id` null and nothing in the payload
    saying so. Both halves of that are defects — the number, and the silence.

    The engine only half-knew. `compute_co2e` scopes activities correctly when given a
    period, `Scope3CategoryDeclaration.reporting_period_id` is NOT NULL so an unscoped
    run freezes all fifteen categories as 'undeclared', and `period_comparable` treats an
    unscoped run as a cannot-determine. So an unscoped run already failed — but via the
    Scope 3 completeness gate, in a sentence about categories. A preparer reading
    "15 categories undeclared" does not learn that their headline total spans two years.
    The reason has to name the period.

    Deliberately NOT a refusal to compute: an unscoped run stays a legitimate
    whole-history view, and every run filed before periods reached the UI is unscoped, so
    forbidding it would retroactively void history (the anti-cliff doctrine every NULL
    sentinel on CalculationRun follows). It is refused at DISCLOSURE, where the claim
    "this is the reporting period's figure" is actually made.
    """
    p = run_period(db, run)
    if p is None:
        return [f"{framework} is a period-bound disclosure and this run is NOT scoped to "
                f"a reporting period — its figures cover the whole of the uploaded "
                f"activity history, so {requirement} would state a multi-year total as "
                f"the period's. {period_call(run)}"]
    if period_days(p) is None:
        return [f"{framework} is a period-bound disclosure and reporting period "
                f"{p.label!r} has non-ISO dates ({p.start_date!r}..{p.end_date!r}), so "
                f"the span {requirement} covers cannot be determined"]
    return []


def period_comparable(db: Session, run_a, run_b, *, label_a: str, label_b: str,
                      quantity: str, measures: str,
                      tolerance_pct: float = PERIOD_TOLERANCE_PCT) -> Optional[str]:
    """A reason the two runs do not cover comparable lengths of time, or None.

    `quantity` names what is being computed ("the reduction"), `measures` what it is
    supposed to measure ("abatement") — so the blocker reads as the renderer's own
    sentence rather than a generic one.
    """
    p_a, p_b = run_period(db, run_a), run_period(db, run_b)
    if p_a is None or p_b is None:
        _unscoped = [lbl for lbl, p in ((label_a, p_a), (label_b, p_b)) if p is None]
        return (f"the {label_a} run and the {label_b} run must both be scoped to a "
                f"reporting period ({', '.join(_unscoped)} not scoped) — an unscoped run "
                f"has no period length, so {quantity} cannot be shown to measure "
                f"{measures} rather than a difference in elapsed time")
    d_a, d_b = period_days(p_a), period_days(p_b)
    if d_a is None or d_b is None:
        # An unparseable date is a CANNOT-DETERMINE, not a pass: skipping the check here
        # lets a 12-month base minus a 3-month current run through untouched because one
        # period was written 01/01/2025 instead of 2025-01-01.
        _bad = [p.label for p, d in ((p_a, d_a), (p_b, d_b)) if d is None]
        return (f"reporting period length cannot be determined for {_bad} — the dates are "
                f"not ISO (YYYY-MM-DD), so {quantity} cannot be shown to measure "
                f"{measures} rather than a difference in elapsed time")
    if not comparable_lengths(d_a, d_b, tolerance_pct):
        return (f"{label_a} period is {d_a} days and {label_b} period is {d_b} days — "
                f"beyond the {tolerance_pct:.0%} tolerance, so {quantity} would report the "
                f"difference in elapsed time as abatement. Re-scope both runs to "
                f"comparable periods.")
    return None


def period_payload(db: Session, run_a, run_b, *, key_a: str, key_b: str, note: str,
                   tolerance_pct: float = PERIOD_TOLERANCE_PCT) -> dict:
    """The disclosure block for a period gate: both lengths, the tolerance, and why.

    Published whether or not the gate passed — a reader of a comparable delta needs the
    two windows just as much as a reader of a blocked one.
    """
    return {
        f"{key_a}_days": period_days(run_period(db, run_a)),
        f"{key_b}_days": period_days(run_period(db, run_b)),
        f"{key_a}_period": period_info(db, run_a),
        f"{key_b}_period": period_info(db, run_b),
        "tolerance_pct": tolerance_pct * 100.0,
        "note": note,
    }


def year_within_period(db: Session, run, year: Optional[int], *, year_name: str,
                       run_label: str) -> Optional[str]:
    """A reason `year` cannot be tied to `run`'s reporting period, or None.

    A year label supplied as a free parameter is an assertion about WHEN a run's
    emissions occurred, and it drives where the run lands on a pathway. Nothing else
    checks it: a base year that does not match the base run, or a current year off by
    five, moves the allowance without moving the emissions.
    """
    if year is None:
        return None                                    # a separate gate's business
    p = run_period(db, run)
    if p is None:
        return (f"{year_name} {year} cannot be tied to the {run_label} run — the run is "
                f"not scoped to a reporting period, so nothing establishes that the year "
                f"labelling these emissions is the year they were emitted in")
    a, b = _parse_iso_date(p.start_date or ""), _parse_iso_date(p.end_date or "")
    if a is None or b is None:
        return (f"{year_name} {year} cannot be tied to the {run_label} run — reporting "
                f"period {p.label!r} has non-ISO dates "
                f"({p.start_date!r}..{p.end_date!r}), so the years it covers are unknown")
    if not (a.year <= year <= b.year):
        # A fiscal period spanning two calendar years legitimately answers to either, so
        # the gate is membership of the span, not a derived "predominant" year — which
        # would impose a convention the standards do not.
        return (f"{year_name} {year} is outside the {run_label} run's reporting period "
                f"{p.label!r} ({p.start_date}..{p.end_date}, covering "
                f"{a.year}-{b.year}) — the run's emissions would be placed at a year they "
                f"do not cover")
    return None


def denominator_period_comparable(db: Session, run, denominator_period_days,
                                  *, ratio_name: str,
                                  tolerance_pct: float = PERIOD_TOLERANCE_PCT,
                                  period_input: str = "intensity_denominator_period_days",
                                  denominator_input: str = "intensity_denominator",
                                  ) -> Optional[str]:
    """A reason an intensity denominator cannot be shown to cover the numerator's period.

    An intensity ratio divides a period-scoped emissions total by a caller-supplied
    figure. If that figure covers a different length of time — annual revenue over a
    quarter's emissions — the ratio is out by the ratio of the lengths and both inputs
    are still individually correct, so nothing downstream can catch it.

    `period_input` and `denominator_input` are the names the caller's report takes them
    by, so the remedy a blocker prints is an input that report accepts (ESRS E1 takes
    `net_revenue_millions` and `revenue_period_days`).
    """
    if denominator_period_days is None:
        return (f"{ratio_name}: {period_input} is required alongside "
                f"{denominator_input} — a denominator with no period cannot be shown to "
                f"cover the same span as the emissions it divides, and an annual "
                f"denominator over a quarter's emissions yields a ratio 4x too low")
    try:
        d_den = int(denominator_period_days)
    except (TypeError, ValueError):
        d_den = -1
    if d_den <= 0:
        return (f"{ratio_name}: {period_input} must be a positive "
                f"whole number of days, got {denominator_period_days!r}")
    p = run_period(db, run)
    if p is None:
        return (f"{ratio_name}: the run is not scoped to a reporting period, so the "
                f"denominator's {d_den}-day period cannot be checked against the span of "
                f"the emissions in the numerator")
    d_run = period_days(p)
    if d_run is None:
        return (f"{ratio_name}: reporting period {p.label!r} has non-ISO dates "
                f"({p.start_date!r}..{p.end_date!r}), so the numerator's span cannot be "
                f"determined and the denominator's {d_den} days cannot be checked "
                f"against it")
    if not comparable_lengths(d_run, d_den, tolerance_pct):
        return (f"{ratio_name}: the emissions cover {d_run} days ({p.label}) but the "
                f"denominator covers {d_den} days — beyond the {tolerance_pct:.0%} "
                f"tolerance, the ratio is out by a factor of about "
                f"{max(d_run, d_den) / min(d_run, d_den):.2f}. Supply a denominator for "
                f"the same period as the run.")
    return None


def gwp_comparable(db: Session, run_a, run_b, *, label_a: str, label_b: str, quantity: str,
                   select_a: Optional[str] = None,
                   select_b: Optional[str] = None) -> Optional[str]:
    """A reason two runs' totals cannot be subtracted because they were characterised on
    different GWP vintages, or None.

    Was re-typed inline in three renderers, each with its own wording. One detector, one
    sentence — the same rule `boundary_difference` states for itself.
    """
    from .pair_remedies import one_set
    if run_a.gwp_set == run_b.gwp_set:
        return None
    return (f"the {label_a} run used {run_a.gwp_set} and the {label_b} run used "
            f"{run_b.gwp_set} — a change of GWP vintage moves the totals on its own, so "
            f"the two are not comparable and {quantity} would report a change of metric "
            f"as a real change. "
            + one_set(db, (label_a, run_a, select_a), (label_b, run_b, select_b)))


def pedigree_comparable(run_a, run_b, *, label_a: str, label_b: str,
                        quantity: str) -> Optional[str]:
    """A reason two runs' UNCERTAINTY cannot be compared because they were
    compiled on different pedigree conventions, or None.

    The engine previously summed ecoinvent's pedigree variance contributions
    without the factor of a half that SDg95 = sigma_g^2 implies, so every
    interval was exactly twice as wide in log space as the same data gives now.
    Correcting it moves every band by that factor. A run frozen before the
    correction keeps its own wider interval — that is the reproduction contract
    working — but subtracting it from a corrected run reports a halving of
    uncertainty that no change in data quality produced.

    A run with no marker is not of unknown provenance: nothing wrote the field
    before the correction, so an absent marker IS the superseded compilation.
    Saying so is more useful to a reader than "unknown".
    """
    a = getattr(run_a, "pedigree_method", None)
    b = getattr(run_b, "pedigree_method", None)
    if a == b:
        return None
    _name = lambda v: v or "the superseded pedigree compilation"
    return (f"the {label_a} run used {_name(a)} and the {label_b} run used "
            f"{_name(b)} — the pedigree compilation changed between them, which "
            f"rescales every uncertainty interval on its own, so {quantity} would "
            f"report a change of method as a change in data quality")


#: How a line's Scope 1/2/3 placement was arrived at, worst first. An absent key is a
#: run frozen before the marker existed: its basis is genuinely unknown, and — the
#: `pedigree_comparable` precedent — an absent marker is a VALUE here, not a pass.
_SCOPE_BASIS_NAMES = {
    "assumed_scope3": "an ASSUMED scope (the category matched no rule, so the whole "
                      "inventory defaulted to Scope 3 and Scope 1 and 2 are zero by "
                      "guess)",
    "category_rule": "a scope derived from the category rules",
    "explicit": "a scope declared by the preparer",
    None: "no recorded scope basis (the run predates the marker)",
}


def scope_bases(db: Session, run) -> set:
    """The distinct ways this run's location lines got their scope, as frozen.

    Read from the FROZEN per-line detail, never from the live activity: a category
    renamed after the run would otherwise change how a filed run's split is described.
    """
    from ..models import EmissionLineItem
    from .frozen import parse_detail
    rows = db.query(EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run.id, EmissionLineItem.method == "location").all()
    return {parse_detail(d).get("scope_source") for (d,) in rows}


def scope_basis_comparable(db: Session, run_a, run_b, *, label_a: str, label_b: str,
                           quantity: str) -> Optional[str]:
    """A reason two runs' SCOPE SPLITS cannot be subtracted, or None.

    The same shape as the GWP-vintage and pedigree gates: a change in how a number was
    arrived at, moving the number with nothing in the inventory moving.

    An activity whose category matches no SCOPE_RULES key defaults to Scope 3 and
    records `assumed_scope3`, so Scope 1 and Scope 2 are both 0.0 BY GUESS. Rename that
    category to a recognised one next year — or wait for the platform to add it to the
    rules — and the same physical source reappears as Scope 2. Measured: one renamed
    category, identical emissions in both years (10,000 kg), and the comparative
    published Scope 1+2 moving 0.0 -> 10.0 tCO2e, an entire scope appearing from
    nothing.

    The single-run gate (`calc.scope_declaration_completeness`, eight renderers) does
    not catch this, and could not: it judges the run in front of it, and here the
    REPORTING run's scope is perfectly sound. Only the pair is wrong.

    Gated on the two bases DIFFERING, not on either being weak. Two runs that both
    guessed are self-consistent, and a run that guessed is the single-run gate's
    business to refuse — this one answers only "may these two be subtracted?".
    """
    a, b = scope_bases(db, run_a), scope_bases(db, run_b)
    if a == b:
        return None
    _describe = lambda s: ", ".join(sorted(_SCOPE_BASIS_NAMES.get(v, repr(v))
                                           for v in s)) or "no computed lines"
    return (f"the {label_a} run's lines carry {_describe(a)} and the {label_b} run's "
            f"carry {_describe(b)} — the two inventories placed their emissions into "
            f"scopes on different bases, so {quantity} would report a change in how the "
            f"split was DETERMINED as a change in what was emitted. An assumed scope "
            f"puts the whole inventory in Scope 3, so a category recognised in one year "
            f"and not the other moves Scope 1 and 2 wholesale.")


def cross_run_gates(db: Session, run_a, run_b, *, label_a: str, label_b: str,
                    quantity: str, measures: str, prefix: str = "",
                    market_based: bool = True, uncertainty: bool = True,
                    live: bool = True, select_a: Optional[str] = None,
                    select_b: Optional[str] = None) -> list:
    """EVERY reason two runs cannot be subtracted, in one call.

    THE POINT OF THIS FUNCTION IS THAT THERE IS ONLY ONE OF IT.

    Before it existed, each renderer that subtracted two runs assembled its own set. GRI
    applied four gates; ISO 14064-2 re-implemented the boundary test as a bare
    `consolidation_approach !=` comparison, which a DIVESTMENT leaves untouched, and so
    published an entity leaving the group as a substantiated project reduction with an
    empty blocker list; EcoVadis omitted the boundary gate entirely while its comment
    claimed "the same comparability gates" as GRI. Every new framework entry was a fresh
    opportunity to forget one, and nothing structurally prevented it.

    So the gates are not offered as parts to be assembled. A renderer asks the question
    "can these two runs be subtracted?" and gets every answer, or it is not asking the
    question properly.

    `prefix` is for renderers that tag their blockers by clause ("305-5: "). It changes
    the label, never the set.

    `market_based=False` is for a quantity that reads NO market-based figure (the SBTi
    trajectory over location-based lines, the V2 Scope 3 significance test). It drops
    exactly one gate, the residual-mix one — the only gate whose subject is the market-
    based total alone — so a Scope 2 pricing change cannot refuse a figure it cannot
    move. Every other answer is unchanged.

    `uncertainty=False` is the same for a quantity that publishes no uncertainty
    interval: it drops `pedigree_comparable`, whose subject is the interval alone (a
    pedigree compilation rescales the band, never the central figure).

    `live` asks the FIRST run's CURRENCY as well as its frozen integrity: a base or prior
    run whose activity data changed after it was computed is subtracted as superseded
    figures, so it cannot be differenced any more than a partial one. It is True for
    every difference published as a change today. `live=False` is for a frozen
    counterfactual (an ISO 14064-2 scenario), and for a caller that asks a stale run's
    currency in its own terms — the SBTi base year (`base_year_recalculation`) and the
    C8.3 test, which MEASURES a stale base year against its recomputation. `select_a` and
    `select_b` name the request parameters the two runs were chosen through, so a refusal
    says where to pass the recomputation of either.

    The SECOND run is the one being reported, and its currency is that report's own
    question, asked once in its own terms with its own remedy: GRI, ESRS E1, SECR and
    EcoVadis refuse a stale run of their own (`run_integrity.stale_run_blocker`), the
    SBTi trajectory and V2 ask their current run's integrity beside this call. Asked here
    too, one stale reporting run was refused twice, with two remedies. So the second
    run is asked the frozen questions only.
    """
    reasons = [
        # Each run's own total must be a sound measurement of its own period before the
        # two can be subtracted: a run that EXCLUDED activities, or covered none at all,
        # reports the missing lines as a change. Asked of BOTH runs — a partial base run
        # reached a GRI 305-5 reduction when this list asked it of neither. And, with
        # `live`, whether each still describes its data: asked of neither, a base run
        # flagged STALE by the product published a 0.0 reduction where its period's data
        # now shows a fall, while SBTi refused the same base. The second run's currency
        # is its own report's question (see above), so it is asked the frozen ones only.
        *run_integrity_gate(db, run_a, label=label_a, quantity=quantity, live=live,
                            select=select_a),
        *run_integrity_gate(db, run_b, label=label_b, quantity=quantity, live=False,
                            select=select_b),
        # And whether the first run is of the boundary declared now: `boundary_comparable`
        # is silent when both froze one since corrected. The callers that ask currency in
        # their own terms ask this so too, and the second run's is its own report's question.
        boundary_gate(db, run_a, label=label_a, quantity=quantity) if live else None,
        # Elapsed time — the dimension the arithmetic is blindest to, since both totals
        # are correct for the span they cover.
        period_comparable(db, run_a, run_b, label_a=label_a, label_b=label_b,
                          quantity=quantity, measures=measures),
        # Consolidation approach AND entity population. A divestment reads as a reduction
        # and an acquisition as an increase, with no decarbonisation either way.
        boundary_comparable(db, run_a, run_b, label_a=label_a, label_b=label_b,
                            quantity=quantity, select_a=select_a, select_b=select_b),
        gwp_comparable(db, run_a, run_b, label_a=label_a, label_b=label_b, quantity=quantity,
                       select_a=select_a, select_b=select_b),
        # The same shape as the GWP gate: a methodology change that moves the
        # numbers without anything in the inventory moving.
        pedigree_comparable(run_a, run_b, label_a=label_a, label_b=label_b,
                            quantity=quantity) if uncertainty else None,
        # And again: a category recognised in one year and not the other moves Scope 1
        # and 2 wholesale, because an unrecognised one defaults the whole inventory to
        # Scope 3. The single-run scope gate cannot see this — it judges one run, and
        # here the reporting run is sound; only the PAIR is wrong.
        scope_basis_comparable(db, run_a, run_b, label_a=label_a, label_b=label_b,
                               quantity=quantity),
        # The market-based total moves when uncovered load starts being priced at the
        # residual mix instead of the grid average. A "reduction" spanning that change is
        # a methodology artefact.
        residual_mix_comparable(db, run_a, run_b, label_a=label_a, label_b=label_b,
                                select_a=select_a, select_b=select_b)
        if market_based else None,
    ]
    return [f"{prefix}{r}" if prefix else r for r in reasons if r]

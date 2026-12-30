"""GHG Protocol Scope 3 category taxonomy, derivation, and the completeness gate.

The platform previously keyed Scope 3 on free-text activity categories
("flight", "spend"), so a firm uploading electricity + gas + flights got
coverage_pct=100 and disclosure_ready=true while 12 of the 15 GHG Protocol
categories were invisibly absent. This module is the fix.

Governing rules:
  1. FAIL-OPEN ON THE NUMBER, FAIL-CLOSED ON THE DISCLOSURE. A Scope 3 line whose
     category cannot be derived still computes and still sums into total_co2e —
     dropping it would understate the footprint, the exact sin being fixed. It
     makes the run NOT disclosure_ready.
  2. A WRONG CATEGORY IS WORSE THAN A DECLARED GAP — ambiguous free-text is never
     auto-bound; it is surfaced with candidates.
  3. REPRODUCTION CONTRACT. A run's category breakdown and completeness statement
     are read ONLY from what was frozen onto the run (line details +
     RunScope3Declaration), never from the live activity/factor/declaration
     tables — so re-rendering a filed run years later returns the same statement.
  4. A NULL IS NOT A ZERO. Five states, never three.
"""
import json
import math
from typing import Optional, Tuple

from sqlalchemy.orm import Session
from .finite import said_apart
from .frozen import parse_detail

# The taxonomy version frozen onto every run and every Scope 3 line.
GHGP_STANDARD_VERSION = "ghgp-scope3-2011"
# The version of OUR free-text -> category derivation map.
CATEGORY_MAP_VERSION = "s3map-v1"

# APPEND-ONLY. When the GHG Protocol re-cuts its categories, ADD a new version key;
# NEVER edit an existing entry — renderers resolve names from the version frozen on
# the run, so a filing keeps the category names it was made under, forever.
GHGP_TAXONOMIES = {
    "ghgp-scope3-2011": {
        1: dict(name="Purchased goods and services", direction="upstream",
                min_boundary="cradle_to_gate",
                accepts_boundary={"cradle_to_gate", "cradle_to_grave"},
                sale_year_lifetime=False),
        2: dict(name="Capital goods", direction="upstream",
                min_boundary="cradle_to_gate",
                accepts_boundary={"cradle_to_gate", "cradle_to_grave"},
                sale_year_lifetime=True),
        3: dict(name="Fuel- and energy-related activities (not included in scope 1 or scope 2)",
                direction="upstream", min_boundary="wtt_and_td_losses",
                accepts_boundary={"well_to_tank", "wtt", "td_loss"},
                sale_year_lifetime=False),
        4: dict(name="Upstream transportation and distribution", direction="upstream",
                min_boundary="supplier_scope1_2",
                accepts_boundary={"ttw", "wtw", "combustion", "scope1_2"},
                sale_year_lifetime=False),
        5: dict(name="Waste generated in operations", direction="upstream",
                min_boundary="supplier_scope1_2",
                accepts_boundary={"waste_treatment", "ttw", "wtw", "scope1_2"},
                sale_year_lifetime=False),
        6: dict(name="Business travel", direction="upstream",
                min_boundary="supplier_scope1_2",
                accepts_boundary={"ttw", "wtw", "combustion", "scope1_2"},
                sale_year_lifetime=False),
        7: dict(name="Employee commuting", direction="upstream",
                min_boundary="supplier_scope1_2",
                accepts_boundary={"ttw", "wtw", "combustion", "scope1_2"},
                sale_year_lifetime=False),
        8: dict(name="Upstream leased assets", direction="upstream",
                min_boundary="lessor_scope1_2",
                accepts_boundary={"ttw", "wtw", "generation", "scope1_2"},
                sale_year_lifetime=False),
        9: dict(name="Downstream transportation and distribution", direction="downstream",
                min_boundary="supplier_scope1_2",
                accepts_boundary={"ttw", "wtw", "combustion", "scope1_2"},
                sale_year_lifetime=False),
        10: dict(name="Processing of sold products", direction="downstream",
                 min_boundary="processor_scope1_2",
                 accepts_boundary={"ttw", "wtw", "scope1_2"}, sale_year_lifetime=False),
        11: dict(name="Use of sold products", direction="downstream",
                 min_boundary="direct_use_phase",
                 accepts_boundary=None,          # not assessable from factor boundary
                 sale_year_lifetime=True),
        12: dict(name="End-of-life treatment of sold products", direction="downstream",
                 min_boundary="supplier_scope1_2",
                 accepts_boundary={"waste_treatment", "ttw", "wtw", "scope1_2"},
                 sale_year_lifetime=True),
        13: dict(name="Downstream leased assets", direction="downstream",
                 min_boundary="lessee_scope1_2",
                 accepts_boundary={"generation", "ttw", "wtw", "scope1_2"},
                 sale_year_lifetime=False),
        14: dict(name="Franchises", direction="downstream",
                 min_boundary="franchisee_scope1_2",
                 accepts_boundary={"generation", "ttw", "wtw", "scope1_2"},
                 sale_year_lifetime=False),
        15: dict(name="Investments", direction="downstream",
                 min_boundary="investee_scope1_2_attributed",
                 accepts_boundary=None, sale_year_lifetime=False),
    },
}

CATEGORIES = tuple(range(1, 16))

# The seven relevance criteria a "not_material" exclusion must be screened against
# (GHG Protocol Scope 3 Standard Ch. 6; ESRS E1 AR 46(d)).
SEVEN_CRITERIA = ("size", "influence", "risk", "stakeholders", "outsourcing",
                  "sector_guidance", "other")

# The five states. `undeclared` is DERIVED (the absence of a live declaration) and
# is frozen onto the run as a first-class status, so a run's 15-row artifact is
# complete by construction — an assurer sees fifteen statements, not an absence.
STORABLE_STATUSES = ("included", "not_applicable", "not_material", "not_measured")
ALL_STATUSES = STORABLE_STATUSES + ("undeclared",)
# Statuses that can appear in a disclosure-ready inventory.
PASSING_STATUSES = ("included", "not_applicable", "not_material")

# --- What `materiality_threshold_pct` is a percentage OF -----------------------
#
# The field shipped with NO DEFINED DENOMINATOR anywhere — no schema field, no
# docstring, nothing saying whether 1.0 meant 1% of the total inventory, of Scope 3,
# or of Scope 1 + 2. The engine therefore could not re-perform the preparer's screen
# even in principle, and the B6 gate below only checked that the two numbers were
# PRESENT; it never compared them. All fifteen categories could be excluded as
# immaterial on estimates orders of magnitude ABOVE the stated threshold and the run
# still certified disclosure_ready at 100% inventory coverage with Scope 3 = 0.0.
#
# THE DENOMINATOR IS THE TOTAL SCREENED INVENTORY FOR THE REPORTING PERIOD, in tCO2e:
#
#     Scope 1 (measured)  +  Scope 2 location-based (measured)
#   + for each of the 15 Scope 3 categories:
#         included       -> the category's own COMPUTED tCO2e from this run
#         not_material   -> its DECLARED screening_estimate_tco2e
#         not_applicable -> 0.0  (the preparer declares the activity does not occur)
#         not_measured   -> UNKNOWN  -> the denominator cannot be determined
#         undeclared     -> UNKNOWN  -> the denominator cannot be determined
#
# Why this one, and not the two alternatives:
#
#   * "percent of Scope 3" is CIRCULAR and unstable. The denominator would depend on
#     which categories you chose to include, so excluding a category shrinks the
#     denominator and makes the remaining exclusions look larger against it — and a
#     screen that excluded everything would divide by zero, i.e. nothing could ever
#     be immaterial. A threshold whose value moves when you exercise it is not a test.
#   * "percent of Scope 1 + 2" is stable but is not what materiality to an inventory
#     means. For most reporting entities Scope 3 dwarfs own operations, so a 1%
#     threshold on Scope 1 + 2 would be an arbitrarily stricter test than the same
#     number means anywhere else, and a company with no own-operations emissions
#     could exclude an unbounded Scope 3.
#   * The total screened inventory is NON-CIRCULAR (each category contributes a
#     declared estimate or a computed figure, never its inclusion decision), STABLE
#     (moving a category from not_material to included swaps its estimate for its
#     computed figure — the same quantity measured two ways), and RE-PERFORMABLE from
#     frozen state alone, which is what makes the comparison auditable at all.
#
# A run that cannot resolve the denominator is `cannot_determine`, never a pass:
# `not_measured` and `undeclared` categories already block (B4/B3), and this gate
# refuses alongside them rather than quietly screening against a partial total.
MATERIALITY_DENOMINATOR = "total_screened_inventory_tco2e"
MATERIALITY_BASIS_VERSION = "mat-v1"
MATERIALITY_DENOMINATOR_NOTE = (
    "materiality_threshold_pct is a percentage of the TOTAL SCREENED INVENTORY for the "
    "reporting period: Scope 1 + Scope 2 (location-based, measured) plus, for each of "
    "the 15 Scope 3 categories, its computed figure when included, its declared "
    "screening_estimate_tco2e when not_material, and 0.0 when not_applicable. A "
    "not_measured or undeclared category makes the denominator unresolvable, and the "
    "screen is then refused rather than passed."
)


def materiality_denominator(db, run, decls: dict, lines_by_cat: dict) -> dict:
    """The tCO2e that `materiality_threshold_pct` is a percentage of, from FROZEN state.

    Returns ``{"tco2e": float|None, "terms": {...}, "unresolved": [...]}``;
    ``tco2e`` is None exactly when the denominator cannot be determined, which is a
    refusal (``cannot_determine``), never a zero and never a pass.
    """
    from ..models import EmissionLineItem

    # Scope 1 / Scope 2 from the run's OWN frozen line scopes — not the live activity,
    # whose category (and so whose derived scope) a preparer can edit after filing.
    own_kg = {"1": 0.0, "2": 0.0}
    for scope, co2e in db.query(EmissionLineItem.scope, EmissionLineItem.co2e).filter(
            EmissionLineItem.run_id == run.id,
            EmissionLineItem.method == "location").all():
        if scope in own_kg:
            own_kg[scope] += co2e or 0.0

    terms = {"scope1_tco2e": own_kg["1"] / 1000.0,
             "scope2_location_tco2e": own_kg["2"] / 1000.0}
    total = terms["scope1_tco2e"] + terms["scope2_location_tco2e"]
    per_cat, unresolved = {}, []

    from .scope3_quantified import financed_lines
    _n_financed = financed_lines(db, run)

    for c in CATEGORIES:
        d = decls.get(c)
        status = d.status if d is not None else "undeclared"
        if status == "included":
            v = sum(co2e for _, co2e in lines_by_cat.get(c, [])) / 1000.0
            # Cat 15 carries PCAF financed lines rather than EmissionLineItem rows, so
            # its contribution is the run's frozen financed figure. None with positions
            # present is already a blocker (B14a); here it is simply unresolvable.
            if c == 15 and _n_financed:
                if run.financed_co2e is None:
                    unresolved.append(f"category 15 is INCLUDED with {_n_financed} "
                                      f"financed line(s) but the run froze no financed "
                                      f"figure")
                    continue
                v += run.financed_co2e / 1000.0
        elif status == "not_material":
            if d.screening_estimate_tco2e is None:
                # Already a B6 blocker in its own right; unresolvable here too.
                unresolved.append(f"category {c} is NOT MATERIAL with no "
                                  f"screening_estimate_tco2e")
                continue
            v = d.screening_estimate_tco2e
        elif status == "not_applicable":
            # The preparer declares the activity does not occur. A declared absence is
            # a real zero — the one place in this file where zero is the right answer.
            v = 0.0
        else:
            # not_measured / undeclared: a known gap is NEVER a zero (rule 4).
            unresolved.append(f"category {c} is {status.upper()} — its contribution to "
                              f"the inventory is unknown")
            continue
        if not math.isfinite(v):
            unresolved.append(f"category {c} contributes a non-finite figure ({v!r})")
            continue
        # STRING key, as everywhere else a category-keyed dict is published here
        # (scope3.py's `categories`, this file's drift counters). An int key would make
        # the Python dict and the JSON payload disagree after one round trip, which for
        # a figure a filed run must re-render identically is a defect, not a detail.
        per_cat[str(c)] = v
        total += v

    terms["scope3_by_category_tco2e"] = per_cat
    if unresolved or not math.isfinite(total) or total <= 0.0:
        if not unresolved:
            # A zero or non-finite total is not a denominator. Dividing a threshold into
            # it would make every positive estimate "immaterial" (0 > 0 is False), which
            # is the fail-open this gate exists to close.
            unresolved.append(f"the total screened inventory is {total!r} tCO2e, which "
                              f"cannot carry a percentage threshold")
        return {"tco2e": None, "terms": terms, "unresolved": unresolved,
                "denominator": MATERIALITY_DENOMINATOR,
                "basis_version": MATERIALITY_BASIS_VERSION}
    return {"tco2e": total, "terms": terms, "unresolved": [],
            "denominator": MATERIALITY_DENOMINATOR,
            "basis_version": MATERIALITY_BASIS_VERSION}


# "We have not measured it" is a disclosure of incompleteness, not a justification
# for excluding a category.
BOILERPLATE_JUSTIFICATIONS = {
    "", "n/a", "na", "none", "not measured", "no data", "tbd", "-", "unknown",
    "not applicable", "not material",
}
MIN_JUSTIFICATION_CHARS = 20


def taxonomy(version: Optional[str] = None) -> dict:
    return GHGP_TAXONOMIES[version or GHGP_STANDARD_VERSION]


def category_name(cat: int, version: Optional[str] = None) -> str:
    return taxonomy(version)[cat]["name"]


# --- Factor-boundary acceptance vocabulary (OUR interpretation, versioned apart) ---
#
# `accepts_boundary` above is NOT normative GHG Protocol content. The Protocol gives the
# 15 names, directions and Table 5.4 minimum boundaries as PROSE ("the supplier's scope 1
# and scope 2"); the mapping from that prose onto OUR `EmissionFactor.lca_boundary` token
# vocabulary is a platform artifact — exactly the kind of thing CATEGORY_MAP_VERSION
# already versions separately from the standard it interprets.
#
# GHGP_STANDARD_VERSION is deliberately NOT bumped for a vocabulary correction. Bumping it
# would tell an assurer the GHG Protocol re-cut its categories (it did not), would restamp
# every Scope3CategoryDeclaration.standard_version via main.py, splitting the declaration
# ledger across two versions, and would force duplicating all 15 taxonomy entries to change
# ten token sets. The taxonomy's own `accepts_boundary` keys stay in place, untouched, as
# the frozen historical mirror that "s3bnd-v1" is asserted equal to at import.
#
# What the accepted set MEANS (restated so the next editor does not re-narrow it): tokens
# that are NOT BELOW the category's minimum boundary FOR THE SOURCE THIS LINE MEASURES. It
# is a per-line floor check, not a claim that one line covers the whole counterparty's
# scope 1 + scope 2 — category-wide coverage is asserted by the declaration
# (`included` + method_description, ESRS AR 46(h)) and policed by B3-B9, not by Table 5.4.
BOUNDARY_POLICY_VERSION = "s3bnd-v2"

# The party's own OPERATIONAL emissions for the source the line measures. `ttw` (mobile
# tailpipe) and `combustion` (stationary burning) are the same semantic tier — scope 1 for
# that source; `generation` is the scope-2 counterpart. `tank_to_wheel` is the long-form
# spelling of `ttw`. (lca.py keeps its OWN wheel-side set for the ISO 14083 split — it is a
# different question, and notably excludes `generation`, which is energy supply rather than
# a wheel-side emission. The two sets are deliberately separate, not a shared constant.)
_DIRECT_OPERATIONAL = frozenset({"ttw", "tank_to_wheel", "combustion", "generation"})
_COMBINED_SCOPE12 = frozenset({"wtw", "scope1_2"})
_SCOPE12_FAMILY = _DIRECT_OPERATIONAL | _COMBINED_SCOPE12
# Upstream-ONLY tokens. These may never be admitted to a scope1_2-family category: doing so
# would let an org claim conformance having measured no operational emissions at all.
_UPSTREAM_FUEL = frozenset({"well_to_tank", "wtt", "td_loss"})

# Categories whose Table 5.4 minimum is a "<party> scope 1 and 2" bar. These are the ones
# whose token sets were inconsistent (Cat 4/6/7/9 had `combustion` but not `generation`;
# Cat 8/13/14 the reverse; Cat 10 neither) even though the bar is identical in kind.
_SCOPE12_FAMILY_CATS = (4, 5, 6, 7, 8, 9, 10, 12, 13, 14)
_POLICY_EXTRAS = {5: frozenset({"waste_treatment"}), 12: frozenset({"waste_treatment"})}


# Each policy version declares the taxonomy CUT it was authored against. Pinned to the
# LITERAL, never to GHGP_STANDARD_VERSION: composing a frozen policy from a live pointer
# would let a future taxonomy version silently rewrite an already-filed policy (or hard-fail
# import) — precisely the append-only violation this structure exists to prevent. A future
# policy authored against a new cut adds its own entry here.
BOUNDARY_POLICY_TAXONOMY = {
    "s3bnd-v1": "ghgp-scope3-2011",
    "s3bnd-v2": "ghgp-scope3-2011",
}


def _opset(cat: int, tax_version: str) -> frozenset:
    """Accepted tokens for a scope1_2-family category, COMPOSED rather than hand-typed.

    Folding in the category's own declared `min_boundary` makes "a factor labelled with the
    exact Table 5.4 minimum passes" tautologically true, and composing from the shared tier
    makes the historical asymmetry structurally impossible to re-introduce by hand.
    `tax_version` is the pinned cut this policy was authored against, never the live one.
    """
    t = GHGP_TAXONOMIES[tax_version][cat]
    return frozenset(_SCOPE12_FAMILY | {t["min_boundary"]} | _POLICY_EXTRAS.get(cat, frozenset()))


# APPEND-ONLY, same doctrine as GHGP_TAXONOMIES: ADD a version key, never edit one.
# s3bnd-v1 is written out LITERALLY (not by reference) so the historical vocabulary stays
# legible forever, and is machine-checked equal to the frozen taxonomy at import.
BOUNDARY_POLICIES = {
    "s3bnd-v1": {
        1: frozenset({"cradle_to_gate", "cradle_to_grave"}),
        2: frozenset({"cradle_to_gate", "cradle_to_grave"}),
        3: frozenset({"well_to_tank", "wtt", "td_loss"}),
        4: frozenset({"ttw", "wtw", "combustion", "scope1_2"}),
        5: frozenset({"waste_treatment", "ttw", "wtw", "scope1_2"}),
        6: frozenset({"ttw", "wtw", "combustion", "scope1_2"}),
        7: frozenset({"ttw", "wtw", "combustion", "scope1_2"}),
        8: frozenset({"ttw", "wtw", "generation", "scope1_2"}),
        9: frozenset({"ttw", "wtw", "combustion", "scope1_2"}),
        10: frozenset({"ttw", "wtw", "scope1_2"}),
        11: None,
        12: frozenset({"waste_treatment", "ttw", "wtw", "scope1_2"}),
        13: frozenset({"generation", "ttw", "wtw", "scope1_2"}),
        14: frozenset({"generation", "ttw", "wtw", "scope1_2"}),
        15: None,
    },
}
# v2 corrects ONLY the scope1_2 family; every other category is inherited from v1 VERBATIM.
# Cat 1/2 (cradle_to_gate bar), Cat 3 (upstream-only bar) and Cat 11/15 (not assessable) are
# untouched — broadening Cat 3 in particular would be a genuine understatement, since
# `cradle_to_gate` is the catalogue's most common token and Cat 3's minimum explicitly
# excludes the combustion the reporter already carries in Scope 1/2.
BOUNDARY_POLICIES["s3bnd-v2"] = {
    c: (_opset(c, BOUNDARY_POLICY_TAXONOMY["s3bnd-v2"]) if c in _SCOPE12_FAMILY_CATS
        else BOUNDARY_POLICIES["s3bnd-v1"][c])
    for c in CATEGORIES
}


def _policy_check(ok: bool, msg: str) -> None:
    """Integrity proof. Deliberately NOT `assert`: these guarantees are load-bearing and
    `python -O` strips assert statements, which would silently remove the drift proofs."""
    if not ok:
        raise RuntimeError(f"boundary policy integrity violated — {msg}")


# --- Import-time self-proofs. A silent in-place edit of a "frozen" policy fails loudly at
#     process start rather than quietly at render time. Compared against the PINNED cut each
#     policy was authored against, so adding a taxonomy version can neither rewrite a filed
#     policy nor break startup. ---
for _c in CATEGORIES:
    _tax = GHGP_TAXONOMIES[BOUNDARY_POLICY_TAXONOMY["s3bnd-v1"]][_c]["accepts_boundary"]
    _v1 = BOUNDARY_POLICIES["s3bnd-v1"][_c]
    _policy_check((_tax is None) == (_v1 is None), f"s3bnd-v1 cat {_c} disagrees with the taxonomy")
    _policy_check(_tax is None or set(_tax) == set(_v1),
                  f"s3bnd-v1 cat {_c} drifted from the taxonomy it mirrors")
for _c in _SCOPE12_FAMILY_CATS:
    _v1, _v2 = BOUNDARY_POLICIES["s3bnd-v1"][_c], BOUNDARY_POLICIES["s3bnd-v2"][_c]
    # Monotone broadening: no already-compliant line can acquire a NEW blocker.
    _policy_check(set(_v1) <= set(_v2), f"s3bnd-v2 cat {_c} removed a token — not monotone")
    # The machine-checkable form of the false-pass argument.
    _policy_check(not (set(_v2) & _UPSTREAM_FUEL),
                  f"s3bnd-v2 cat {_c} admits an upstream-only token")

# Why a verdict is what it is. Splits the previously undifferentiated None into a
# data gap the org can FIX and a limit inherent to the category.
BOUNDARY_VERDICT_BASES = ("accepted", "below_minimum", "no_boundary_on_factor",
                          "not_assessable_by_category")


# --- Temporal basis for the sale-year / acquisition-year categories (2, 11, 12) -------
#
# The engine computes activity x factor FOR THE REPORTING PERIOD. Three categories require
# a different temporal basis, and the platform CANNOT compute it — it does not know units
# sold, expected lifetime or use-phase intensity. So it stops treating this as arithmetic
# and makes it a DECLARATION: a closed, category-scoped enum saying what the reported
# figure DENOMINATES. Exactly one denominator is conformant per category, so this
# enumerates a closed set rather than an open method space.
#
# Category-scoped on purpose — the three fail in different directions:
#  * Cat 2's conformant basis STRUCTURALLY FITS the period model (goods acquired in the
#    period x cradle-to-gate IS activity x factor); there is no lifetime multiplier in a
#    conformant Cat 2 figure at all, so offering lifetime vocabulary there would be
#    nonsense a preparer could pick. Its only failure is deliberate amortisation.
#  * Cat 11 is the ONLY category where the period model genuinely does not fit — and only
#    for durables, which is why it carries the sole entailment rule.
#  * Cat 12 has no per-year rate: end-of-life is one-shot. Its failure is a COHORT error
#    (this period's take-back instead of everything sold), not a lifetime error.
TEMPORAL_BASIS_VERSION = "s3tmp-v1"

# Pinned under s3tmp-v1. ASYMMETRIC by doctrine: understatement is the failure to prevent,
# so only a shortfall blocks. A coarse 2x band, never a symmetric tolerance — a real
# multi-SKU portfolio's weighted averages drift well over 10% from a family-level sum and
# must not be blocked for it, while no honest averaging error produces a 2x shortfall.
UNDERSTATEMENT_BLOCK_RATIO = 0.5
OVERSTATEMENT_WARN_RATIO = 2.0
SIGNATURE_BAND = 0.05
SIGNATURE_MIN_LIFETIME_Y = 1.15

# APPEND-ONLY. {category: {token: (conforming, entails_lifetime, why)}}
TEMPORAL_BASES = {
    2: {
        "acquisition_year_full": (
            True, False,
            "full cradle-to-gate of capital goods ACQUIRED in the period"),
        "depreciated_or_amortised": (
            False, False,
            "spread over the asset's useful life — understates by roughly 1/life"),
        "other": (False, False, "a basis this platform's vocabulary does not name"),
    },
    11: {
        "sold_units_full_lifetime": (
            True, True,
            "units sold in the period x expected lifetime x per-unit-per-year use"),
        # DO NOT DROP: a fuel / feedstock / chemical seller's Cat 11 is dissipative — the
        # product is consumed in a single use, so quantity sold IS quantity used and there
        # is no lifetime at all. Without this token they would be false-blocked.
        "sold_quantity_consumed_in_use": (
            True, False,
            "the product is consumed in a single use (fuels, feedstocks, chemicals) — "
            "quantity sold IS quantity used"),
        "single_period_of_use": (
            False, False,
            "one reporting year of use-phase activity — understates by roughly the "
            "product lifetime"),
        "installed_base_single_period": (
            False, False,
            "one year of the whole installed base — a different metric, not the "
            "Standard's Cat 11 basis"),
        "other": (False, False, "a basis this platform's vocabulary does not name"),
    },
    12: {
        "sold_cohort_expected_eol": (
            True, False,
            "total expected end-of-life treatment of ALL products SOLD in the period"),
        "period_actual_eol_processed": (
            False, False,
            "only products that actually reached end-of-life this period — understates "
            "for any growing or steady-state seller"),
        "other": (False, False, "a basis this platform's vocabulary does not name"),
    },
}

# The entailed numbers are demanded by exactly ONE token platform-wide. Proven here so a
# future append cannot quietly create a second entailing token without updating the
# entailment CHECK constraint that mirrors it in the database.
_ENTAILING = tuple(sorted(
    (c, tok) for c, toks in TEMPORAL_BASES.items()
    for tok, (_conf, entails, _why) in toks.items() if entails))
if _ENTAILING != ((11, "sold_units_full_lifetime"),):
    raise RuntimeError(
        "temporal basis integrity violated — exactly one token may entail the lifetime "
        f"numbers (the DB CHECK mirrors it); found {_ENTAILING}")


def temporal_bases_for(cat: int) -> dict:
    """The accepted basis vocabulary for a category; {} when the category has none."""
    return TEMPORAL_BASES.get(cat, {})


def boundary_accepts(cat: int, policy_version: Optional[str] = None,
                     version: Optional[str] = None):
    """Accepted token set for `cat`; None = not assessable from a factor boundary."""
    pv = policy_version or BOUNDARY_POLICY_VERSION
    # A policy is authored against ONE taxonomy cut. Resolving it against a different cut
    # would be an unverified claim, so fail closed to "not assessable" (W1), never True.
    if version is not None and version != BOUNDARY_POLICY_TAXONOMY[pv]:
        return None
    return BOUNDARY_POLICIES[pv][cat]


def boundary_verdict(cat: int, lca_boundary: Optional[str],
                     policy_version: Optional[str] = None,
                     version: Optional[str] = None):
    """(met: bool|None, basis: str, token: str|None) — NEVER silently True.

    `accepts is None` is tested BEFORE `token is None` so a Cat 11/15 line reports the
    INHERENT `not_assessable_by_category` rather than the fixable `no_boundary_on_factor`.
    """
    accepts = boundary_accepts(cat, policy_version, version)
    token = (lca_boundary or "").strip().lower() or None
    if accepts is None:
        return None, "not_assessable_by_category", token
    if token is None:
        return None, "no_boundary_on_factor", None
    met = token in accepts
    return met, ("accepted" if met else "below_minimum"), token


def boundary_meets_minimum(cat: int, lca_boundary: Optional[str],
                           policy_version: Optional[str] = None,
                           version: Optional[str] = None) -> Optional[bool]:
    """True | False | None(not assessable). Thin wrapper over boundary_verdict."""
    return boundary_verdict(cat, lca_boundary, policy_version, version)[0]


def boundary_policy_for_run(run) -> Tuple[Optional[str], bool]:
    """(policy_version, inferred) for a run.

    A run computed before the policy was versioned carries NULL. That path used exactly one
    ACCEPTED-TOKEN SET and the import proof pins s3bnd-v1 to it, so the version is derivable —
    but it is labelled `inferred` at render time and never written back into history.

    Precisely: s3bnd-v1 reproduces the shipped TOKEN-SET membership, not every byte of the
    old code path. Blank-ish boundary strings are the one divergence — they used to compare
    as a token matching nothing (verdict False) and now normalise to absent (verdict None,
    basis `no_boundary_on_factor`). That correction is deliberate and sits OUTSIDE the
    policy, so it is not carried by the policy version; it only ever loosens a blocker to a
    warning (never a false pass), and the loaders now strip such values at ingest.
    """
    v = getattr(run, "ghgp_boundary_policy_version", None)
    if v:
        return v, False
    if getattr(run, "ghgp_standard_version", None):
        return "s3bnd-v1", True
    return None, False          # legacy pre-category run: already has no statement (B1)


# --- Derivation ---------------------------------------------------------------
# ONLY unambiguous mappings. Ambiguous free-text is ABSENT ON PURPOSE — absence
# resolves to `unassigned`, which is a hard blocker, not a guess.
CATEGORY_TO_GHGP = {
    "business_travel": 6,
    "commuting": 7,
    # "flight" -> 6 is safe ONLY because "commuting" is a separate platform category.
    # If commuting-by-air ever becomes representable here, DELETE this key and move
    # "flight" into AMBIGUOUS. No test can catch that for you.
    "flight": 6,
}

# Surfaced WITH candidates for a human to resolve — never auto-bound.
AMBIGUOUS = {
    "train": (6, 7),     # business travel vs commuting — depends on trip purpose
    "car": (6, 7),
    "waste": (5, 12),    # operational waste vs end-of-life of SOLD products
    "freight": (4, 9),   # upstream vs downstream — depends who paid for the leg
    "spend": (1, 2),     # goods/services vs capital goods — depends on the EEIO sector
    "water": (1, 5),     # supply (purchased good) vs wastewater treatment
}


def derive_ghgp_category(scope: str, activity_category: Optional[str],
                         explicit: Optional[int]) -> Tuple[Optional[int], str, Optional[list]]:
    """(category, source, candidates) for one line. Never guesses.

    source ∈ explicit | category_rule | ambiguous_unassigned | unassigned |
             invalid_explicit | conflict_non_scope3 | n/a_scope1 | n/a_scope2
    """
    cat = (activity_category or "").strip().lower()
    if scope != "3":
        if explicit is not None:
            # A Scope 3 category on a Scope 1/2 line is a contradiction: keep the
            # line (the number is still right) but BLOCK the disclosure.
            return None, "conflict_non_scope3", None
        return None, f"n/a_scope{scope}", None
    if explicit is not None:
        try:
            e = int(explicit)
        except (TypeError, ValueError):
            return None, "invalid_explicit", None
        if 1 <= e <= 15:
            return e, "explicit", None
        return None, "invalid_explicit", None
    if cat in CATEGORY_TO_GHGP:
        return CATEGORY_TO_GHGP[cat], "category_rule", None
    if cat in AMBIGUOUS:
        return None, "ambiguous_unassigned", list(AMBIGUOUS[cat])
    return None, "unassigned", None


UNASSIGNED_SOURCES = ("unassigned", "ambiguous_unassigned", "invalid_explicit",
                      "conflict_non_scope3")


def is_boilerplate(justification: Optional[str]) -> bool:
    j = (justification or "").strip()
    return j.lower() in BOILERPLATE_JUSTIFICATIONS or len(j) < MIN_JUSTIFICATION_CHARS


def _fingerprint_v1(decls) -> str:
    """The ORIGINAL part-string, preserved byte-for-byte.

    Never edit this: every run filed before s3decl-v2 stored a digest produced by exactly
    this string, and B10 re-derives under the version the run itself recorded. A single
    character here turns every filed run into a false forgery accusation.
    """
    import hashlib
    parts = sorted(
        f"{d.category}:{d.status}:{(d.justification or '').strip()}:"
        f"{d.screening_estimate_tco2e}:{d.materiality_threshold_pct}:{d.screened_at}"
        for d in decls)
    return "s3decl-v1:" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _fingerprint_v2(decls) -> str:
    """v1 plus the asserted TEMPORAL BASIS fields.

    Without these in the hash the basis is forgeable-by-edit: a preparer could file a
    conforming `sold_units_full_lifetime` assertion and then halve the declared lifetime,
    and B10 would not notice.
    """
    import hashlib
    parts = sorted(
        f"{d.category}:{d.status}:{(d.justification or '').strip()}:"
        f"{d.screening_estimate_tco2e}:{d.materiality_threshold_pct}:{d.screened_at}:"
        f"{getattr(d, 'temporal_basis', None)}:{getattr(d, 'basis_units_sold', None)}:"
        f"{getattr(d, 'basis_lifetime_years', None)}:"
        f"{getattr(d, 'basis_per_unit_annual_co2e_kg', None)}"
        for d in decls)
    return "s3decl-v2:" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


DECLARATION_FINGERPRINT_VERSION = "s3decl-v2"
_FINGERPRINT_SCHEMES = {"s3decl-v1": _fingerprint_v1, "s3decl-v2": _fingerprint_v2}


def declarations_fingerprint(decls, version: Optional[str] = None) -> str:
    """Hash of the live declaration set, so a run can detect that the screen it froze has
    since been edited (an exclusion statement must not be forgeable after the fact).

    `version` selects the scheme — B10 passes the version the RUN recorded, so a run filed
    under s3decl-v1 is still compared against a v1 digest and never falsely accused.
    """
    return _FINGERPRINT_SCHEMES[version or DECLARATION_FINGERPRINT_VERSION](decls)


def fingerprint_scheme_of(stored: Optional[str]) -> str:
    """The scheme a stored digest was produced under, read from its own prefix.

    Defaults to v1: every digest written before versions were selectable is a v1 digest.
    """
    prefix = (stored or "").split(":", 1)[0]
    return prefix if prefix in _FINGERPRINT_SCHEMES else "s3decl-v1"




# Why a frozen verdict differs from what the CURRENT policy would say.
BOUNDARY_DRIFT_KINDS = ("unchanged", "newly_accepted", "newly_rejected",
                        "newly_assessable", "newly_unassessable")


def boundary_policy_drift(db: Session, run) -> dict:
    """Would this filed run's Table 5.4 verdicts differ under the CURRENT policy?

    The run's verdicts are FROZEN and are never restated — that is the reproduction
    contract. But an assurer still needs to know which way a filed figure leans relative
    to today's methodology, and the per-line `ghgp_boundary_token` was frozen precisely so
    that question can be answered from the run's own record, without joining the live
    factor catalogue (which may since have been corrected).

    DIRECTION is the load-bearing output:
      * `conservative`  — lines the filed run REJECTED that the current policy accepts.
        The filing was over-strict; nothing is understated.
      * `understating`  — lines the filed run ACCEPTED that the current policy REJECTS.
        Those categories may be PARTIAL figures filed as compliant. This is the direction
        that matters, and it is why the check exists.

    Lines frozen before the token existed are counted as `undeterminable` and reported as
    such — never back-filled from live data, which would invent evidence the run does not
    carry.
    """
    from ..models import EmissionLineItem
    frozen_version, inferred = boundary_policy_for_run(run)
    out = {
        "assessable": bool(frozen_version),
        "policy_frozen": frozen_version,
        "policy_frozen_inferred": inferred,
        "policy_current": BOUNDARY_POLICY_VERSION,
        "drift_assessable_lines": 0,
        "undeterminable_lines": 0,
        "by_kind": {k: 0 for k in BOUNDARY_DRIFT_KINDS},
        "newly_rejected_by_category": {},
        "newly_accepted_by_category": {},
        "direction": "none",
    }
    if not frozen_version:
        return out

    for (details,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id == run.id,
            EmissionLineItem.method == "location",
            EmissionLineItem.scope == "3").all():
        d = parse_detail(details)
        cat = d.get("ghgp_category")
        if cat is None:
            continue
        if "ghgp_boundary_token" not in d:
            out["undeterminable_lines"] += 1     # predates the frozen input
            continue
        was = d.get("ghgp_min_boundary_met")
        now = boundary_meets_minimum(cat, d.get("ghgp_boundary_token"))
        out["drift_assessable_lines"] += 1
        if was == now:
            kind = "unchanged"
        elif was is None:
            kind = "newly_assessable"
        elif now is None:
            kind = "newly_unassessable"
        elif now is True:
            kind = "newly_accepted"
        else:
            kind = "newly_rejected"
        out["by_kind"][kind] += 1
        if kind == "newly_rejected":
            out["newly_rejected_by_category"][str(cat)] = \
                out["newly_rejected_by_category"].get(str(cat), 0) + 1
        elif kind == "newly_accepted":
            out["newly_accepted_by_category"][str(cat)] = \
                out["newly_accepted_by_category"].get(str(cat), 0) + 1

    if out["by_kind"]["newly_rejected"] or out["by_kind"]["newly_unassessable"]:
        out["direction"] = "understating"
    elif out["by_kind"]["newly_accepted"] or out["by_kind"]["newly_assessable"]:
        out["direction"] = "conservative"
    return out


# --- The completeness gate ----------------------------------------------------

def scope3_completeness(db: Session, run, *, as_computed: bool = False) -> dict:
    """Blockers + warnings for one run, read from what the run froze, and from the live
    screen and financed positions for whether either has changed since.

    This is what stops "3 of 15 categories" reading as "100% complete".

    `as_computed` leaves out what changed since: the screen edited, and the positions
    recorded after the run. It is the statement the evidence pack's content_hash covers, in
    the words it was filed in (`remedies.GateTexts`, the call that clears each beside it);
    without it each text names its call.
    """
    from .remedies import served
    gate = _scope3_gate(db, run, as_computed=as_computed)
    return gate if as_computed else served(gate)


def _scope3_gate(db: Session, run, *, as_computed: bool = False) -> dict:
    from ..models import RunScope3Declaration, EmissionLineItem, Scope3CategoryDeclaration
    from . import remedies, sectors

    blockers, warnings = remedies.GateTexts(), remedies.GateTexts()
    again = remedies.Recompute(db, run, _scope3_gate)
    # The reporting entity's OWN sector routes the challenge; it never touches a figure.
    # Read from what the RUN froze, never from the organisation's current profile.
    sector = run.organisation_sector

    # B1 — legacy run: never render a clean 15x0.0 table for a run that predates
    # the category dimension. It has no completeness statement to show.
    if not run.ghgp_standard_version:
        blockers.refuse("legacy", "run predates the GHGP 15-category dimension",
                        lambda: again("legacy"),
                        filed=" — recompute to produce a Scope 3 completeness statement "
                              "(ESRS AR 46(i) / IFRS S2 29(a)(vi))")
        return {"assessable": False, "blockers": blockers, "warnings": warnings}

    # B2 — a completeness assertion is inherently period-bound.
    if run.reporting_period_id is None:
        blockers.refuse(
            "unscoped", "run is not scoped to a reporting period — a Scope 3 completeness "
                        "statement is period-bound",
            lambda: ("Compute a run of a period (POST /calculate/run with its "
                     f"reporting_period_id and gwp_set={run.gwp_set}; POST /reporting_periods "
                     "opens one)"),
            filed="; recompute against a reporting period")

    decls = {d.category: d for d in db.query(RunScope3Declaration)
             .filter(RunScope3Declaration.run_id == run.id).all()}
    # Resolve the taxonomy the RUN was filed under, never the current one — a second
    # taxonomy cut must not retroactively change what a filed run is judged against.
    _tax = taxonomy(run.ghgp_standard_version)
    # NULL => the run predates the temporal-basis requirement (anti-cliff).
    _basis_version = getattr(run, "scope3_temporal_basis_version", None)

    # Frozen Scope 3 lines, grouped by category / source.
    lines_by_cat: dict = {}
    unassigned_sources: dict = {}
    unassigned: dict = {}           # source -> [(activity id, activity category)]
    cat15_activities: list = []
    boundary_fail: dict = {}
    for details, co2e, activity_id in db.query(
            EmissionLineItem.details, EmissionLineItem.co2e, EmissionLineItem.activity_id)\
            .filter(EmissionLineItem.run_id == run.id,
                    EmissionLineItem.method == "location").all():
        d = parse_detail(details)
        src = d.get("ghgp_category_source") or ""
        if src in UNASSIGNED_SOURCES:
            unassigned_sources[src] = unassigned_sources.get(src, 0) + 1
            unassigned.setdefault(src, []).append((activity_id, d.get("activity_category")))
            continue
        cat = d.get("ghgp_category")
        if cat is None:
            continue
        lines_by_cat.setdefault(cat, []).append((d, co2e or 0.0))
        if cat == 15:
            cat15_activities.append(activity_id)
        if d.get("ghgp_min_boundary_met") is False:
            boundary_fail[cat] = boundary_fail.get(cat, 0) + 1

    by_status: dict = {s: [] for s in ALL_STATUSES}
    for c in CATEGORIES:
        d = decls.get(c)
        by_status[d.status if d else "undeclared"].append(c)

    # B3 — the failure this whole change exists to kill.
    if by_status["undeclared"]:
        blockers.append(
            f"Scope 3 categories {by_status['undeclared']} are UNDECLARED — every one of the "
            f"15 GHG Protocol categories must be screened and either quantified or excluded "
            f"with a justification (GHGP Scope 3 Ch.5; ESRS AR 46(i))")
    # B4 — a known data gap must never pass as a zero.
    if by_status["not_measured"]:
        blockers.append(
            f"Scope 3 categories {by_status['not_measured']} are declared NOT MEASURED — a known "
            f"data gap cannot be disclosed as zero")
    # B5 — a Scope 3 line with no category (it IS in the total, but cannot be disclosed).
    if unassigned_sources:
        blockers.refuse(
            "uncategorised",
            f"Scope 3 lines carry no GHGP category ({unassigned_sources}) — they ARE included in "
            f"total_co2e but cannot be attributed to a category",
            lambda: again("uncategorised", remedies.categorise(db, unassigned)),
            filed="; set activities.ghgp_category")

    if not sectors.is_valid(sector) or sector == "other":
        # Fail closed on the DISCLOSURE: a completeness statement produced with one of the
        # seven relevance criteria switched off must say so. NULL covers three cases —
        # no sector stated, a run predating the column, and a legacy free-text sector
        # dropped at freeze because it matched no taxonomy entry — and a reader cannot
        # tell them apart, so the caveat names all three.
        warnings.refuse(
            "sector",
            "no sector prior was applied to this screening — the organisation stated no "
            "sector, stated one outside the taxonomy, or the run predates the sector "
            "dimension. GHGP Scope 3 Ch.6 sector guidance was therefore NOT tested "
            "against any category",
            lambda: again("sector", remedies.state_sector(db, run)),
            filed="; set a sector (GET /sectors) and recalculate to apply it")

    # The denominator the B6 comparison below divides into. Computed ONCE for the run:
    # it is the same total for all fifteen categories, and it is what makes the
    # threshold a test rather than a decoration. See MATERIALITY_DENOMINATOR above.
    _mat_den = materiality_denominator(db, run, decls, lines_by_cat)
    _mat_untestable: list = []
    # Cat 15 is carried by PCAF financed lines rather than emission lines, so it is
    # quantified by those, never by its status or by a financed sum over no position.
    from .scope3_quantified import financed_frozen, financed_lines
    _cat15_financed = financed_frozen(db, run)

    for c in CATEGORIES:
        d = decls.get(c)
        if d is None:
            continue
        n_lines = len(lines_by_cat.get(c, []))
        # B6 — not_material must be SCREENED, not asserted.
        if d.status == "not_material":
            missing = []
            if d.screening_estimate_tco2e is None:
                missing.append("screening_estimate_tco2e")
            if d.materiality_threshold_pct is None:
                missing.append("materiality_threshold_pct")
            try:
                crit = parse_detail(d.criteria)
            except ValueError:
                crit = {}
            absent = [k for k in SEVEN_CRITERIA if k not in crit or crit.get(k) is None]
            if absent:
                missing.append(f"criteria {absent}")
            if missing:
                blockers.append(f"category {c} declared NOT MATERIAL without {missing} — an "
                                f"immaterial exclusion must be screened against all seven "
                                f"relevance criteria with an estimate and a threshold")
            # B6b — COMPARE THE TWO NUMBERS. Presence was the whole of this gate: an
            # estimate and a threshold had to exist, and could then contradict each
            # other by any margin. A category estimated ABOVE its own stated threshold
            # is material BY THE PREPARER'S OWN TEST, and excluding it is not a screen
            # — it is the screen's answer being ignored.
            elif not math.isfinite(d.screening_estimate_tco2e) or \
                    not math.isfinite(d.materiality_threshold_pct):
                blockers.append(
                    f"category {c} declared NOT MATERIAL with a non-finite estimate "
                    f"({d.screening_estimate_tco2e!r}) or threshold "
                    f"({d.materiality_threshold_pct!r}) — neither can be compared")
            elif _mat_den["tco2e"] is None:
                # cannot_determine, not a pass. Screening against a total that cannot
                # be resolved is the fail-open this gate closes. Collected and reported
                # ONCE after the loop: the reason is the run's, not the category's, and
                # fifteen copies of it would bury the fifteen it applies to.
                _mat_untestable.append(c)
            elif d.materiality_threshold_pct >= 100.0:
                # A 100% threshold is not a threshold: the allowance becomes the WHOLE
                # screened inventory, and no single category can exceed a total it is
                # itself a term in — so the comparison can never refuse anything. This
                # is the one value that silently disables the test rather than merely
                # weakening it, which is why it is the one value rejected outright.
                # (The DB constraint permits 0..100; a weak-but-binding 90% is left to
                # the reader, who can see the number in the disclosure.)
                blockers.append(
                    f"category {c} declared NOT MATERIAL against a "
                    f"{d.materiality_threshold_pct:g}% threshold — a threshold of 100% "
                    f"or more admits the entire inventory as immaterial and so tests "
                    f"nothing; state the threshold actually applied")
            else:
                _allow = _mat_den["tco2e"] * d.materiality_threshold_pct / 100.0
                if d.screening_estimate_tco2e > _allow:
                    blockers.refuse("over_its_threshold", **said_apart(
                        lambda estimate, allowance:
                        f"category {c} ({category_name(c)}) is excluded as NOT MATERIAL on a "
                        f"screening estimate of {estimate} tCO2e, which "
                        f"EXCEEDS its own stated threshold of {d.materiality_threshold_pct:g}% "
                        f"= {allowance} tCO2e of the {_mat_den['tco2e']:g} tCO2e "
                        f"{MATERIALITY_DENOMINATOR} — by the preparer's own test the category "
                        f"is MATERIAL and cannot be excluded; quantify it (status `included`), "
                        f"or disclose the gap as `not_measured`, or state the threshold "
                        f"actually applied", d.screening_estimate_tco2e, _allow, 6, "g"))
        # B21 — sector guidance is the Scope 3 Standard's SIXTH relevance criterion, and
        # the one a company cannot answer from its own books. Excluding a category that
        # dominates in this entity's sector is the most common way an inventory
        # understates — so the exclusion must ANSWER that criterion specifically, with
        # evidence about this entity.
        #
        # This is a challenge with a discharge, deliberately, not a wall. An insurance
        # intermediary in `financial_services` genuinely holds no portfolio; a wall would
        # block its truthful `not_applicable` while leaving `included` with no data
        # passing at 100% coverage — blocking the honest disclosure and waving through
        # the understated one, which is the doctrine exactly inverted. The prior raises
        # the evidential bar; it never decides the answer and never supplies a number.
        rel = sectors.relevance(sector, c)
        if rel == sectors.DOMINANT and d.status in ("not_applicable", "not_material",
                                                    "not_measured"):
            try:
                _crit = parse_detail(d.criteria)
            except ValueError:
                _crit = {}
            _sg = _crit.get("sector_guidance") or {}
            _note = _sg.get("note") if isinstance(_sg, dict) else None
            # A note that is not text is no evidence: a stored {"note": 5} reached
            # `.strip()`, and the run and every report of it answered 500.
            if not isinstance(_note, str) or is_boilerplate(_note):
                blockers.append(
                    f"category {c} ({category_name(c)}) is declared {d.status.upper()} but "
                    f"typically DOMINATES emissions in the {sectors.label(sector)} sector — "
                    f"GHGP Scope 3 Ch.6 makes sector guidance a relevance criterion, so the "
                    f"'sector_guidance' criterion must carry evidence specific to THIS "
                    f"entity explaining why the sector pattern does not hold (min "
                    f"{MIN_JUSTIFICATION_CHARS} chars)")
        elif rel == sectors.TYPICAL and d.status in ("not_applicable", "not_material"):
            warnings.append(
                f"category {c} ({category_name(c)}) is excluded as {d.status} but is "
                f"normally present in the {sectors.label(sector)} sector — expect an "
                f"assurer to test this")
        # B7 — boilerplate is not a justification.
        if d.status in ("not_applicable", "not_material", "not_measured") and \
                is_boilerplate(d.justification):
            blockers.append(f"category {c} excluded with a blank/boilerplate justification — "
                            f"state why the category does not occur or is immaterial "
                            f"(min {MIN_JUSTIFICATION_CHARS} chars)")
        # B8 — declared-vs-observed contradiction.
        if d.status in ("not_applicable", "not_material") and n_lines:
            blockers.append(f"category {c} declared {d.status} but the run contains {n_lines} "
                            f"emission line(s) in it — the declaration contradicts the data")
        if d.status == "included" and not n_lines and not (c == 15 and _cat15_financed):
            blockers.append(f"category {c} declared INCLUDED but the run contains no emission "
                            f"lines in it"
                            + (" and froze no financed position" if c == 15 else ""))
        if d.status == "included" and is_boilerplate(d.method_description):
            blockers.append(f"category {c} declared INCLUDED without a method_description "
                            f"(ESRS AR 46(h))")
        # B12 — quantified BELOW the category's minimum boundary is a partial figure.
        if d.status == "included" and boundary_fail.get(c):
            blockers.append(f"category {c} has {boundary_fail[c]} line(s) whose factor does not "
                            f"meet the category's minimum boundary "
                            f"({_tax[c]['min_boundary']}) — a PARTIAL category, not a "
                            f"compliant Cat-{c} figure (GHGP Table 5.4)")
        # W1 — can't assess the boundary. Split by WHY: a factor that carries no
        # lca_boundary is a data gap the org can FIX; a category that is not assessable
        # from a factor boundary at all (Cat 11/15) is inherent, and telling that filer to
        # "add an lca_boundary" would be advice they cannot act on. Lines frozen before the
        # basis existed carry no key and fall back to the original (data-gap) reading.
        if d.status == "included" and n_lines:
            no_factor_boundary = sum(
                1 for dd, _ in lines_by_cat[c]
                if dd.get("ghgp_min_boundary_met") is None
                and dd.get("ghgp_boundary_verdict_basis",
                           "no_boundary_on_factor") == "no_boundary_on_factor")
            by_category = sum(
                1 for dd, _ in lines_by_cat[c]
                if dd.get("ghgp_boundary_verdict_basis") == "not_assessable_by_category")
            if no_factor_boundary:
                warnings.append(f"category {c}: minimum boundary NOT ASSESSABLE for "
                                f"{no_factor_boundary} line(s) — their factors carry no "
                                f"lca_boundary; Table 5.4 conformance rests on your declaration")
            if by_category:
                warnings.append(f"category {c}: Table 5.4 conformance is NOT ASSESSABLE from a "
                                f"factor boundary for this category ({by_category} line(s)) — it "
                                f"rests on your declaration and method_description, not on the "
                                f"factor catalogue")
        # --- Temporal basis (Cats 2/11/12) ------------------------------------------
        # The engine computes activity x factor for the PERIOD; these categories require an
        # acquisition-year / sale-year-lifetime basis. A run computed BEFORE the assertion
        # was required carries a NULL version and is only warned — blocking it would gate
        # every already-filed statement behind a question nobody was asked. This branch is
        # load-bearing: the gate is re-evaluated at RENDER time on filed runs.
        if _tax[c]["sale_year_lifetime"] and d.status in ("included", "not_material"):
            vocab = temporal_bases_for(c)
            tok = getattr(d, "temporal_basis", None)
            basis = f"temporal_basis:{c}"

            def conform(key=basis, c=c, status=d.status, or_gap=False):
                return again(key, remedies.redeclare_basis(db, run, c, status, or_gap=or_gap))
            if _basis_version is None:
                if d.status == "included":
                    warnings.refuse(
                        basis, f"category {c} is a lifetime/acquisition-year category, but this "
                        f"run predates the temporal-basis requirement and computes activity x "
                        f"factor for the PERIOD. If the uploaded quantity is not already the "
                        f"lifetime/acquisition quantity this figure is UNDERSTATED", conform,
                        filed=" — recompute to declare the basis explicitly")
            elif tok is None:
                # B15 — unstated basis.
                blockers.refuse(
                    basis, f"category {c} does not state its TEMPORAL BASIS — the engine "
                    f"computes activity x factor for the PERIOD, which is not this category's "
                    f"basis", conform, filed=f". Declare one of {sorted(vocab)}")
            elif tok not in vocab:
                # B16 — a token from another category (defence-in-depth behind the API).
                blockers.refuse(
                    basis, f"category {c} declares temporal_basis '{tok}', which is not part of "
                    f"this category's vocabulary {sorted(vocab)}", conform)
            elif not vocab[tok][0]:
                # B17 — an ADMITTED non-conforming basis. Name both exits.
                blockers.refuse(
                    basis, f"category {c} is reported on a NON-CONFORMING temporal basis "
                    f"'{tok}' ({vocab[tok][2]}). The GHG Protocol requires one of "
                    f"{sorted(k for k, v in vocab.items() if v[0])}",
                    lambda conform=conform: conform(or_gap=True),
                    filed=" — recompute on a conforming basis, or declare the category "
                          "not_measured and disclose the gap honestly")
            elif vocab[tok][1] and d.status == "included":
                # B18/B19 apply to `included` only: a not_material screen is an
                # order-of-magnitude estimate already gated by the seven criteria (B6).
                nums = {
                    "basis_units_sold": getattr(d, "basis_units_sold", None),
                    "basis_per_unit_annual_co2e_kg": getattr(
                        d, "basis_per_unit_annual_co2e_kg", None),
                    "basis_lifetime_years": getattr(d, "basis_lifetime_years", None),
                }
                missing = [k for k, v in nums.items()
                           if v is None or not math.isfinite(v) or v <= 0]
                if missing:
                    # B18 — the one token that is a claim about numbers must carry them.
                    blockers.append(
                        f"category {c} declares '{tok}', which is an arithmetic claim, but "
                        f"{missing} {'is' if len(missing) == 1 else 'are'} missing — without "
                        f"them the basis cannot be checked against the filed figure")
                elif n_lines:
                    # Guarded on LINE COUNT, never on kg: B8 already blocks
                    # included-with-no-lines, but a category whose lines SUM TO ZERO under a
                    # positive lifetime claim is the maximum possible understatement (100%)
                    # and must still be checked — the old `if filed_kg > 0` guard made that
                    # the one case the arithmetic never saw.
                    # LIKE FOR LIKE. The assertion is a PHYSICAL claim about units sold and
                    # per-unit use — it carries no organisational-boundary share. But every
                    # EmissionLineItem.co2e is stored CONSOLIDATED (co2e_gross * share, so
                    # that sum(lines) == total_co2e), so dividing the weighted figure by the
                    # unweighted product yields implied == share * declared and falsely
                    # accuses any org selling through a fractionally-held entity. Compare
                    # against the frozen GROSS instead, falling back to the stored kg for
                    # pre-boundary lines that carry no consolidation block.
                    gross_kg = sum(
                        (dd.get("consolidation") or {}).get("gross_co2e", kg)
                        for dd, kg in lines_by_cat.get(c, []))
                    denom = (nums["basis_units_sold"]
                             * nums["basis_per_unit_annual_co2e_kg"])
                    declared = nums["basis_lifetime_years"]
                    if not math.isfinite(denom) or denom <= 0:
                        # Each operand is validated alone, but their PRODUCT can still
                        # underflow to 0.0 or overflow to inf. Dividing would raise at
                        # RENDER time on a filed run — a 500 is worse than any blocker.
                        blockers.append(
                            f"category {c}: basis_units_sold x "
                            f"basis_per_unit_annual_co2e_kg is not a usable number "
                            f"({denom!r}) — the declared basis cannot be checked against "
                            f"the filed figure")
                    else:
                        implied = gross_kg / denom
                        if implied < UNDERSTATEMENT_BLOCK_RATIO * declared:
                            if (abs(implied - 1.0) <= SIGNATURE_BAND
                                    and declared >= SIGNATURE_MIN_LIFETIME_Y):
                                blockers.append(
                                    f"category {c}: the filed figure equals precisely ONE YEAR "
                                    f"of the {declared}-year lifetime you declared — understated "
                                    f"by about {declared:g}x. Cat {c} is the FULL expected "
                                    f"lifetime of products sold in the period")
                            else:
                                blockers.refuse("understated_lifetime", **said_apart(
                                    lambda years, half:
                                    f"category {c}: the filed figure implies a lifetime of "
                                    f"{years} years against the {declared:g} years "
                                    f"declared — an UNDERSTATEMENT of more than 2x. Either the "
                                    f"figure is not on the declared basis or the basis is wrong",
                                    implied, UNDERSTATEMENT_BLOCK_RATIO * declared, 2))
                        elif implied > OVERSTATEMENT_WARN_RATIO * declared:
                            warnings.append(
                                f"category {c}: the filed figure implies a lifetime of "
                                f"{implied:.2f} years against the {declared:g} years declared "
                                f"— check for double counting (overstatement, so not blocked)")

    # W3 — the acceptance vocabulary has moved since this run was filed. NEVER a blocker:
    # the run's verdicts are frozen and are not restated, which is the whole reproduction
    # contract. But which WAY the filing leans relative to today's methodology is a real
    # assurance question, and the frozen per-line token exists to answer it.
    _drift = boundary_policy_drift(db, run)
    if _drift["direction"] == "understating":
        warnings.refuse(
            "policy_drift",
            f"Table 5.4 policy DRIFT ({_drift['policy_frozen']} -> "
            f"{_drift['policy_current']}): {_drift['by_kind']['newly_rejected']} line(s) "
            f"this run accepted would be REJECTED under the current vocabulary "
            f"{_drift['newly_rejected_by_category'] or ''} — those categories may be "
            f"PARTIAL figures filed as compliant. The filed verdicts are NOT restated",
            lambda: "To file on the current methodology: " + again("policy_drift"),
            filed="; recompute if you intend to file on the current methodology")
    elif _drift["direction"] == "conservative":
        warnings.append(
            f"Table 5.4 policy drift ({_drift['policy_frozen']} -> "
            f"{_drift['policy_current']}): {_drift['by_kind']['newly_accepted']} line(s) "
            f"this run rejected are ACCEPTED under the current vocabulary — the filing was "
            f"over-strict, nothing is understated. The filed verdicts are NOT restated")
    if _drift["undeterminable_lines"]:
        warnings.append(
            f"Table 5.4 policy drift is NOT ASSESSABLE for "
            f"{_drift['undeterminable_lines']} line(s) — they were frozen before the "
            f"boundary token was recorded, and it is never back-filled from live data")

    # B6c — the denominator itself could not be resolved, so NONE of the immateriality
    # screens above could be tested. One blocker for the run, naming every category it
    # leaves uncertified and why the total is unresolvable.
    if _mat_untestable:
        blockers.append(
            f"categories {_mat_untestable} are excluded as NOT MATERIAL but the "
            f"materiality denominator ({MATERIALITY_DENOMINATOR}) cannot be determined "
            f"for this run, so no stated threshold can be tested: "
            f"{_mat_den['unresolved']}. {MATERIALITY_DENOMINATOR_NOTE}")

    # B9 — anti-gaming: a category cannot be "not applicable" when the run's own
    # content proves the activity occurs.
    has_fuel_or_power = db.query(EmissionLineItem).filter(
        EmissionLineItem.run_id == run.id,
        EmissionLineItem.method == "location",
        EmissionLineItem.scope.in_(("1", "2"))).first() is not None
    if has_fuel_or_power and decls.get(3) is not None and decls[3].status == "not_applicable":
        blockers.append("category 3 (fuel- & energy-related activities) declared NOT APPLICABLE "
                        "while the run reports Scope 1/2 energy — upstream fuel/T&D emissions "
                        "necessarily occur")
    if lines_by_cat.get(5) and decls.get(5) is not None and decls[5].status == "not_applicable":
        blockers.append("category 5 declared NOT APPLICABLE while waste lines exist")

    # B10 — the screen was edited after the run froze it (forgery-by-edit).
    if run.reporting_period_id is not None and run.scope3_declaration_fingerprint \
            and not as_computed:
        live = db.query(Scope3CategoryDeclaration).filter(
            Scope3CategoryDeclaration.organisation_id == run.organisation_id,
            Scope3CategoryDeclaration.reporting_period_id == run.reporting_period_id).all()
        _scheme = fingerprint_scheme_of(run.scope3_declaration_fingerprint)
        if declarations_fingerprint(live, _scheme) != run.scope3_declaration_fingerprint:
            blockers.refuse(
                "screen_edited",
                "the Scope 3 screen has been EDITED since this run froze it — the "
                "run's exclusion statement no longer matches the live declarations",
                lambda: again("screen_edited"))

    # --- Category 15: PCAF financed emissions (frozen onto the run) ---
    from ..models import FinancedPosition
    from ..services.calc import (_financed_fingerprint, financed_included_positions,
                                 FINANCED_FINGERPRINT_VERSION)
    n_financed_lines = financed_lines(db, run)
    # B13 — the run holds BOTH activity-derived Cat-15 lines and PCAF financed lines.
    # The platform refuses to sum them (an equity-stake activity and a loan book are
    # different accounting; investee-vs-own double counting is out of reach).
    if n_financed_lines and len(lines_by_cat.get(15, [])):
        blockers.refuse(
            "cat15_twice",
            "Cat 15 has BOTH activity-derived lines and PCAF financed lines — "
            "the platform will not sum them",
            lambda: again("cat15_twice", remedies.one_cat15(db, cat15_activities)),
            filed="; move investments to FinancedPosition "
                  "or remove the activity-derived Cat 15 lines")
    positions = db.query(FinancedPosition).filter(
        FinancedPosition.organisation_id == run.organisation_id).all()
    if as_computed:             # no route edits or removes a position, so these are those held
        positions = [p for p in positions if (p.created_at or "") <= run.created_at]
    if positions:
        # B9 (Cat 15) — can't be "not applicable" when the org holds financed positions.
        if decls.get(15) is not None and decls[15].status == "not_applicable":
            blockers.append("category 15 (investments) declared NOT APPLICABLE while the org "
                            "holds financed positions — financed emissions necessarily occur")
        def evaluate():         # a run evaluates the positions held unless told not to
            first, also = remedies.positions_in_reach(positions, remedies.period_end(db, run))
            return again("not_financed", first, also=also)
        # B14a — positions exist but financed emissions are not in the run's figure.
        if run.financed_co2e is None:
            if run.financed_as_of:
                # The freeze left it None because the as_of cutoff excluded EVERY
                # position (the silent-empty-portfolio case, surfaced here).
                blockers.refuse(
                    "not_financed", f"the financed as_of {run.financed_as_of} excluded every "
                    f"financed position although the org holds {len(positions)}", evaluate,
                    filed=" — recompute with a valid as_of (check the positions' as_of dates)")
            else:
                blockers.refuse(
                    "not_financed", f"{len(positions)} financed position(s) exist but this run "
                    "did not evaluate financed emissions (Scope 3 Cat 15)", evaluate,
                    filed=" — recompute with financed emissions included")
        else:
            # B14b — the positions that FED this run's Cat 15 figure changed since it
            # was filed. Fingerprint the as_of-included set, so a position dated AFTER
            # the cutoff (not in the figure) does not false-flag a correct run.
            included = financed_included_positions(positions, run.financed_as_of)
            # Compared under the version the RUN was frozen with: v1 runs predate
            # `currency` entering the hash, and re-hashing them under v2 would flag every
            # existing filing as edited. An unrecognised prefix falls through to the
            # current version and mismatches — conservative, never silently equal.
            _fp_version = (run.financed_fingerprint or "").split(":", 1)[0][3:] \
                or FINANCED_FINGERPRINT_VERSION
            if run.financed_fingerprint and not as_computed and \
                    _financed_fingerprint(included, _fp_version) != run.financed_fingerprint:
                blockers.refuse(
                    "positions_changed",
                    "the financed positions feeding this run's Cat 15 changed since it "
                    "was filed — the frozen figure no longer matches",
                    lambda: again("positions_changed"))

    accounted = sum(1 for c in CATEGORIES
                    if decls.get(c) is not None and decls[c].status in PASSING_STATUSES)
    return {
        "assessable": True,
        "blockers": blockers,
        "warnings": warnings,
        "by_status": {s: by_status[s] for s in ALL_STATUSES},
        "categories_accounted_for": accounted,
        "inventory_coverage_pct": round(100.0 * accounted / 15.0, 2),
        "unassigned_sources": unassigned_sources,
        # Disclosed so a reader can see WHICH prior was applied — an unstated sector
        # means no sector challenge ran, which is itself a completeness caveat.
        "sector": sector,
        "sector_label": sectors.label(sector),
        "sector_dominant_categories": sectors.dominant_categories(sector),
        "sector_prior_applied": sectors.is_valid(sector) and sector != "other",
        # The denominator the immateriality threshold was tested against, published
        # BESIDE the verdict. A threshold a reader cannot reconcile is a decoration;
        # `tco2e: None` says the screen could not be tested and names why.
        "materiality": {
            "denominator": _mat_den["denominator"],
            "basis_version": _mat_den["basis_version"],
            "denominator_tco2e": _mat_den["tco2e"],
            "terms": _mat_den["terms"],
            "unresolved": _mat_den["unresolved"],
            "note": MATERIALITY_DENOMINATOR_NOTE,
        },
    }

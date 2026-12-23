"""Which pedigree scale a run's frozen sigmas are on, and what a line with none takes.

A band is drawn from the sigmas a run froze, never rescaled (services/uncertainty.py's
reproduction contract), so before a line that froze no usable score can be given one,
its run must be placed on a scale. The run's compilation marker (run.pedigree_method)
says which, except when it is missing, and a missing marker is two different runs:

* SUPERSEDED: computed after services/dq.py existed but before ecoinvent's SDg95
  halving was corrected. Its scored lines froze sigmas twice the shape parameter, and
  a line beside them with no score (an allocated market line frozen before calc merged
  the location detail into it) is sampled on that same, wider, scale.
* PRE_SCORING: computed before services/dq.py existed. No line froze a sigma, so no
  frozen scale constrains the run: each line is sampled as dq scores a line about
  which nothing is known, on the current compilation. Sampling it on the superseded
  scale drew its band twice as wide in log space as dq gives the same lines.

The two are told apart by the run's own lines on EITHER basis: a market band on a
superseded run is on the superseded scale even where its market lines froze no score.
A marker this service does not know is read as the superseded scale, the wider of the
two known: it cannot tell which scale that run's sigmas froze on, and an unscored line
must not read narrower than they do.

An unscored line is sampled as dq scores a line about which nothing is known, never at
a flattering mid value: the all-indicators-poor sigma of the activity category it
records (calc freezes ``activity_category`` onto every line), since a transport
category's basic uncertainty is 2.00, not the default 1.05. A line that records none
takes the default category's.
"""
import math
from functools import lru_cache
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .dq import PEDIGREE_METHOD, _BASIC_UNCERTAINTY_BY_CATEGORY, _UF, score
from .frozen import parse_detail
from ..models import EmissionLineItem

CURRENT, SUPERSEDED, UNKNOWN, PRE_SCORING = "current", "superseded", "unknown", "pre_scoring"


def frozen_sigma(detail: dict) -> Optional[float]:
    """The pedigree sigma a frozen line carries, or None when it has none usable: a
    finite number that is not negative. The one test of "scored" for every reader."""
    dq = detail.get("data_quality")
    sigma = dq.get("sigma_log") if isinstance(dq, dict) else None
    if isinstance(sigma, (int, float)) and math.isfinite(sigma) and sigma >= 0:
        return float(sigma)
    return None


@lru_cache(maxsize=256)
def all_poor_sigma(category: Optional[str] = None, superseded: bool = False) -> float:
    """dq's sigma for a line with every indicator at its poorest (5), in ``category``
    (None, or a category dq does not list: the default basic uncertainty): dq's own
    figure, never a copy of its arithmetic, which kept the unhalved value once dq was
    corrected. On the superseded compilation it is the same sum without ecoinvent's half,
    rounded as that compilation froze sigma_log: from the tables, never twice a rounded
    value."""
    current = score({k: 5 for k in _UF}, category=category)
    if not superseded:
        return current["sigma_log"]
    return round(math.sqrt(sum(math.log(_UF[k][4]) ** 2 for k in _UF)
                           + math.log(current["basic_uncertainty"]) ** 2), 4)


_CATEGORIES = (None, *_BASIC_UNCERTAINTY_BY_CATEGORY)
SIGMA_UNSCORED = all_poor_sigma()                                       # 0.4621
SIGMA_UNSCORED_SUPERSEDED = all_poor_sigma(superseded=True)             # 0.9241
# The widest sigma each compilation gives any line: every indicator poor, in the
# category with the largest basic uncertainty (the transport categories, 2.00).
SIGMA_PEDIGREE_MAX = max(all_poor_sigma(c) for c in _CATEGORIES)        # 0.5771
SIGMA_PEDIGREE_MAX_SUPERSEDED = max(all_poor_sigma(c, True) for c in _CATEGORIES)  # 1.1541


def run_scale(db: Session, run) -> str:
    """CURRENT, SUPERSEDED, UNKNOWN or PRE_SCORING: see the module docstring."""
    marker = getattr(run, "pedigree_method", None)
    if marker == PEDIGREE_METHOD:
        return CURRENT
    if marker is not None:
        return UNKNOWN
    rows = db.execute(select(EmissionLineItem.details)
                      .where(EmissionLineItem.run_id == run.id)
                      .order_by(EmissionLineItem.id)
                      .execution_options(yield_per=500))
    try:
        froze = any(frozen_sigma(parse_detail(d)) is not None for (d,) in rows)
    finally:
        rows.close()
    return SUPERSEDED if froze else PRE_SCORING


def recorded_category(detail: dict) -> Optional[str]:
    """The activity category a frozen line records, or None when it records none."""
    c = detail.get("activity_category")
    return c if isinstance(c, str) and c.strip() else None


def unscored_sigma(scale: str, category: Optional[str]) -> float:
    """The sigma a line with no usable score is sampled at on ``scale``."""
    return all_poor_sigma(category, superseded=scale in (SUPERSEDED, UNKNOWN))


def line_sigma(detail: dict, scale: str) -> tuple:
    """(sigma to sample, the sigma given it as unscored or None, whether it records a
    category) for one frozen line of a run on ``scale``."""
    category = recorded_category(detail)
    sigma = frozen_sigma(detail)
    if sigma is not None:
        return sigma, None, category is not None
    applied = unscored_sigma(scale, category)
    return applied, applied, category is not None


def _compilation_name(scale: str) -> str:
    return "the superseded pedigree compilation" if scale in (SUPERSEDED, UNKNOWN) \
        else PEDIGREE_METHOD


def _applied(lines: list) -> str:
    """Each sigma given to an unscored line, with its count: '2 at 0.4621, 1 at 0.5771'."""
    counts = {}
    for ln in lines:
        if ln["unscored"]:
            counts[ln["unscored_sigma"]] = counts.get(ln["unscored_sigma"], 0) + 1
    return ", ".join(f"{n} at {s:.4f}" for s, n in sorted(counts.items()))


_REMEDY = ("A new run (POST /calculate/run) is scored on " + PEDIGREE_METHOD + "; it "
           "prices the activities as they stand now, so it is a new inventory, not this "
           "one restated.")


def statement(scale: str, marker: Optional[str], lines: list) -> dict:
    """The compilation a band rests on, and a warning when it is not the current one."""
    out = {"pedigree_method": marker, "pedigree_method_warning": None}
    unscored = sum(1 for ln in lines if ln["unscored"])
    if scale == CURRENT:
        return out
    if scale == PRE_SCORING:
        # No line on a basis means none on either (a market line has a location line).
        out["pedigree_method_warning"] = (
            "This run carries no pedigree compilation marker, and none of its lines "
            "carries a pedigree score: it predates pedigree scoring and froze no sigma on "
            f"any compilation. A band on this run samples each of its {unscored} line(s) "
            f"at the all-indicators-poor sigma {PEDIGREE_METHOD} gives a line of the "
            "category it records, or of the default category where it records none "
            f"({_applied(lines)}), as services/dq.py scores a line about which nothing "
            "is known. " if lines else
            "This run carries no pedigree compilation marker and froze no emission line, "
            "so it carries no pedigree score on any compilation and no band can be drawn "
            "on it. ") + (
            "The shared comparability gates (comparability.pedigree_comparable) read a "
            "missing marker as the superseded pedigree compilation, so they refuse to "
            "compare this run with one that carries a marker. " + _REMEDY)
        return out
    if scale == SUPERSEDED:
        head = ("This run carries no pedigree compilation marker: it was computed on the "
                "superseded pedigree compilation, which summed the pedigree contributions "
                "without ecoinvent's factor of a half, so each sigma it froze is twice the "
                f"shape parameter {PEDIGREE_METHOD} gives the same line, and a band drawn "
                "on it is about twice as wide in log space. ")
    else:
        head = (f"This run names pedigree compilation '{marker}', which this service does "
                "not know, so the scale of the sigmas it froze cannot be confirmed; it is "
                "read as the superseded pedigree compilation, the wider of the two known. ")
    parts = []
    if len(lines) - unscored:
        parts.append(f"its {len(lines) - unscored} scored line(s) at the sigmas they "
                     "froze, not rescaled")
    if unscored:
        parts.append(f"its {unscored} unscored line(s) at the superseded compilation's "
                     "all-indicators-poor sigma for the category each records, or the "
                     f"default category where it records none ({_applied(lines)})")
    out["pedigree_method_warning"] = head + (
        "A band on this run samples " + ", and ".join(parts) + ". " if parts else "") + (
        "The shared comparability gates (comparability.pedigree_comparable) refuse to "
        "compare this run with one on another compilation. " + _REMEDY)
    return out


def unscored_note(scale: str, lines: list) -> Optional[str]:
    """How the lines that froze no score were sampled, or None when every line did."""
    unscored = [ln for ln in lines if ln["unscored"]]
    if not unscored:
        return None
    no_category = sum(1 for ln in unscored if not ln["category_recorded"])
    note = (f"{len(unscored)} line(s) carried no pedigree score and were sampled at the "
            f"all-indicators-poor sigma {_compilation_name(scale)} gives a line of the "
            f"category each records ({_applied(lines)}): every indicator at its poorest, "
            "as services/dq.py scores a line about which nothing is known. That "
            "compilation scores no line of the same category wider, so a missing score "
            "widens the band, never narrows it.")
    if no_category:
        note += (f" {no_category} of them record no activity category (calc has frozen it "
                 "only since 2026-07-15) and took the default category's basic uncertainty "
                 "(1.05); a transport or waste line among them could score wider.")
    return note


def line_notes(scale: str, lines: list, ceiling: float) -> dict:
    """A band's unscored and clamped lines: their counts, the widest sigma an unscored
    line took (the note gives each with its count), and the notes explaining both."""
    unscored = [ln["unscored_sigma"] for ln in lines if ln["unscored"]]
    clamped = sum(1 for ln in lines if ln["clamped"])
    return {
        "unscored": len(unscored),
        "unscored_sigma_applied": round(max(unscored), 4) if unscored else None,
        "unscored_note": unscored_note(scale, lines),
        "sigma_clamped": clamped,
        "sigma_clamped_note": clamped_note(clamped, ceiling),
    }


def clamped_note(clamped: int, ceiling: float) -> Optional[str]:
    """Why a sigma above ``ceiling`` was clamped and counted, or None when none was."""
    if not clamped:
        return None
    return (f"{clamped} line(s) carried a sigma above the {ceiling} ceiling and were "
            f"clamped to it. The pedigree matrix gives at most {SIGMA_PEDIGREE_MAX:.4f} "
            f"({SIGMA_PEDIGREE_MAX_SUPERSEDED:.4f} on the superseded compilation), so such "
            "a value is corrupt rather than merely poor, unless a declared classification "
            "chain's measured variance was added to it (include_crosswalk). Either way it "
            "is clamped and counted rather than sampled as given: a large enough sigma "
            "overflows the interval to infinity.")

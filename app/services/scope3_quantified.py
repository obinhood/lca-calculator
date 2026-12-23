"""Whether a run puts a figure in a Scope 3 category: one test, for every gate that asks.

A category declared INCLUDED says the inventory holds its emissions. Two gates took the
status as the answer:

  * scope3_completeness refuses a category declared included with no emission lines in
    it, but exempted Cat 15 outright, because Cat 15 is carried by PCAF financed lines
    rather than emission lines. A run with neither was published as including Cat 15
    at 0.0, ready to file, while Cat 7 declared the same way was refused.
  * boundary B8 asks for the residual a boundary excludes to be "declared and
    quantified" in Scope 3, and was cleared by the declaration alone.

Cat 15 is quantified by the financed lines the run froze, one per PCAF position. The
financed figure alone is not enough: a run computed with include_financed=true over an
organisation that holds no position freezes `financed_co2e` = 0.0 with no line, a sum
over nothing, and counting it let Cat 15 stand as included at 0.0 and cleared B8. Any
category, Cat 15 included, is quantified by a frozen location line attributed to it. Only
what the run froze is read, so a filed run is judged the same way years later.
"""
from sqlalchemy.orm import Session

from ..models import EmissionLineItem, RunFinancedLine
from .frozen import parse_detail


def financed_lines(db: Session, run) -> int:
    """How many PCAF financed lines the run froze into Cat 15 (one per position)."""
    return db.query(RunFinancedLine).filter(RunFinancedLine.run_id == run.id).count()


def financed_frozen(db: Session, run) -> bool:
    """True when the run froze at least one financed line into Cat 15."""
    return financed_lines(db, run) > 0


def quantified_categories(db: Session, run) -> set:
    """The Scope 3 categories (1-15) this run holds a figure in.

    A line counts under the category frozen on it, as scope3_completeness groups them; a
    line frozen as unassigned counts under none.
    """
    from .ghgp import UNASSIGNED_SOURCES
    cats = set()
    for (details,) in db.query(EmissionLineItem.details).filter(
            EmissionLineItem.run_id == run.id, EmissionLineItem.method == "location"):
        d = parse_detail(details)
        if (d.get("ghgp_category_source") or "") in UNASSIGNED_SOURCES:
            continue
        if d.get("ghgp_category") is not None:
            cats.add(d["ghgp_category"])
    if financed_frozen(db, run):
        cats.add(15)
    return cats

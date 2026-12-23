"""Where the SBTi V2 C14.1 target boundary comes from: a named target, or a stated list.

`target_boundary()` judges which Scope 3 categories the near-term targets cover against
the significant ones. The report used to call it with no boundary at all, and an absent
boundary was read as one covering nothing, so every significant category was reported
missing without any target having been read. This module turns what the caller supplied
into the covered categories, or None when they supplied nothing, and the two never meet:
None is "not stated", [] is "stated to cover no Scope 3 category".

  * `target_id`: a near-term EmissionsTarget of this organisation. Its scope coverage is
    the boundary. A target whose coverage includes Scope 3 is computed over every Scope 3
    line the run holds (sbti.run_scoped_emissions_kg), so it covers categories 1-15. One
    that does not include Scope 3 covers none of them.
  * `scope3_target_categories`: the GHGP categories (1-15, comma-separated) the
    near-term targets cover, for a boundary the stored targets cannot express (one
    target per category, or a union of several). "none" states an empty boundary.

Failures are exceptions the route maps to statuses: LookupError for a target that is not
this organisation's (404, the house convention for another tenant's object) and
ValueError for an input that cannot be read (400).
"""
from typing import Optional

from sqlalchemy.orm import Session

from ..models import EmissionsTarget
from .sbti import scopes_from_coverage

ALL_SCOPE3_CATEGORIES = list(range(1, 16))


def _parse_categories(text: str) -> list:
    cats = []
    for token in text.split(","):
        token = token.strip()
        if not (token.isascii() and token.isdigit()) or not 1 <= int(token) <= 15:
            raise ValueError(
                f"scope3_target_categories must be GHGP Scope 3 category numbers from 1 "
                f"to 15, comma-separated, or 'none'; {token!r} is not one")
        cats.append(int(token))
    return sorted(set(cats))


def scope3_target_boundary_input(db: Session, organisation_id: int, *,
                                 target_id: Optional[int] = None,
                                 scope3_target_categories: Optional[str] = None) -> tuple:
    """(covered categories or None, a sentence saying where they came from, or None)."""
    stated = (scope3_target_categories.strip()
              if scope3_target_categories is not None else "")
    if target_id is not None and stated:
        raise ValueError("pass target_id or scope3_target_categories, not both: two "
                         "boundaries for one verdict would leave it unclear which was "
                         "judged")
    if target_id is not None:
        t = db.query(EmissionsTarget).filter(
            EmissionsTarget.id == target_id,
            EmissionsTarget.organisation_id == organisation_id).first()
        if t is None:
            raise LookupError("target not found for this organisation")
        if t.target_type != "near_term":
            raise ValueError(
                f"target {t.id} is a {t.target_type} target. C14.1 sets the boundary of "
                f"the near-term Scope 3 target, so target_id must name a near_term "
                f"target")
        head = (f"target {t.id} ({t.name!r}, near_term, scope_coverage "
                f"{t.scope_coverage!r})")
        if "3" in scopes_from_coverage(t.scope_coverage):
            return ALL_SCOPE3_CATEGORIES, (
                f"{head}: it covers Scope 3, and a Scope 3 target is computed over every "
                f"Scope 3 line the run holds, so it covers categories 1-15")
        return [], f"{head}: it does not cover Scope 3, so it covers no Scope 3 category"
    if not stated:
        return None, None
    if stated.lower() == "none":
        return [], "stated by the caller: the near-term targets cover no Scope 3 category"
    cats = _parse_categories(stated)
    return cats, f"stated by the caller: the near-term targets cover categories {cats}"

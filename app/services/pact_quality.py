"""What a PACT footprint declares about its own data quality, read into the line it prices.

THE DECLARED RATINGS (Tech Specs v3.0.3 section 4.7.2, dqi). A footprint rates its own data
for technological, geographical and temporal representativeness, 1 (best) to 5 (worst),
a weighted average that can be fractional (PACT How-to Guide v3.0, p.29). Nothing read
them: a line on a footprint rated 5, 5, 5 scored as one rated 1, 1, 1, and as one with no
ratings at all, whose import was warned that it "will be scored conservatively". Now each
bounds the line's pedigree indicator of the same name: the line scores the WORSE of how
well the footprint matches the purchase (the mapping's fit, as for any factor) and how
well the footprint's own data represents its product, the rating rounded UP to a whole
score. A purchase cannot be represented better than the figure it is priced with.

UNKNOWN IS NOT A YES. A rating the footprint does not give, or gives outside 1 to 5,
scores 5, the worst, as the How-to Guide says to assume (p.27: "if DQRs not available,
assume 5"); so does each rating of a footprint this tenant no longer holds.

THE PRIMARY-DATA SHARE (primaryDataShare, SHALL): the share of primary data in the
footprint's figure. The guide weights a product's share by its components' figures, a
supplier's PCF counting at its own share (p.28), so a line priced by a footprint carries
its primaryDataShare of primary data, not all of it: `primary_fraction`, which the summary
and the Scope 3 report both read. An undetermined share counts as 0, the guide's worse
case (p.27). Every other supplier-specific or hybrid line counts whole, as it did, and so
does a PACT line frozen before this rule (it carries no `supplier_declared` block).
"""
import math
from typing import Optional

RULE = "pact_dqi_v1"
DECLARED = {"technological": "technologicalDQR", "geographical": "geographicalDQR",
            "temporal": "temporalDQR"}
_COLUMNS = {"technological": "dqi_technological", "geographical": "dqi_geographical",
            "temporal": "dqi_temporal"}
_WORST = 5
NOTE = ("The footprint's own dqi ratings (1 best, 5 worst; a fractional rating rounded up) "
        "bound the line's technological, geographical and temporal indicators: each is "
        "the worse of the rating and the line's own fit. A rating not given scores 5, and "
        "the primary-data share counts the line at the footprint's primaryDataShare, 0 "
        "when not given: the worse cases the PACT How-to Guide v3.0 assumes (p.27-28).")
PRIMARY_METHODS = ("supplier_specific", "hybrid")


def _rating(value) -> Optional[int]:
    """A declared DQR as a whole pedigree score, rounded up; None outside 1..5."""
    if not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not 1 <= value <= 5:
        return None
    return math.ceil(value)


def _share(value) -> Optional[float]:
    if not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not 0 <= value <= 100:
        return None
    return float(value)


def declared(factor) -> Optional[dict]:
    """What the PACT footprint behind `factor` declares, or None for any other factor:
    ``{pf_id, held, dqi: {indicator: raw rating}, primary_data_share_pct}``. Looked up once
    per factor object in its session."""
    from sqlalchemy import inspect
    from sqlalchemy.orm import object_session
    from .pact_factor import PACT_FACTOR_SOURCE
    if factor is None or getattr(factor, "source", None) != PACT_FACTOR_SOURCE:
        return None
    try:
        info = inspect(factor).info
    except Exception:                  # not a mapped instance: nothing to look up
        return None
    if "pact_declared" not in info:
        from .pact_expiry import footprint_of
        db = object_session(factor)
        row = footprint_of(db, factor) if db is not None else None
        info["pact_declared"] = {
            "pf_id": row.pf_id if row is not None else factor.version,
            "held": row is not None,
            "dqi": {k: getattr(row, c, None) if row is not None else None
                    for k, c in _COLUMNS.items()},
            "primary_data_share_pct": row.primary_data_share if row is not None else None}
    return info["pact_declared"]


def compose(factor, ind: dict) -> tuple:
    """(indicators, disclosure): the line's indicators bounded by the footprint's declared
    ratings, and the `supplier_declared` block that says how, or (ind, None) unchanged for
    a factor that is not a PACT footprint's."""
    d = declared(factor)
    if d is None:
        return ind, None
    scores = {k: _rating(d["dqi"][k]) for k in DECLARED}
    out = dict(ind)
    for k, s in scores.items():
        out[k] = max(ind[k], _WORST if s is None else s)
    share = _share(d["primary_data_share_pct"])
    return out, {
        "rule": RULE,
        "pf_id": d["pf_id"],
        "footprint_held": d["held"],
        "dqi": {DECLARED[k]: d["dqi"][k] for k in DECLARED},
        "declared_scores": {k: (_WORST if s is None else s) for k, s in scores.items()},
        "absent": sorted(DECLARED[k] for k, s in scores.items() if s is None),
        "line_fit": {k: ind[k] for k in DECLARED},
        "primary_data_share_pct": share,
        "note": NOTE,
    }


def primary_fraction(detail: dict) -> float:
    """The fraction of a frozen line's emissions that is primary data: 0 for a method that
    is not supplier-specific or hybrid; the footprint's primaryDataShare for a line priced
    by a PACT footprint (0 when undetermined); else 1, as before."""
    if (detail.get("method_type") or "average_data") not in PRIMARY_METHODS:
        return 0.0
    declared_block = (detail.get("data_quality") or {}).get("supplier_declared")
    if not isinstance(declared_block, dict):
        return 1.0
    share = _share(declared_block.get("primary_data_share_pct"))
    return 0.0 if share is None else share / 100.0

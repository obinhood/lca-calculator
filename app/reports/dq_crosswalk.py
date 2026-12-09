"""What the summary's uncertainty band leaves out: declared classification-chain error.

`summary.data_quality.approx_ci95_low/high` is a closed-form band built from pedigree
uncertainty alone. For a run whose lines declare a classification chain (crosswalk), it
leaves out each chain's measured variance; on eight cement lines mapped ISIC 2394 -> NAICS
that is +/-88% against +/-1331% with it. Every framework report built on the block showed
the narrower band and said nothing about it, and the block's own note steered the reader
to the endpoint's default interval, which leaves the same term out.

Drawing a Monte Carlo band per report is too expensive, so the band does not move. This
module states what it leaves out instead, from the SAME counts the evidence pack's
disclosure reads (`uncertainty.crosswalk_coverage`), so the summary and the pack cannot
disagree about how many lines carry a chain.
"""
from sqlalchemy.orm import Session

from ..services.uncertainty import crosswalk_coverage

# The note summary.py has always published. It is kept byte for byte wherever it is
# still true: with no quantified chain, the 'by_factor' interval leaves out no measured
# term, so steering a reader to it is correct.
_RELATIONSHIP = ("This band equals that endpoint's 'perfect' correlation "
                 "bound. Its headline 'by_factor' interval is narrower "
                 "and is the one to disclose.")

_PEDIGREE_ONLY = ("This band (approx_ci95_low/high) is pedigree only: it covers "
                  "factor-and-activity pedigree uncertainty and never includes the error "
                  "of a declared classification chain (crosswalk).")

CHAINED = ("quantified", "declared_no_measured_variance")


def crosswalk_status(xw: dict) -> str:
    """Read from the counts, never from an absence: uncounted lines are not "none"."""
    if not xw.get("available"):
        return "not_determined"
    if xw["lines_with_quantified_chain"]:
        return "quantified"
    if xw["lines_with_declared_chain"]:
        return "declared_no_measured_variance"
    return "none_declared"


def _with_crosswalk(run_id: "int | str") -> str:
    """A run's id, or the literal "{run_id}" for text that names no run."""
    return f"GET /runs/{run_id}/uncertainty?include_crosswalk=true"


def _disclose_instead(run_id: "int | str") -> str:
    return (f"Disclose instead the 'by_factor' interval of {_with_crosswalk(run_id)}, "
            "which includes it.")


# The same instruction for text that names no run: the framework guidance registry, whose
# ISO 14064-1 and ESRS E1 entries pointed every reader at the endpoint's default interval
# with no qualifier after the summary and the reports had stopped doing so. It names the
# condition rather than a count, since there is no run to count.
STATIC_INTERVAL_QUALIFIER = (
    "That default 'by_factor' interval is pedigree only. When a run's lines declare a "
    "classification chain (crosswalk) with a quantified variance (the run summary's "
    "data_quality.crosswalk.status is 'quantified'), it leaves that variance out. "
    + _disclose_instead("{run_id}")
    + " A declared chain that could not be quantified is in neither interval: its error "
    "is unknown, not zero.")


def band_disclosure(db: Session, run_id: int) -> dict:
    """The disclosure that travels with the band, on the band's own (location) basis."""
    xw = crosswalk_coverage(db, run_id, "location")
    status = crosswalk_status(xw)
    out = {"status": status, "band_includes_crosswalk": False,
           "band_with_crosswalk": None, "chain_coverage": None}
    if status == "not_determined":
        out["statement"] = (
            f"{_PEDIGREE_ONLY} Whether any line declares a classification chain could not "
            f"be determined ({xw.get('reason')}), so nothing is said about "
            "classification-chain error either way.")
        return out

    out["chain_coverage"] = {k: v for k, v in xw.items() if k != "available"}
    n, share = xw["lines"], xw["share_of_line_co2e_pct"]
    q, z = xw["lines_with_quantified_chain"], xw["lines_with_chain_quantified_at_zero"]
    u, k = xw["lines_declared_but_unquantifiable"], xw["lines_without_a_declared_chain"]
    parts = [_PEDIGREE_ONLY]
    if status == "none_declared":
        parts.append(f"No line in this run declares a classification chain. That is not a "
                     f"finding of no crosswalk error: for all {n} line(s) it is "
                     "unquantified, not absent.")
    if q:
        out["band_with_crosswalk"] = _with_crosswalk(run_id)
        parts.append(f"{q} of {n} line(s) ({share['quantified_chain']}% of line CO2e) carry "
                     "a quantified chain whose measured variance this band leaves out. The "
                     f"band that includes it: {out['band_with_crosswalk']}.")
    if z:
        parts.append(f"{z} line(s) declare a chain measured at exactly zero variance, which "
                     "adds nothing to any band.")
    if u:
        parts.append(f"{u} line(s) ({share['declared_but_unquantifiable']}% of line CO2e) "
                     "declare a chain that could not be quantified: its error is unknown, "
                     "not zero, and is in no band.")
    if k and status != "none_declared":
        parts.append(f"{k} line(s) ({share['no_declared_chain']}% of line CO2e) declare no "
                     "chain: their mapping error is unquantified, not absent.")
    out["statement"] = " ".join(parts)
    return out


def relationship_note(disclosure: dict, run_id: int) -> str:
    """Never steers a reader to an interval that leaves out a quantified term."""
    if disclosure["status"] != "quantified":
        return _RELATIONSHIP
    q = disclosure["chain_coverage"]["lines_with_quantified_chain"]
    return ("This band equals that endpoint's 'perfect' correlation bound drawn WITHOUT "
            "include_crosswalk. Neither it nor that endpoint's default 'by_factor' "
            f"interval includes the quantified classification-chain variance {q} line(s) "
            "of this run carry. " + _disclose_instead(run_id))


def methodology_sentence(data_quality: dict) -> str:
    """One sentence for a framework's methodology statement (and so its PDF), or "".

    Empty unless some line declares a chain, so a run without one keeps its statement
    byte for byte.
    """
    xw = (data_quality or {}).get("crosswalk") or {}
    if xw.get("status") not in CHAINED:
        return ""
    cov = xw["chain_coverage"]
    s = (f" Pedigree data quality and uncertainty exclude classification-chain "
         f"(crosswalk) error: {cov['lines_with_declared_chain']} of {cov['lines']} "
         "line(s) declare a chain")
    if xw["band_with_crosswalk"]:
        return (s + f", {cov['lines_with_quantified_chain']} with a quantified variance "
                f"({cov['share_of_line_co2e_pct']['quantified_chain']}% of line CO2e); "
                f"a band including it: {xw['band_with_crosswalk']}.")
    return s + ", none with a measured variance to add."

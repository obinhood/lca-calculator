"""A declared crosswalk chain: every hop checked before anything reads it, then combined.

Moved out of services/crosswalk.py, which had grown past 500 lines: `check_chain` says
what a hop must be, and why it is checked before any query. `chain_uncertainty` is
imported from services/crosswalk.py too, where it lived; it reads each hop through that
module.
"""
import math
from typing import Optional

HOP_REQUIRED_KEYS = ("from_scheme", "from_code", "to_scheme")     # non-empty strings
HOP_OPTIONAL_KEYS = ("table_version", "factor_source")            # absent, null or a string


def pinned_version(table_version: Optional[str]) -> Optional[str]:
    """A pinned table_version as registration stores it: stripped, and None when blank.

    Registration strips the version, so a hop pinned ' fy27 ' compared raw was unresolved
    against the table stored as 'fy27'. Pinning, resolution and declaration all read the
    version through this one function."""
    return None if table_version is None else (table_version.strip() or None)


def _kind(value) -> str:
    """What a JSON value is, for a refusal that expected a string."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, (int, float)):
        shown = repr(value)
        return f"the number {shown if len(shown) <= 24 else shown[:21] + '...'}"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, str):
        return "a string" if value.strip() else "blank"
    return type(value).__name__


class MalformedChain(ValueError):
    """A chain with a hop the resolver cannot read. `problems` names each problem as
    {index, key, problem}; `key` is None when the hop itself is not an object."""

    def __init__(self, problems: list):
        self.problems = problems
        first = problems[0]
        more = (f" ({len(problems)} problems in all, each in error.context.bad_hops)"
                if len(problems) > 1 else "")
        super().__init__(f"malformed hop at index {first['index']}: {first['problem']}"
                         f"{more}")


def check_chain(hops: list) -> list:
    """The hops as they are resolved and stored, or MalformedChain naming every problem.

    A hop is an object whose from_scheme, from_code and to_scheme are non-empty strings
    and whose table_version and factor_source are absent, null or strings. Anything else
    used to reach the resolver unread: a GL code sent as the JSON number 6100 failed
    `.strip()`, a table_version sent as an array failed in the database driver, and
    either, once declared, failed every calculation run of the organisation with a 500.
    Checked here, before any query: on PostgreSQL a failed statement aborts the whole
    transaction, so a bad value cannot be caught once it has reached the database.

    A pinned table_version is stripped (pinned_version). Scheme names are not checked
    against SCHEMES: a hop through an unknown scheme is unresolved, which the chain
    reports.
    """
    problems, out = [], []
    for i, h in enumerate(hops):
        if not isinstance(h, dict):
            problems.append({"index": i, "key": None,
                             "problem": f"a hop must be a JSON object, not {_kind(h)}"})
            continue
        for k in HOP_REQUIRED_KEYS:
            if k not in h:
                problems.append({"index": i, "key": k, "problem": f"{k} is missing"})
            elif not isinstance(h[k], str) or not h[k].strip():
                problems.append({"index": i, "key": k, "problem":
                                 f"{k} must be a non-empty string, not {_kind(h[k])}"})
        for k in HOP_OPTIONAL_KEYS:
            if h.get(k) is not None and not isinstance(h[k], str):
                problems.append({"index": i, "key": k, "problem":
                                 f"{k} must be a string when given, not {_kind(h[k])}"})
        if isinstance(h.get("table_version"), str):
            h = {**h, "table_version": pinned_version(h["table_version"])}
        out.append(h)
    if problems:
        raise MalformedChain(problems)
    return out


def chain_uncertainty(db, hops: list,
                      org_id: Optional[int] = None, row_authors: bool = False) -> dict:
    """Combine a chain of hops, e.g. chart of accounts -> UNSPSC -> CPC -> ISIC.

    Variances add on the log scale. An UNRESOLVABLE hop makes the whole chain
    unquantifiable rather than contributing zero — a chain is only as citable as
    its weakest link. A malformed hop raises MalformedChain before any query.
    """
    from .crosswalk import CROSSWALK_VERSION, hop_uncertainty
    hops = check_chain(hops)
    results, total_var = [], 0.0
    unresolved, uncitable, unmeasurable = [], [], []
    for h in hops:
        r = hop_uncertainty(db, from_scheme=h["from_scheme"],
                            from_code=h["from_code"], to_scheme=h["to_scheme"],
                            table_version=h.get("table_version"),
                            factor_source=h.get("factor_source"),
                            org_id=org_id, row_authors=row_authors)
        results.append(r)
        if not r["resolved"]:
            unresolved.append(f"{h['from_scheme']}->{h['to_scheme']}")
            continue
        if r.get("uncitable"):
            uncitable.append(f"{h['from_scheme']}->{h['to_scheme']}")
        # A hop that RESOLVED but is ambiguous with too few factors to measure the spread
        # is unknown, not zero. Adding 0.0 here would have quietly declared the chain
        # clean — the same failure the unresolved branch above already refuses.
        if r["variance_contribution"] is None:
            unmeasurable.append(f"{h['from_scheme']}->{h['to_scheme']}")
            continue
        total_var += r["variance_contribution"]

    quantifiable = not unresolved and not unmeasurable
    return {
        "version": CROSSWALK_VERSION,
        "hops": results,
        "hop_count": len(hops),
        "quantifiable": quantifiable,
        "total_variance": round(total_var, 6) if quantifiable else None,
        "total_sigma": round(math.sqrt(total_var), 6) if quantifiable else None,
        "combined_gsd": round(math.exp(math.sqrt(total_var)), 4) if quantifiable else None,
        "unresolved_hops": unresolved,
        "uncitable_hops": uncitable,
        "unmeasurable_hops": unmeasurable,
        "note": "Variances add on the log scale. A hop that cannot be resolved, or that "
                "resolves ambiguously with too few factors loaded to measure its spread, "
                "makes the CHAIN unquantifiable rather than contributing zero — a chain "
                "is only as citable as its weakest link.",
        "version_pinning_note": "Every hop carries its table version. A frozen report "
                                "must freeze its crosswalk versions exactly as it "
                                "freezes FX rates, or a concordance revision silently "
                                "moves a filed figure.",
    }

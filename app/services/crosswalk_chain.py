"""A declared crosswalk chain: every hop checked before anything reads it, then combined.

A chain is preparer-declared JSON (POST /activities/crosswalk_chain), resolved again at
every calculation run. A hop the resolver could not read used to reach it unread: a GL
code sent as the JSON number 6100 failed `.strip()`, and a table_version sent as an
array, or any hop text holding a NUL or half of a surrogate pair, failed in the database
driver. Declared, any of them failed every calculation run of the organisation with a
500. So every path that stores or resolves a hop checks it here first, before any query:
declaration, POST /crosswalks/chain, GET /crosswalks/resolve, and `chain_uncertainty`,
through which each run reads a stored chain (crosswalk.activity_verdict). It must be
before: on PostgreSQL a failed statement aborts the whole transaction, so a bad value
cannot be caught once it has reached the database.

Scheme names are not checked against crosswalk.SCHEMES: a hop through an unknown scheme
is unresolved, which the chain reports. `chain_uncertainty` is imported from
services/crosswalk.py too, where it lived; it reads each hop through that module.

A KEY THE RESOLVER DOES NOT READ is refused where a chain is declared or previewed
(`refuse_unknown_keys`): a hop pinned as "tableVersion" was stored, its pin ignored, and
answered by the newest version. A stored chain is read without that check, so one declared
before it resolves exactly as it did.
"""
import math
from typing import Optional

HOP_REQUIRED_KEYS = ("from_scheme", "from_code", "to_scheme")     # non-empty strings
HOP_OPTIONAL_KEYS = ("table_version", "factor_source")            # absent, null or a string
HOP_KEYS = HOP_REQUIRED_KEYS + HOP_OPTIONAL_KEYS
MAX_NAMED_LENGTH = 64
# The most characters of a caller's text a column PostgreSQL indexes may hold, unless its
# writer sets another limit. One index entry, every column of it together, holds 2,704
# bytes, and past them the insert failed as a 500. UTF-8 takes at most 4 bytes a character:
# two columns at 255 take 2,040. An index over three takes 200 each, 2,400.
MAX_INDEXED_CHARS = 255


def pinned_version(table_version: Optional[str]) -> Optional[str]:
    """A table_version as registration stores it: stripped, and None when blank.

    Registration strips the version, so a hop pinned ' fy27 ' and compared raw was
    unresolved against the table stored as 'fy27'. A blank pin never reaches this from a
    hop: `check_chain` refuses it."""
    return None if table_version is None else (table_version.strip() or None)


def unstorable(value: str) -> Optional[str]:
    """The first character of `value` the database cannot store ('U+0000'), or None.

    PostgreSQL's text type refuses NUL, and a lone surrogate (half of a UTF-16 pair, which
    JSON's '\\ud800' escape yields) has no UTF-8 encoding, so no driver can send it. In a
    query parameter, either fails the statement."""
    for ch in value:
        if ch == "\x00" or "\ud800" <= ch <= "\udfff":
            return f"U+{ord(ch):04X}"
    return None


def unstorable_problem(**texts) -> Optional[str]:
    """The refusal for the first of `texts` (name=value) the database cannot store, or None."""
    for name, value in texts.items():
        bad = unstorable(value) if isinstance(value, str) else None
        if bad:
            return f"{name} contains the character {bad}, which the database cannot store"
    return None


def too_long(name: str, stored: str, limit: int = MAX_INDEXED_CHARS,
             read_as: str = "") -> Optional[str]:
    """The refusal for a value past `limit` characters, or None. `stored` is the text as
    its indexed column holds it, which may be longer than the text sent (upper-cased,
    U+0390 is three characters): `read_as` then says what was counted."""
    if len(stored) <= limit:
        return None
    return (f"{name} must be at most {limit} characters{read_as}, and this one is "
            f"{len(stored):,}")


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


def _problem(hop: dict, key: str) -> Optional[str]:
    """What is wrong with one key of a hop object, or None."""
    required = key in HOP_REQUIRED_KEYS
    if key not in hop or (hop[key] is None and not required):
        return f"{key} is missing" if required else None
    value = hop[key]
    if not isinstance(value, str):
        return (f"{key} must be a non-empty string, not {_kind(value)}" if required
                else f"{key} must be a string when given, not {_kind(value)}")
    if required and not value.strip():
        return f"{key} must be a non-empty string, not blank"
    if key == "table_version" and not value.strip():
        # Neither a version nor no version: read as unpinned, it would be answered by
        # whichever version is newest, a table the preparer never named.
        return ("table_version is blank: name a version, or leave it out (or null) for "
                "an unpinned hop")
    bad = unstorable_problem(**{key: value})
    return None if bad is None else f"{bad}: remove it"


# Characters str.isprintable() accepts that print as nothing or as a blank: the
# default-ignorable ones that are not format characters (variation selectors, the
# combining grapheme joiner, the Hangul fillers, the Khmer and Mongolian ones) and the
# braille blank. 'tv' and a variation selector read as 'tv'.
_SHOWN_AS_NOTHING = frozenset(map(chr, (
    0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180F, 0x2800, 0x3164,
    0xFFA0, *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0))))


def named_text(text: str) -> str:
    """Text that was sent, as the product names it back (an unknown key in a refusal, a
    hop's code in the reviewer-identity gap): as sent when it prints as itself, escaped
    otherwise, and cut either way. So no text makes a response unencodable (a lone
    surrogate has no UTF-8), reorders or hides the words after it, reads as other text
    ('6100' and a zero-width space is named 6100\\u200b, and so is one that prints as
    nothing, `_SHOWN_AS_NOTHING`), or runs as long as the body. A sent backslash is
    escaped too, so a name not cut reads back as exactly what was sent."""
    shown = text if text.isprintable() and "\\" not in text and _SHOWN_AS_NOTHING.isdisjoint(
        text) else text.encode("unicode_escape").decode("ascii")
    return shown if len(shown) <= MAX_NAMED_LENGTH else (
        shown[:MAX_NAMED_LENGTH - 3] + "...")


def _unknown_keys(i: int, hop: dict) -> list:
    return [{"index": i, "key": shown,
             "problem": f"unknown key '{shown}', which the resolver would ignore: a hop "
                        f"carries only {', '.join(HOP_KEYS)}"}
            for shown in map(named_text, sorted(set(hop) - set(HOP_KEYS)))]


def check_chain(hops: list, refuse_unknown_keys: bool = False) -> list:
    """The hops as they are resolved and stored, or MalformedChain naming every problem.

    A hop is an object whose from_scheme, from_code and to_scheme are non-empty strings,
    whose table_version is absent, null or a non-blank string, and whose factor_source is
    absent, null or a string, none holding a character the database cannot store
    (`unstorable`). A pinned table_version is stripped (`pinned_version`). With
    `refuse_unknown_keys`, as where a chain is declared or previewed, a hop carries no other
    key; a stored chain is read without it, as it always was.
    """
    problems, out = [], []
    for i, h in enumerate(hops):
        if not isinstance(h, dict):
            problems.append({"index": i, "key": None,
                             "problem": f"a hop must be a JSON object, not {_kind(h)}"})
            continue
        problems += [{"index": i, "key": k, "problem": p}
                     for k in HOP_KEYS for p in (_problem(h, k),) if p]
        if refuse_unknown_keys:
            problems += _unknown_keys(i, h)
        if isinstance(h.get("table_version"), str):
            h = {**h, "table_version": pinned_version(h["table_version"])}
        out.append(h)
    if problems:
        raise MalformedChain(problems)
    return out


def chain_uncertainty(db, hops: list, org_id: Optional[int] = None,
                      row_authors: bool = False, refuse_unknown_keys: bool = False) -> dict:
    """Combine a chain of hops, e.g. chart of accounts -> UNSPSC -> CPC -> ISIC.

    Variances add on the log scale. An UNRESOLVABLE hop, or one too ambiguous to
    measure, makes the whole chain unquantifiable rather than contributing zero — a
    chain is only as quantifiable as its weakest link. An uncitable hop (no
    authoritative table) is listed in `uncitable_hops` and adds only its own measured
    spread, like any other hop. A malformed hop raises MalformedChain before any query,
    as does an unknown key with `refuse_unknown_keys` (the preview); a stored chain is
    read without it.
    """
    from .crosswalk import CROSSWALK_VERSION, hop_uncertainty
    hops = check_chain(hops, refuse_unknown_keys)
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
                "is only as quantifiable as its weakest link. A hop with no "
                "authoritative table is listed in uncitable_hops and adds only its own "
                "measured spread: the error of the correspondence itself is in no band.",
        "version_pinning_note": "Every hop carries its table version. A frozen report "
                                "must freeze its crosswalk versions exactly as it "
                                "freezes FX rates, or a concordance revision silently "
                                "moves a filed figure.",
    }

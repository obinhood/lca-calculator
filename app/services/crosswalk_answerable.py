"""Whether any row could answer, as its chain declares it, a chart-of-accounts hop no row did.

The reviewer-identity gap names each chart-of-accounts hop on a run's lines that no row
answered (attribution_crosswalk.unresolved_on_lines), and marks each one NO row can answer
as declared: the remedy's other steps would be refused for it, and only re-declaring its
chain closes it. That is judged by the rules the API applies to what those steps add, each
called here, never restated:

  * THE CODE. A row's from_code is at most MAX_CODE_LENGTH characters once stripped, each
    printing as itself (crosswalk_tenant._code_problem), and is stored upper-cased, as the
    hop's code is frozen. So 'SS' * 33, the 66 characters frozen from 33 sharp s, is a
    code a row carries, sent as the 33 sharp s: a code is judged by the shortest text that
    upper-cases to it (`_shortest_sent`).
  * THE SCHEME. A table maps the chart of accounts only to the other SCHEMES.
  * THE PIN. A table is registered only at a version crosswalk_tenant.version_text
    accepts, and a version the organisation retired takes no rows and is not registered
    again. The line freezes no pin, so it is read from the hop's own unresolved_reason, in
    the words crosswalk_tenant.select_table gives each case (`pin`).

Each part is True (no row can answer it), False, or None when the line does not say: a
code or scheme frozen as null, a pin on a line frozen before hops said why they failed
(crosswalk xw-v1), a reason in words this module does not know. A hop is True when any part
is, else None when any part is: what a line does not say is never read as answerable.
"""
import ast
import sys
from functools import lru_cache
from typing import Optional, Tuple

from .crosswalk import SCHEMES
from .crosswalk_tenant import (MAX_CODE_LENGTH, TENANT_FROM_SCHEME, CrosswalkRefused,
                               _code_problem, version_text)

# The schemes a table maps the chart of accounts to (crosswalk_tenant.register_own).
TABLE_SCHEMES = tuple(s for s in SCHEMES if s != TENANT_FROM_SCHEME)

# How select_table ends the reason for a pin the organisation's own table has no version
# of, and words the reasons for an unpinned hop no version answered.
_MISSING_END = (". A platform table is never substituted for an organisation's own: "
                "register that version, or pin one it has")
_ALL_RETIRED = ("every version of {own} is retired. A platform table is never substituted "
                "for an organisation's own: register a new version")


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


@lru_cache(maxsize=1)
def _expansions() -> dict:
    """{what a character upper-cases to: that character}, for every character whose
    upper case is longer than itself ('SS': the sharp s, 'FFI': the ffi ligature)."""
    out = {}
    for cp in range(sys.maxunicode + 1):
        up = chr(cp).upper()
        if len(up) > 1:
            out.setdefault(up, chr(cp))
    return out


def _shortest_sent(code: str) -> str:
    """The shortest text that upper-cases to `code`, each run of characters that one
    character upper-cases to read back as that character; `code` itself when it is
    within MAX_CODE_LENGTH, as no shorter text is needed."""
    if len(code) <= MAX_CODE_LENGTH:
        return code
    found, n = _expansions(), len(code)
    widths = sorted({len(k) for k in found})
    best, step = [0] * (n + 1), [1] * n
    for i in range(n - 1, -1, -1):
        best[i] = 1 + best[i + 1]
        for w in widths:
            if i + w <= n and code[i:i + w] in found and 1 + best[i + w] < best[i]:
                best[i], step[i] = 1 + best[i + w], w
    out, i = [], 0
    while i < n:
        out.append(found[code[i:i + step[i]]] if step[i] > 1 else code[i])
        i += step[i]
    return "".join(out)


def _code_refused(code) -> Optional[bool]:
    if not isinstance(code, str):
        return None
    if code != code.strip().upper():
        return True                 # a row's code is stored stripped and upper-cased
    return _code_problem("from_code", _shortest_sent(code)) is not None


def _version_refused(version: str) -> bool:
    try:
        version_text(version)
    except CrosswalkRefused:
        return True
    return False


def _literal(text: str) -> Tuple[Optional[str], str]:
    """(the string literal `text` starts with, as repr() writes one, read back; the text
    after it), or (None, text) when it starts with none."""
    if not text or text[0] not in "'\"":
        return None, text
    i = 1
    while i < len(text) and text[i] != text[0]:
        i += 2 if text[i] == "\\" else 1
    try:
        value = ast.literal_eval(text[:i + 1])
    except (SyntaxError, ValueError):
        return None, text
    return (value, text[i + 1:]) if isinstance(value, str) else (None, text)


def pin(hop: dict) -> Tuple[Optional[str], Optional[bool]]:
    """(the version the hop was pinned to, when its line says no table answered it at that
    version; whether no row can answer the hop through that pin: True, False, or None when
    the line does not say). A hop a table answered rests on a live version: (None, False)."""
    if _is_count(hop.get("table_id")):
        return None, False
    why, to = hop.get("unresolved_reason"), hop.get("to_scheme")
    if not isinstance(why, str) or not isinstance(to, str):
        return None, None
    own = f"this organisation's own {TENANT_FROM_SCHEME} -> {to} table"
    no_table = f"no registered {TENANT_FROM_SCHEME} -> {to} crosswalk"
    if why.startswith(f"{own} has no version "):
        version, rest = _literal(why[len(f"{own} has no version "):])
        if version is not None and rest == _MISSING_END:
            return version, _version_refused(version)
    if why.startswith("version "):
        version, rest = _literal(why[len("version "):])
        if version is not None and rest.startswith(f" of {own} was retired at "):
            return version, True    # it takes no rows, and is not registered again
    if hop.get("retired_at"):
        return None, True
    if why.startswith(f"{no_table} at version "):
        version = why[len(f"{no_table} at version "):]
        return version, _version_refused(version)
    if why in (no_table, _ALL_RETIRED.format(own=own)):
        return None, False          # unpinned: a version registered now answers it
    return None, None


def counted(flags: list) -> dict:
    """The gap's count of hops no row can answer as declared, from each hop's
    `no_row_can_answer`. Null when any is None, as a count of the others alone would
    read what a line does not say as a row can: with how many are known, and why."""
    known, unknown = flags.count(True), flags.count(None)
    if not unknown:
        return {"hops_no_row_can_answer_as_declared": known}
    one = unknown == 1
    return {"hops_no_row_can_answer_as_declared": None,
            "hops_known_no_row_can_answer_as_declared": known,
            "hops_no_row_can_answer_as_declared_unknown_reason": (
                f"Whether a row can answer {unknown} of these hops as declared cannot be "
                f"determined: {'its line does' if one else 'their lines do'} not say how "
                f"{'it was' if one else 'they were'} declared, or why no row answered "
                f"{'it' if one else 'them'}, and that is not taken as a row can"
                + (f"; no row can answer {known} other{'' if known == 1 else 's'} as "
                   f"declared" if known else ""))}


def no_row_can_answer(hop: dict) -> Optional[bool]:
    """Whether no row can answer `hop`, a chart-of-accounts hop no row answered, as its
    chain declares it: True when its code, its scheme or its pin is one the API refuses
    the remedy for, False when none is, None when its line does not say."""
    to = hop.get("to_scheme")
    parts = (_code_refused(hop.get("from_code")),
             to not in TABLE_SCHEMES if isinstance(to, str) else None, pin(hop)[1])
    return True if True in parts else None if None in parts else False

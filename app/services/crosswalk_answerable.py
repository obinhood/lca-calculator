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

A code or scheme a line froze as null is not known to be either.
"""
import sys
from functools import lru_cache
from typing import Optional

from .crosswalk import SCHEMES
from .crosswalk_tenant import MAX_CODE_LENGTH, TENANT_FROM_SCHEME, _code_problem

# The schemes a table maps the chart of accounts to (crosswalk_tenant.register_own).
TABLE_SCHEMES = tuple(s for s in SCHEMES if s != TENANT_FROM_SCHEME)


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


def no_row_can_answer(hop: dict) -> bool:
    """Whether no row can answer `hop`, a chart-of-accounts hop no row answered, as its
    chain declares it: its code is one no row may carry, or no table maps to its scheme."""
    to = hop.get("to_scheme")
    return _code_refused(hop.get("from_code")) is True or (
        isinstance(to, str) and to not in TABLE_SCHEMES)

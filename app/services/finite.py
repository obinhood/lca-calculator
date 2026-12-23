"""Every number a write stores is finite, and inside the range its field allows.

Python floats admit inf and nan, and so does nearly every way in: FastAPI reads "inf" and
"nan" as float query values, and `json.loads` reads NaN and Infinity (and 1e400 as inf).
No disclosure can state one and JSON cannot carry one (RFC 8259 §6). Starlette refuses to
render it, so a stored inf made every read of it a 500, and SQLite stores a bound NaN as
NULL, a silent nothing.

One rule (`math.isfinite`), at the write: `number` and `loads` refuse the value, a 400
naming the field.
"""
import json
import math
from typing import Any


class NotFinite(ValueError):
    """A number a write was given that is not finite, or not in its range (400)."""


def number(name: str, value, *, low=None, high=None, above=None):
    """`value` when it is a finite number inside the bounds (low/high inclusive, above
    exclusive), else NotFinite naming `name`. None passes: a field not sent is not a number."""
    if value is None:
        return None
    if not (isinstance(value, (int, float)) and math.isfinite(value)
            and (low is None or value >= low) and (high is None or value <= high)
            and (above is None or value > above)):
        said = [f"{op} {b:g}" for op, b in ((">=", low), (">", above), ("<=", high))
                if b is not None]
        raise NotFinite(f"{name} must be a finite number{' ' if said else ''}"
                        f"{' and '.join(said)}")
    return value


def _refuse_constant(name: str):
    raise ValueError(f"{name} is not a JSON number (RFC 8259 numbers are finite)")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} overflows to infinity, which is not a JSON number "
                         f"(RFC 8259 numbers are finite)")
    return value


def loads(text: str) -> Any:
    """`json.loads`, refusing NaN, Infinity and numbers that overflow to infinity."""
    return json.loads(text, parse_constant=_refuse_constant, parse_float=_finite_float)

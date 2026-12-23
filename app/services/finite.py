"""Every number a write stores, and a run commits, is finite.

Python floats admit inf and nan, and so does nearly every way in: FastAPI reads "inf" and
"nan" as float query values, `json.loads` reads NaN and Infinity (and 1e400 as inf), and a
product or sum of finite figures overflows (1e308 L of diesel). No disclosure can state
one and JSON cannot carry one (RFC 8259 §6). Starlette refuses to render it, so a stored
inf made every read of it a 500, and SQLite stores a bound NaN as NULL, a silent nothing.

Two gates over one rule (`math.isfinite`):
- write: `number` and `loads` refuse the value, a 400 naming the field;
- run: `guard_run` refuses a line, pool or ratio that is not finite as it is flushed, a
  422 naming the activity, position or removal, so no such run is ever committed.
"""
import json
import math
from typing import Any, List

from sqlalchemy import Float, Text, event, inspect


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


def _walk(obj: Any, path: str, found: List[str]) -> Any:
    """`obj` with each non-finite float replaced by None, its path appended to `found`."""
    if isinstance(obj, float):
        if math.isfinite(obj):
            return obj
        found.append(path or "$")
        return None
    if isinstance(obj, dict):
        return {k: _walk(v, f"{path}.{k}" if path else str(k), found) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_walk(v, f"{path}[{i}]", found) for i, v in enumerate(obj)]
    return obj


class NonFiniteRun(Exception):
    """A run with a figure that is not finite, refused before anything is committed."""

    def __init__(self, found: List[dict]):
        self.found = found
        shown = "; ".join(f["where"] for f in found[:5])
        more = f"; and {len(found) - 5} more" if len(found) > 5 else ""
        super().__init__(
            f"the run is refused: {len(found)} of its figures are not finite numbers "
            f"({shown}{more}). Nothing was written. Correct what it names (a quantity or "
            f"amount too large for its factor, or a stored inf or NaN) and run again.")


_NAMED_BY = (("activity_id", "activity"), ("position_id", "financed position"),
             ("removal_record_id", "removal record"), ("category", "Scope 3 category"),
             ("entity_key", "entity"), ("market_key", "residual mix market"))


def _non_finite_fields(obj) -> List[str]:
    """The Float columns of `obj` holding inf or nan, and each JSON Text column holding a
    non-finite number, read from loaded values only (never a lazy load mid-flush)."""
    out, loaded = [], inspect(obj).dict
    for attr in inspect(obj).mapper.column_attrs:
        v, kind = loaded.get(attr.key), attr.columns[0].type
        if isinstance(kind, Float) and isinstance(v, float) and not math.isfinite(v):
            out.append(f"{attr.key} {v}")
        elif isinstance(kind, Text) and isinstance(v, str) and ("Infinity" in v or "NaN" in v):
            try:
                parsed = json.loads(v)
            except ValueError:
                continue
            found: List[str] = []
            if isinstance(parsed, (dict, list)):
                _walk(parsed, attr.key, found)
            out.extend(found)
    return out


def _largest_lines(session, run_id: int) -> str:
    """The run's three largest lines, for a pool that overflows though each line is finite."""
    rows = [(abs(d["co2e"]), o) for o in list(session.identity_map.values()) + list(session.new)
            for d in (inspect(o).dict,)
            if d.get("run_id") == run_id and isinstance(d.get("co2e"), float)]
    rows.sort(key=lambda r: r[0] if math.isfinite(r[0]) else math.inf, reverse=True)
    return ", ".join(f"{_name(o)} ({o.co2e:.3g} kg)" for _, o in rows[:3])


def _name(obj) -> str:
    loaded = inspect(obj).dict
    return next((f"{what} {loaded[k]}" for k, what in _NAMED_BY
                 if loaded.get(k) is not None), obj.__tablename__)


class guard_run:
    """While open, a flush of `run`, or of a row carrying its run_id, that holds a figure
    that is not finite raises NonFiniteRun; `calc.compute_co2e` then rolls the run back.

    Checked as each row is flushed rather than once at the end, because a flushed row
    the run holds no reference to can leave the identity map before the commit, and
    before SQLite binds a NaN as NULL. `stop()` it in a `finally`."""

    def __init__(self, db, run):
        self.db, self.run = db, run
        event.listen(db, "before_flush", self._check)

    def stop(self) -> None:
        event.remove(self.db, "before_flush", self._check)

    def _check(self, session, flush_context, instances) -> None:
        run_id, found = self.run.id, []
        for obj in list(session.new) + list(session.dirty):
            mine = obj is self.run or (
                run_id is not None and inspect(obj).dict.get("run_id") == run_id)
            for field in (_non_finite_fields(obj) if mine else ()):
                where = f"{'the run' if obj is self.run else _name(obj)}: {field}"
                if obj is self.run and run_id is not None:
                    largest = _largest_lines(session, run_id)
                    where += f" (its largest lines: {largest})" if largest else ""
                found.append({"where": where, "row": obj.__tablename__})
        if found:
            raise NonFiniteRun(found)

"""Every number a write stores, a run commits, and a document renders is finite.

Python floats admit inf and nan, and so does nearly every way in: FastAPI reads "inf" and
"nan" as float query values, `json.loads` reads NaN and Infinity (and 1e400 as inf), and a
product or sum of finite figures overflows (1e308 L of diesel). No disclosure can state
one and JSON cannot carry one (RFC 8259 §6). Starlette refuses to render it, so a stored
inf made every read of it a 500, and SQLite stores a bound NaN as NULL, a silent nothing.

Three gates over one rule (`math.isfinite`):
- write: `number` and `loads` refuse the value, a 400 naming the field;
- run: `guard_run` refuses a line, pool or ratio that is not finite as it is flushed, a
  422 naming the activity, position or removal, so no such run is ever committed;
- render: `sanitise` shows a figure that is not finite as null, says why, and marks the
  document not ready; `JSONResponse` does it for any body that would have been a 500, so
  a run stored before the guard existed is still served.
"""
import json
import math
from typing import Any, Callable, List, Optional

from fastapi.responses import JSONResponse as _StarletteJSON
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


def _json_kind(value: Any) -> str:
    for kind, name in ((bool, "a boolean"), (str, "a string"), (list, "a list")):
        if isinstance(value, kind):
            return name
    return "a number"


def loads_object(name: str, text: Optional[str]) -> Optional[dict]:
    """The JSON object a write was given in the text field `name`, or ValueError saying what
    was sent instead. None when nothing was: the field is absent or empty, or is `null`."""
    if not text:
        return None
    try:
        value = loads(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be valid JSON: {exc}")
    except RecursionError:
        raise ValueError(f"{name} must be valid JSON: it is nested too deeply to read")
    if value is None or isinstance(value, dict):
        return value
    shown = text.strip()
    raise ValueError(f"{name} must be a JSON object, and {_json_kind(value)} was sent: "
                     f"{shown[:80]}{'...' if len(shown) > 80 else ''}")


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


def sanitise(payload: Any, *, document: bool = False) -> Any:
    """`payload` unchanged when every figure in it is finite. Otherwise each figure that
    is not is null, `non_finite_figures` says which and why, every whole-document verdict
    that said ready says not ready, and a `document` (a report) carries the reason as a
    blocker, so neither its JSON nor its PDF or CSV can be filed as if nothing was lost."""
    found: List[str] = []
    clean = _walk(payload, "", found)
    if not found:
        return payload
    if not isinstance(clean, dict):
        return clean
    from ..reports.compliance import READINESS_KEYS     # the PDF banner's and checklist's
    from .filed_document import OWN_VERDICTS
    listed = ", ".join(found[:10]) + (" ..." if len(found) > 10 else "")
    reason = (f"{len(found)} figure(s) are not finite numbers (infinite, or not a number) "
              f"and are shown as null: {listed}. No such figure can be stated or filed: a "
              f"run holding one predates the check that now refuses it, so compute a new "
              f"run; otherwise correct the input it is computed from.")
    clean["non_finite_figures"] = {"count": len(found), "paths": found[:100], "reason": reason}
    for key in READINESS_KEYS + tuple(v[0] for v in OWN_VERDICTS.values()):
        if clean.get(key) is True:
            clean[key] = False
    if document and isinstance(clean.get("blockers", []), list):
        clean["blockers"] = list(clean.get("blockers") or []) + [reason]
    return clean


class JSONResponse(_StarletteJSON):
    """Starlette's JSONResponse, except that a body holding a non-finite float is served
    with it as null and the reason (`sanitise`) instead of failing as a 500; a body with a
    top-level `blockers` list is a gated document, and carries the reason there too.

    That is for a READ (GET, HEAD): what is stored is shown, and what is not finite says
    so. Any other method's success is refused instead (422): its result is what the
    request did, a write's 'stored: true' or a check's 'reconciles: true', and none can be
    reported over a figure that is not finite. A response that is already a refusal keeps
    its status, sanitised."""

    _lost = None

    def render(self, content: Any) -> bytes:
        try:
            return super().render(content)
        except ValueError as exc:            # json.dumps(allow_nan=False)
            if "Out of range float" not in str(exc):
                raise
            gated = isinstance(content, dict) and isinstance(content.get("blockers"), list)
            clean = sanitise(content, document=gated)
            self._lost = (clean.get("non_finite_figures") if isinstance(clean, dict)
                          else None) or {"count": 1, "paths": ["$"]}
            return super().render(clean)

    async def __call__(self, scope, receive, send) -> None:
        if self._lost and self.status_code < 400 and scope.get("method") not in ("GET",
                                                                                 "HEAD"):
            await _not_a_success(scope.get("method"), self._lost)(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def _not_a_success(method, lost: dict) -> _StarletteJSON:
    paths = lost["paths"]
    said = ", ".join(paths[:10]) + (" ..." if len(paths) > 10 else "")
    message = (f"not a success: the result of this {method} holds {lost['count']} "
               f"figure(s) that are not finite numbers (infinite, or not a number): {said}. "
               f"No such figure can be stated or filed (RFC 8259 numbers are finite), so the "
               f"result is not reported. Correct the input it is computed from; a request "
               f"that writes may already have stored the figure, and a read (GET) shows it "
               f"as null, with the reason.")
    context = {"non_finite_figures": {"count": lost["count"], "paths": paths[:100]}}
    return _StarletteJSON({"detail": message, "error": {
        "status": 422, "code": "validation_error", "message": message, "context": context}},
        status_code=422)


def shown(value, unit: str, spec: str = "") -> str:
    """A figure in a sentence, as the report printed it (`spec` is its format: "0.013
    tCO2e", "50 kWh"), or "not a finite number" where it is infinite or not a number:
    never "inf tCO2e"."""
    if isinstance(value, (int, float)) and math.isfinite(value):
        return f"{value:{spec}} {unit}"
    return "not a finite number"


def apart(a: float, b: float, places: int = 1, kind: str = "f") -> tuple:
    """Two figures for a sentence that says which of them is more, to `places`, or to as many
    as it takes for them to read apart: a target of 89.6% was refused as "90% is below 90%"."""
    while True:
        said = f"{a:.{places}{kind}}", f"{b:.{places}{kind}}"
        if said[0] != said[1] or a == b or places >= 17:
            return said
        places += 1


def share_pct(part: float, whole: float) -> float:
    """`part` of `whole` in percent, to two decimals, or to as many as it takes to be less than
    100 where some is left out: 19,999 of 20,000 was published, and judged, as 100.0%. A sum of
    kWh that misses its total by the last bits of a float is all of it."""
    pct = 100.0 * part / whole
    if part < whole and not math.isclose(part, whole, rel_tol=1e-12):
        return float(apart(pct, 100.0, 2)[0])
    return round(pct, 2)


def said_apart(text: Callable[[str, str], str], a: float, b: float, places: int,
               kind: str = "f") -> dict:
    """`text(a, b)` with the two printed apart, and as runs were filed under it, to `places`:
    what `remedies.GateTexts.refuse` takes as `says` and `was`."""
    return {"says": text(*apart(a, b, places, kind)),
            "was": text(f"{a:.{places}{kind}}", f"{b:.{places}{kind}}")}


def percent(value: float, places: int = 1, *, beside: Optional[float] = None) -> str:
    """A percentage in a sentence, "33.3%", or "under 0.1%" where it is more than none and
    would be printed as none: a fall of 0.04% was evidence of "a reduction of 0.0%". `beside`
    is the percentage the sentence says it is over or under (`apart`)."""
    said = f"{value:.{places}f}" if beside is None else apart(value, beside, places)[0]
    return f"{said if float(said) or not value else f'under {10 ** -places:.{places}f}'}%"


def kg(value) -> str:
    """A figure for plain text, in kgCO2e, or that it is not stated: None, inf or nan."""
    if isinstance(value, (int, float)) and math.isfinite(value):
        return f"{value:.2f} kgCO2e"
    return "not stated (not a finite number)" if value is not None else "not stated"


def ratio(numerator: float, denominator: float, name: str) -> float:
    """`numerator / denominator`, or a 400 (ReportInputError) naming the request input
    `name` when a finite numerator over it overflows: 5e-324 passes "finite and > 0", and
    an intensity over it is inf. A numerator that is itself not finite is the run's, not
    the input's, and is returned for `sanitise` to show as null with its reason."""
    value = numerator / denominator
    if math.isfinite(value) or not math.isfinite(numerator):
        return value
    from .report_inputs import ReportInputError
    raise ReportInputError(f"{name}={denominator!r} is too small: {numerator!r} over it is "
                           f"not a finite number; state it in a larger unit")


class NonFiniteRun(Exception):
    """A run with a figure that is not finite, refused before anything is committed.
    `explained(remedies(...))` is its message with what the API accepts for each source."""

    def __init__(self, found: List[dict]):
        self.found = found
        shown = "; ".join(f["where"] for f in found[:5])
        more = f"; and {len(found) - 5} more" if len(found) > 5 else ""
        self.said = (f"the run is refused: {len(found)} of its figures are not finite "
                     f"numbers ({shown}{more}). Nothing was written.")
        super().__init__(f"{self.said} Correct what it names and run again.")

    def explained(self, fixes: List[str]) -> str:
        return f"{self.said} What the API accepts: {'; '.join(fixes)}." if fixes else str(self)


_NAMED_BY = (("activity_id", "activity"), ("position_id", "financed position"),
             ("removal_record_id", "removal record"), ("category", "Scope 3 category"),
             ("entity_key", "entity"), ("market_key", "residual mix market"))
# A row a run is computed FROM, whose remedy is its own. A row that pools the run's lines
# (the run, an entity's consolidation, a residual mix market) is remedied by its largest
# lines'; any other row is named with no remedy rather than a wrong one.
_SOURCES = ("activity", "financed position", "removal record", "Scope 3 category")
_POOLS = ("entity", "residual mix market")


def remedies(db, found: List[dict], reporting_period_id=None, gwp_set=None, *,
             include_financed: Optional[bool] = None, financed_as_of: Optional[str] = None,
             financed_include_scope3: bool = True) -> List[str]:
    """For each source a refused run names, once and in order, the remedy the API takes:
    a remedy the product prints must be one it accepts, so where none exists it says so.
    The run is asked for with all it was asked with: a bare call computes every activity the
    organisation has, under AR6, and one that left out the day its financed positions were to
    be of counted 3,000 kg of them for 1,500."""
    of = [p for p in (
        f"reporting_period_id={reporting_period_id}" if reporting_period_id is not None else "",
        f"gwp_set={gwp_set}" if gwp_set else "",
        *(("include_financed=false",) if include_financed is False else (
            "include_financed=true" if include_financed else "",
            f"financed_as_of={financed_as_of}" if financed_as_of else "",
            "financed_include_scope3=false" if not financed_include_scope3 else ""))) if p]
    seen, out = set(), []
    for f in found:
        for kind, ident in ([f["source"]] if f.get("source") else f.get("lines") or []):
            if (kind, ident) not in seen:
                seen.add((kind, ident))
                out.append(_remedy(db, kind, ident, reporting_period_id, of))
    return out


def _remedy(db, kind: str, ident, period_id, of: list) -> str:
    from .run_calls import run_call
    if kind == "activity":
        from ..models import ActivityRecord
        from .declared_again import declared_again
        from .erasure_record import held_by, may_have_left_out
        from .lifecycle import runs_freezing_activity
        froze, may_have = held_by(runs_freezing_activity(db, ident))
        row = db.get(ActivityRecord, ident)
        again = declared_again([row]) if row is not None else None
        again = f", {again}," if again else ""
        if not froze and not may_have:
            return (f"activity {ident}: remove it with DELETE /activities/{ident}?reason="
                    f"correction, then upload the row again with a quantity its factor can "
                    f"multiply{again.rstrip(',')}")
        why = f"run(s) {', '.join(map(str, froze))} froze it, so" if froze else \
            f"{may_have_left_out(may_have, 'it')}, and"
        return (f"activity {ident}: {why} DELETE "
                f"/activities/{ident} keeps it (mode=hard is refused with 409, mode=auto "
                f"redacts its text only): void it with POST /activities/{ident}/void, whose "
                f"JSON body says why as `reason`, then upload the row again with a quantity "
                f"its factor can multiply{again} and compute the run again ({run_call(of)})")
    if kind == "financed position":
        return (f"financed position {ident}: no route corrects or removes a financed "
                f"position, so compute the run without financed emissions: "
                f"{run_call([*(p for p in of if 'financed' not in p), 'include_financed=false'])}")
    if kind == "removal record":
        return (f"removal record {ident}: void it with POST /removals/{ident}/void, whose "
                f"JSON body says why as `reason`, then record the right one (POST /removals)")
    if kind == "Scope 3 category":
        of = period_id if period_id is not None else "<its period's id>"
        return (f"Scope 3 category {ident}: declare it again with finite figures, POST "
                f"/scope3/declarations?reporting_period_id={of}&category={ident}, which "
                f"replaces the stored declaration")
    return (f"{kind} {ident}: no route the API offers corrects or removes it, so no run "
            f"that includes it can be computed")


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


def _largest_lines(session, run_id: int) -> list:
    """The run's three largest lines, for a pool that overflows though each line is finite."""
    rows = [(abs(d["co2e"]), o) for o in list(session.identity_map.values()) + list(session.new)
            for d in (inspect(o).dict,)
            if d.get("run_id") == run_id and isinstance(d.get("co2e"), float)]
    rows.sort(key=lambda r: r[0] if math.isfinite(r[0]) else math.inf, reverse=True)
    return [o for _, o in rows[:3]]


def _source(obj):
    """(what, id) of the first key that names `obj`, or (its table, None)."""
    loaded = inspect(obj).dict
    return next(((what, loaded[k]) for k, what in _NAMED_BY if loaded.get(k) is not None),
                (obj.__tablename__, None))


def _name(obj) -> str:
    what, ident = _source(obj)
    return what if ident is None else f"{what} {ident}"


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
                entry = {"row": obj.__tablename__}
                what, ident = _source(obj)
                if obj is not self.run and what in _SOURCES:
                    entry["source"] = [what, ident]
                elif run_id is not None and (obj is self.run or what in _POOLS):
                    largest = _largest_lines(session, run_id)
                    entry["lines"] = [list(_source(o)) for o in largest
                                      if _source(o)[0] in _SOURCES]
                    if obj is self.run and largest:
                        where += " (its largest lines: " + ", ".join(
                            f"{_name(o)} ({o.co2e:.3g} kg)" for o in largest) + ")"
                found.append({"where": where, **entry})
        if found:
            raise NonFiniteRun(found)

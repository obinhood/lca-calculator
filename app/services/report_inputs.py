"""A report's inputs, read by its route's own declaration on every surface that renders it.

`GET /reports/<key>` declares its inputs in its signature, and FastAPI parses them: their
types, their defaults, which are required. `/export/<key>` and `/compliance/<key>` render
the same report from the same query string, and they used to read it through a second,
hand-written copy of every route's declaration in `reports.export`. The copies drifted,
and each drift filed a document that disagreed with the report it claimed to be:

* SB 253 defaulted `assurance_level` to "limited" where the route defaults to "none", so
  the exported filing was ready, assured and blocker-free while the report was blocked
  for having no assurance;
* SECR dropped `intensity_denominator_period_days` and `comparative_run_id`, ESRS E1
  `revenue_period_days` and `comparative_run_id`, and CDP the period, so a report the
  route called ready was exported as a draft blocked on the very inputs it was sent;
* EcoVadis defaulted the denominator unit to nothing, CBAM and the EU Taxonomy invented
  the year their route requires, and every boolean was read by a looser rule than the
  route's ("maybe" was False);
* the removals statement exported a different payload from the one the route returns,
  without its gross, removals and net figures; neutrality and assurance readiness
  answered an organisation with no run in the export and 404 on the route.

So there is one declaration, the route's. `read_inputs` parses a query string with it —
`request_params_to_args` over the route's own path and query fields, the call FastAPI
makes for the route — and the route and its export and checklist hand the result to the
same renderer in `reports.export.BUILDERS`. A refusal is the route's refusal too: inputs
that do not parse answer 422 with FastAPI's errors (`ReportInputInvalid`), an input the
renderer refuses answers 400 (`ReportInputError`), an object the organisation does not
own answers 404 (`ReportObjectNotFound`), on every one of the three surfaces alike.

Narrative inputs (`services.report_narrative`) are not in the route's query declaration:
they travel in the POST form's body, validated by that body's model, and are passed
through as given.
"""
import math
from typing import Annotated, Any, Dict, List, Mapping, Optional

from annotated_types import Interval

# An integer report input (an id, a year, a count of days) is one a row can hold: SQLite's
# INTEGER is signed 64-bit, and its driver raised OverflowError binding a wider value, so
# 2**63 as a run id was a 500 on every route, export and checklist. Declared on the route,
# it is refused with the 422 of any input out of range, by all three.
DbInt = Annotated[int, Interval(ge=-(2 ** 63), le=2 ** 63 - 1)]


class ReportInputError(ValueError):
    """An input this report refuses: 400 with this message, on the report route, its
    export and its checklist alike."""


class ReportInputInvalid(ReportInputError):
    """Inputs that do not parse against the report route's declaration: 422 with
    FastAPI's own errors, exactly as the route answers them."""

    def __init__(self, errors: List[dict]):
        self.errors = errors
        super().__init__("; ".join(
            f"{'.'.join(str(x) for x in (e.get('loc') or ())[1:])}: {e.get('msg', '')}"
            for e in errors))


class ReportObjectNotFound(LookupError):
    """The object a report is about is not this organisation's (or exists nowhere): 404
    with this message, as the route answers it."""


def report_route(key: str):
    """The GET route that renders `key`: `/reports/<key>`, or `/reports/<key>/{assessment_id}`
    for a report about one assessment. Exactly one, or the registry has a key no route
    declares and nothing can be read for it."""
    from fastapi.routing import APIRoute
    from ..main import app          # the route table IS the declaration; main imports us
    paths = {f"/reports/{key}", f"/reports/{key}/{{assessment_id}}"}
    found = [r for r in app.routes if isinstance(r, APIRoute) and r.path in paths
             and "GET" in r.methods]
    if len(found) != 1:
        raise LookupError(f"{len(found)} GET routes declare the inputs of {key!r}")
    return found[0]


def declared_inputs(key: str) -> list:
    """The route's path and query fields (FastAPI `ModelField`s), in declaration order."""
    dependant = report_route(key).dependant
    return [*dependant.path_params, *dependant.query_params]


def read_inputs(key: str, params: Mapping[str, Any]) -> Dict[str, Any]:
    """`params` read the way the report's route reads its query string.

    Undeclared keys are ignored, as the route ignores them; an empty string is a value,
    validated like any other, as it is in a URL. Raises `ReportInputInvalid` with the
    errors the route would answer with, each located in the query: an assessment's
    route takes its id in the path, but `/export` and `/compliance` take every input in
    the query string, and a 422 saying "path" asked for it where the URL has no slot.
    """
    from fastapi.dependencies.utils import request_params_to_args
    from .report_narrative import narrative_keys
    values, errors = request_params_to_args(declared_inputs(key), params)
    if errors:
        raise ReportInputInvalid([{**e, "loc": ("query", *tuple(e.get("loc") or ())[1:])}
                                  for e in errors])
    for name in narrative_keys(key):
        values[name] = params.get(name)
    return values


def owned(db, model, object_id, organisation_id: int, what: str):
    """The organisation's own `model` row `object_id`, or `ReportObjectNotFound` (404):
    another organisation's id answers exactly like one that does not exist."""
    found = db.query(model).filter(model.id == object_id,
                                   model.organisation_id == organisation_id).first()
    if found is None:
        raise ReportObjectNotFound(f"{what} not found for this organisation")
    return found


def require_finite_positive(value: Optional[float], message: str) -> None:
    """Refuse a supplied number that is not finite and > 0 (absent is not refused here:
    the renderer reports an absent input as a blocker)."""
    if value is not None and (not math.isfinite(value) or value <= 0):
        raise ReportInputError(message)


def require_one_of(value: str, allowed: tuple, message: str) -> None:
    if value not in allowed:
        raise ReportInputError(message)

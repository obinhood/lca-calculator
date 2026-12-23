"""Every request is checked at its route's boundary, once, before its handler reads it.

One route class (`boundary_route`, the app's `route_class`, set in main.py before any route
is declared) holds every route to the rules below, so a route added tomorrow is held to them
the day it is added and no route can leave one out. Each was answered differently, route by
route, before:

- AN INTEGER PAST ITS COLUMN. 2**63 in a query or path parameter answered 500 on 60
  operations (SQLite's driver will not bind it), and on PostgreSQL a year or a day count
  of 2**31 answered 500 from the int4 column it was written to. Every integer parameter is
  held to its column's range, PostgreSQL's integer or, for LIMIT and OFFSET, bigint, met
  with any narrower range it declares itself: a 422 naming it, and the range stated in the
  OpenAPI document. An id `services.tenant_ids.own` resolves is left to it: it answers any
  id past the column as the id that exists nowhere it is (RESOLVED_AS_MISSING).
"""
import copy
import types
import typing
from typing import Callable, Optional

from annotated_types import Ge, Le
from fastapi._compat import ModelField
from fastapi.routing import APIRoute

INT4 = (-(2 ** 31), 2 ** 31 - 1)      # PostgreSQL integer: every Integer column
INT8 = (-(2 ** 63), 2 ** 63 - 1)      # bigint: SQL LIMIT and OFFSET (and SQLite's INTEGER)
WINDOW = frozenset(("limit", "offset"))

# (method, path, parameter) resolved by services.tenant_ids.own, whose answer for an id
# past the column is the 404 another tenant's id gets, word for word
# (tests/test_tenant_ids_on_writes.py). A range refusal would tell them apart.
RESOLVED_AS_MISSING = frozenset({("POST", "/calculate/run", "reporting_period_id"),
                                 ("POST", "/removals", "reporting_period_id"),
                                 ("POST", "/removals", "entity_id"),
                                 ("POST", "/removals", "reverses_record_id")})


# --- integer parameters -------------------------------------------------------------------

def _integer_metadata(annotation) -> Optional[list]:
    """The metadata nested in `annotation` when it is int, Optional[int] or either one
    Annotated (report_inputs.DbInt); None for any other type, bool included."""
    found = []
    while True:
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            annotation, *more = typing.get_args(annotation)
            found += more
        elif origin in (typing.Union, types.UnionType):
            arms = [a for a in typing.get_args(annotation) if a is not type(None)]
            if len(arms) != 1:
                return None
            annotation = arms[0]
        else:
            return found if annotation is int else None


def held_to_column(field: ModelField, lo: int, hi: int) -> Optional[ModelField]:
    """`field` held to [lo, hi] met with every range it declares, or None if it is not an
    integer. Pydantic applies the LAST of two bounds, not the narrower, so the one added
    is the intersection: appended alone, le=2**31-1 would have let a declared le=15 take
    16."""
    nested = _integer_metadata(field.field_info.annotation)
    if nested is None:
        return None
    declared = nested + list(field.field_info.metadata)
    ge = max([lo] + [m.ge for m in declared if getattr(m, "ge", None) is not None])
    le = min([hi] + [m.le for m in declared if getattr(m, "le", None) is not None])
    info = copy.copy(field.field_info)
    info.metadata = [*field.field_info.metadata, Ge(ge), Le(le)]
    return ModelField(field_info=info, name=field.name, mode=field.mode)


def _dependants(dependant):
    stack = [dependant]
    while stack:
        d = stack.pop()
        yield d
        stack.extend(d.dependencies)


def _bound_integers(route: APIRoute) -> None:
    for d in _dependants(route.dependant):
        for fields in (d.path_params, d.query_params):
            for i, field in enumerate(fields):
                if any((m, route.path_format, field.alias) in RESOLVED_AS_MISSING
                       for m in route.methods):
                    continue
                held = held_to_column(field, *(INT8 if field.alias in WINDOW else INT4))
                if held is not None:
                    fields[i] = held


# --- the route class ----------------------------------------------------------------------

def boundary_route() -> type:
    """The app's route class."""

    class BoundaryRoute(APIRoute):
        def __init__(self, path: str, endpoint: Callable, **kwargs):
            super().__init__(path, endpoint, **kwargs)
            _bound_integers(self)

    return BoundaryRoute

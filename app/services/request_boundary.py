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
- MALFORMED JSON BEFORE THE CREDENTIAL. FastAPI decodes a body it parses itself before any
  dependency runs, so a caller with no key got 422 where the credential decides 401 or 403,
  and an upload's multipart body without its boundary 400. The body is read ahead of
  FastAPI here, and its refusal raised only once the route's dependencies, the credential
  among them, have run: FastAPI's own 422 json_invalid, or its 400.
"""
import copy
import email.message
import json
import types
import typing
from typing import Callable, Optional

from annotated_types import Ge, Le
from fastapi import HTTPException, Request, params
from fastapi._compat import ModelField
from fastapi.dependencies.utils import get_dependant
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException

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

_UNREAD = object()                    # what FastAPI is handed for JSON refused later
_REFUSAL = "lca.boundary.body_refusal"     # a request.scope key


# --- the shared rules ---------------------------------------------------------------------

def is_json_media_type(content_type: Optional[str]) -> bool:
    """FastAPI's own test for a body it decodes as JSON: no Content-Type at all, or
    application/json or application/<anything>+json, whatever its parameters."""
    if not content_type:
        return True
    message = email.message.Message()
    message["content-type"] = content_type
    subtype = message.get_content_subtype()
    return message.get_content_maintype() == "application" and (
        subtype == "json" or subtype.endswith("+json"))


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

def _decode_ahead(request: Request, raw: bytes) -> None:
    """Decode a body FastAPI would decode itself, keeping its refusal for later: FastAPI
    reads the decoded value from Starlette's cache (`Request._json`), so it never raises
    before the dependencies run. The refusal is the one FastAPI would have raised."""
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as e:
        request._json = _UNREAD
        request.scope[_REFUSAL] = RequestValidationError(
            [{"type": "json_invalid", "loc": ("body", e.pos), "msg": "JSON decode error",
              "input": {}, "ctx": {"error": e.msg}}], body=e.doc)
    except Exception:           # not text (UTF-8, -16 or -32), or nested past the stack
        request._json = _UNREAD
        request.scope[_REFUSAL] = HTTPException(status_code=400,
                                                detail="There was an error parsing the body")
    else:
        request._json = decoded


async def _parse_form_ahead(request: Request) -> None:
    """Parse a form or an upload FastAPI would parse itself, keeping its refusal for later,
    as `_decode_ahead` does: FastAPI is handed an empty form (Starlette's `Request._form`)
    in place of one it cannot parse, and the refusal is FastAPI's own."""
    try:
        await request.form()
    except Exception as exc:
        request._form = FormData()
        request.scope[_REFUSAL] = exc if isinstance(exc, StarletteHTTPException) else \
            HTTPException(status_code=400, detail="There was an error parsing the body")


def boundary_route() -> type:
    """The app's route class."""

    class BoundaryRoute(APIRoute):
        def __init__(self, path: str, endpoint: Callable, **kwargs):
            super().__init__(path, endpoint, **kwargs)
            _bound_integers(self)
            self.dependant.dependencies.append(
                get_dependant(path=self.path_format, call=self._boundary_check()))

        def _decodes_json(self) -> bool:
            return self.body_field is not None and not isinstance(
                self.body_field.field_info, params.Form)

        def get_route_handler(self):
            handler = super().get_route_handler()
            if self.body_field is None:
                return handler
            decodes_json = self._decodes_json()

            async def read_ahead(request: Request):
                if not decodes_json:
                    await _parse_form_ahead(request)
                    return await handler(request)
                try:
                    raw = await request.body()
                except Exception:
                    return await handler(request)     # FastAPI reads it, and answers
                if raw and is_json_media_type(request.headers.get("content-type")):
                    _decode_ahead(request, raw)
                return await handler(request)
            return read_ahead

        def _boundary_check(self) -> Callable:
            def checked(request: Request) -> None:
                refusal = request.scope.pop(_REFUSAL, None)
                if refusal is not None:
                    raise refusal
            return checked

    return BoundaryRoute

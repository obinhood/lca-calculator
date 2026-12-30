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
- TEXT THE DATABASE CANNOT STORE. A lone surrogate (JSON's '\\ud800') answered 500 from the
  routes that store or print it, and NUL failed PostgreSQL's statement. Refused wherever
  it arrives, in a query parameter's name or value, a path parameter, anywhere in a JSON
  body, key or value, or a form's field or a file's name: a 422 naming each place,
  through `crosswalk_chain.unstorable_problem`. Where a route refuses it itself, in words
  that say what the input may hold, it is left to (CHECKED_BY_THE_ROUTE), and so is NUL
  where the route's rule for the field refuses every control character
  (NUL_CHECKED_BY_THE_ROUTE).
- MALFORMED JSON BEFORE THE CREDENTIAL. FastAPI decodes a body it parses itself before any
  dependency runs, so a caller with no key got 422 where the credential decides 401 or 403,
  and an upload's multipart body without its boundary 400. The body is read ahead of
  FastAPI here, and its refusal raised only once the route's dependencies, the credential
  among them, have run: FastAPI's own 422 json_invalid, or its 400.
- A BODY ON A ROUTE THAT READS NONE. Dropped in silence: POST /calculate/run sent
  {"reporting_period_id": 1} computed an all-time run. Refused with 400, after the
  credential. A report GET that refuses one itself, naming the POST form that takes its
  narrative (main._refuse_get_body), is left to.
- A BODY THAT IS NOT JSON, to a route that decodes its own: POST /pact/footprints/import
  stored a footprint sent as text/plain, as a form or as XML. Refused with 422 by
  `refuse_unless_json`, which main._request_body, the helper those routes share, calls
  before anything decodes the body.

THE CREDENTIAL FIRST. Each refusal above is raised from a dependency appended after the
route's own, its credential among them, or by FastAPI's validation, which is raised once
every dependency has run. A route that checks its caller in its handler (the PACT host's
bearer token, an engagement's reader, registration's token) would have told a caller it
does not admit about its input instead: answered at a0c23bb with the 401, and at the
boundary's first form with 400 or 422. Its check is run before anything else here
(`credential_first`), so that caller gets the 401 whatever else the request holds. The
PACT host decodes its own body (CloudEvents, its own media type), which is checked like
any other once its token is.
"""
import copy
import email.message
import json
import types
import typing
from typing import Annotated, Callable, Optional

from annotated_types import Ge, Le
from fastapi import Depends, HTTPException, Request, params
from fastapi._compat import ModelField
from fastapi.dependencies.utils import get_dependant
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import TypeAdapter, ValidationError
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match, Mount

from .crosswalk_chain import named_text, unstorable, unstorable_problem

INT4 = (-(2 ** 31), 2 ** 31 - 1)      # PostgreSQL integer: every Integer column
INT8 = (-(2 ** 63), 2 ** 63 - 1)      # bigint: SQL LIMIT and OFFSET (and SQLite's INTEGER)
WINDOW = frozenset(("limit", "offset"))

# (method, path, parameter) resolved by services.tenant_ids.own, whose answer for an id
# past the column is the 404 another tenant's id gets, word for word
# (tests/test_tenant_ids_on_writes.py). A range refusal would tell them apart.
RESOLVED_AS_MISSING = frozenset({("POST", "/calculate/run", "reporting_period_id"),
                                 ("POST", "/removals", "reporting_period_id"),
                                 ("POST", "/removals", "entity_id"),
                                 ("POST", "/removals", "reverses_record_id"),
                                 ("POST", "/removals", "stands_for_record_id"),
                                 ("POST", "/removals/{removal_id}/void", "removal_id"),
                                 ("POST", "/credits/{credit_id}/void", "credit_id"),
                                 ("POST", "/activities/{activity_id}/void", "activity_id"),
                                 ("POST", "/credits/{credit_id}/retire", "credit_id"),
                                 ("POST", "/credits/{credit_id}/retire", "run_id"),
                                 ("POST", "/targets", "base_run_id")})

# (method, path, loc) at which the route refuses text the database cannot store itself, in
# its own words: every place within `loc` is left to it. The crosswalk routes, through the
# same rule, naming the hop or the row that holds it (bad_hops, bad_rows;
# tests/test_crosswalk_input_boundaries.py pins each answer); a PACT recipient's URLs, which
# must be printable ASCII (outbound_http.check_url_shape); and the token endpoint's form,
# the credential itself, whose client id the database cannot store names no client
# (pact_host.issue_token): the 401 any unknown one gets.
CHECKED_BY_THE_ROUTE = frozenset({
    ("POST", "/crosswalks", ("query",)), ("GET", "/crosswalks/resolve", ("query",)),
    ("POST", "/crosswalks/own", ("body",)),
    ("POST", "/crosswalks/own/{crosswalk_id}/retire", ("body",)),
    ("POST", "/crosswalks/own/{crosswalk_id}/mappings", ("body",)),
    ("POST", "/crosswalks/{crosswalk_id}/mappings", ("body",)),
    ("POST", "/crosswalks/chain", ("body",)), ("POST", "/activities/crosswalk_chain", ("body",)),
    ("PUT", "/pact/clients/{client_id}/recipient", ("body", "events_url")),
    ("PUT", "/pact/clients/{client_id}/recipient", ("body", "token_url")),
    ("POST", "/auth/token", ("body",))})

# (method, path, loc) at which the route refuses NUL itself, as one of the control
# characters its rule for the field refuses, in words that say what the field may hold
# (hourly_load_store.point_refusal, hourly_meter_corrections.valid_reason,
# hourly_certificate_register.identity_part). The first two let a lone surrogate through,
# so the boundary still refuses that there, as it does at all of them.
NUL_CHECKED_BY_THE_ROUTE = frozenset({
    ("POST", "/hourly/meters", ("query", "metering_point")),
    ("POST", "/hourly/certificates", ("query", "issuer")),
    ("POST", "/hourly/certificates", ("query", "certificate_ref")),
    ("POST", "/hourly/meters/{meter_id}/correct", ("body", "metering_point")),
    ("POST", "/hourly/meters/{meter_id}/correct", ("body", "reason")),
    ("POST", "/hourly/meters/{meter_id}/withdraw", ("body", "reason"))})

JSON_ONLY = "the body must be JSON, sent as Content-Type: application/json"
MAX_PLACES = 20                       # places one refusal names

_UNREAD = object()                    # what FastAPI is handed for JSON refused later
_REFUSAL = "lca.boundary.body_refusal"     # request.scope keys
_DECODED = "lca.boundary.body_json"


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


def refuse_unless_json(request: Request) -> None:
    """A 422 for a body sent under a media type that is not JSON, to a route that decodes
    its body itself. It acted on JSON sent as text/plain, a form or XML, where every route
    FastAPI decodes for refused it."""
    if not is_json_media_type(request.headers.get("content-type")):
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body",),
                                       "msg": JSON_ONLY}])


def body_framed(request: Request) -> bool:
    """Whether a body came, read from the message framing (RFC 9112 6.3: a Content-Length
    above zero, or any Transfer-Encoding), never from the body itself. A Content-Length
    that cannot be read is not 'no body'."""
    try:
        sized = int(request.headers.get("content-length") or 0) > 0
    except ValueError:
        sized = True
    return sized or "transfer-encoding" in request.headers


def _children(loc: tuple, value):
    """(loc, key, value) for each member of a JSON object or array, keys shown escaped."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield loc + (named_text(k) if isinstance(k, str) else k,), k, v
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield loc + (i,), None, v


def unstorable_places(value, root: tuple) -> list:
    """(loc, text, is_key) for each string of decoded JSON `value`, key or value, holding a
    character the database cannot store, in document order, at most MAX_PLACES. Walked
    without recursion: json decodes deeper than the stack a recursive walk would have."""
    found, stack = [], [iter([(root, None, value)])]
    while stack and len(found) < MAX_PLACES:
        entry = next(stack[-1], None)
        if entry is None:
            stack.pop()
            continue
        loc, key, v = entry
        if isinstance(key, str) and unstorable(key):
            found.append((loc, key, True))
        if isinstance(v, str):
            if unstorable(v):
                found.append((loc, v, False))
        elif isinstance(v, (dict, list)):
            stack.append(_children(loc, v))
    return found[:MAX_PLACES]


def _refuse_places(places: list) -> None:
    """The 422 naming every place, as a validation error names an input: the place is
    its `loc`, so the sentence says only what is wrong there."""
    raise RequestValidationError([
        {"type": "string_unstorable", "loc": loc,
         "msg": unstorable_problem(**{"the key" if is_key else "the text": text})}
        for loc, text, is_key in places])


def _url_places(request: Request) -> list:
    """Each query parameter name or value, and each path parameter, the database cannot
    store. A URL cannot carry a lone surrogate (%ED%A0%80 decodes to U+FFFD): it is NUL."""
    out = []
    for key, value in request.query_params.multi_items():
        if unstorable(key):
            out.append((("query", named_text(key)), key, True))
        elif unstorable(value):
            out.append((("query", named_text(key)), value, False))
    for key, value in request.path_params.items():
        if isinstance(value, str) and unstorable(value):
            out.append((("path", key), value, False))
    return out


def _form_places(request: Request) -> list:
    """Each form field's name or text value, and each uploaded file's name, the database
    cannot store, from the form the route parsed (Starlette's `Request._form`). A file's
    name is stored with what is read from it (an activity's source_file)."""
    form, out = request._form, []
    for key, value in (form.multi_items() if form is not None else ()):
        loc = ("body", named_text(key))
        if unstorable(key):
            out.append((loc, key, True))
        elif isinstance(value, str):
            if unstorable(value):
                out.append((loc, value, False))
        elif isinstance(getattr(value, "filename", None), str) and unstorable(value.filename):
            out.append((loc + ("filename",), value.filename, False))
    return out


def _within(loc: tuple, prefixes) -> bool:
    return any(loc[:len(p)] == p for p in prefixes)


def _not_left_to_route(places: list, whole, nul_only) -> list:
    """`places` but those the route refuses itself: each within a loc of `whole`, and
    each within a loc of `nul_only` whose text the database refuses only for NUL."""
    return [(loc, text, is_key) for loc, text, is_key in places
            if not _within(loc, whole) and not (_within(loc, nul_only) and not any(
                "\ud800" <= ch <= "\udfff" for ch in text))]


class Answered(Exception):
    """The answer a route's own credential check gives, in its own words, raised from the
    dependency `credential_first` runs ahead of the route: the response is returned as
    it is (main's exception handler)."""

    def __init__(self, response):
        super().__init__(response.status_code)
        self.response = response


_COLUMN_INT = TypeAdapter(Annotated[int, Ge(INT4[0]), Le(INT4[1])])


def column_int(raw) -> Optional[int]:
    """`raw`, a path or query parameter's text, read as an integer parameter held to its
    column reads it, or None where that is refused: what a credential check run before
    validation may look an id up by."""
    try:
        return _COLUMN_INT.validate_python(raw)
    except ValidationError:
        return None


def refuse_unread_body(request: Request, query_names: list) -> None:
    """400 for a body sent to a route that reads none: it would have been dropped."""
    where = f" Its inputs go in the query string: {', '.join(query_names)}." if query_names \
        else ""
    raise HTTPException(status_code=400, detail={
        "message": f"{request.method} {request.url.path} reads no request body, so what "
                   f"this one carries would be ignored. Send the request without one."
                   + where,
        "remedy": "send no request body", "body_keys": [], "query_parameters": query_names})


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
        request.scope[_DECODED] = decoded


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


def boundary_route(*, raw_body: Callable, form_body: Callable, refuses_own_body: Callable,
                   credential_first: Callable) -> type:
    """The app's route class. `raw_body` and `form_body` are the only dependencies through
    which a handler may read its body undecoded (main._request_body, main._request_form:
    tests/test_handlers_off_event_loop.py); `refuses_own_body` is the refusal a report GET
    makes itself (main._refuse_get_body), so a handler that calls it is left to.
    `credential_first(methods, path)` is the dependency that makes the check a route makes
    of its caller in its handler, or None (main._credential_in_handler): it runs before
    every other, so before any refusal here, and before FastAPI's validation is raised."""

    class BoundaryRoute(APIRoute):
        def __init__(self, path: str, endpoint: Callable, **kwargs):
            super().__init__(path, endpoint, **kwargs)
            _bound_integers(self)
            first = credential_first(self.methods, self.path_format)
            if first is not None:
                self.dependant.dependencies.insert(
                    0, get_dependant(path=self.path_format, call=first))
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
            def own(rules):
                return frozenset(loc for m, p, loc in rules
                                 if m in self.methods and p == self.path_format)
            whole, nul_only = own(CHECKED_BY_THE_ROUTE), own(NUL_CHECKED_BY_THE_ROUTE)
            body_left = ("body",) in whole
            calls = {d.call for d in _dependants(self.dependant)}
            raw = raw_body in calls
            form = form_body in calls or (bool(self.body_field) and not self._decodes_json())
            reads = self._decodes_json() or raw or form
            code = getattr(self.endpoint, "__code__", None)
            own_refusal = refuses_own_body.__name__ in getattr(code, "co_names", ())
            queries = sorted({f.alias for d in _dependants(self.dependant)
                              for f in d.query_params})

            def refuse(places: list) -> None:
                places = _not_left_to_route(places, whole, nul_only)[:MAX_PLACES]
                if places:
                    _refuse_places(places)

            def checked(request: Request) -> None:
                refuse(_url_places(request))
                if not reads:
                    if body_framed(request) and not own_refusal:
                        refuse_unread_body(request, queries)
                    return
                refusal = request.scope.pop(_REFUSAL, None)
                if refusal is not None:
                    raise refusal
                decoded = request.scope.pop(_DECODED, _UNREAD)
                if not body_left and decoded is not _UNREAD:
                    refuse(unstorable_places(decoded, ("body",)))
                if not body_left and form:
                    refuse(_form_places(request))

            if not raw or body_left:
                return checked

            def checked_raw(request: Request, body: bytes = Depends(raw_body)) -> None:
                if body:                  # its media type was refused unless JSON
                    try:
                        request.scope[_DECODED] = json.loads(body)
                    except Exception:
                        pass              # the handler answers a body it cannot decode
                checked(request)
            return checked_raw

    return BoundaryRoute


# --- the SPA mount -------------------------------------------------------------------------

class SpaMount(Mount):
    """The built frontend's catch-all at "/", answering only what is the SPA's to answer.

    Mounted plainly, StaticFiles took every request no API route matched in full: a method
    an API path does not offer was its 405 with no Allow header (RFC 9110 section 15.5.6
    requires one), on /3 without the methods PACT's NotImplemented names; and a GET on a
    POST-only path (/3/events) was its 404, as if nothing were there. Only the image, which
    builds the frontend, met it: the suite and dev run without one. It now takes GET and
    HEAD only, on no path an API route serves, and the router's own 405 answers the rest."""

    def matches(self, scope):
        if scope["type"] == "http" and (scope["method"] not in ("GET", "HEAD")
                                        or self._served_by_the_api(scope)):
            return Match.NONE, {}
        return super().matches(scope)

    def _served_by_the_api(self, scope) -> bool:
        """A route ahead of this mount matches the path, for another method: a route
        matching it in full has answered before the router asks this mount."""
        for route in scope["app"].router.routes:
            if route is self:
                return False
            if route.matches(scope)[0] is not Match.NONE:
                return True
        return False

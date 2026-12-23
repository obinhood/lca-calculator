"""Every input a route takes in its path, query string or JSON body is refused cleanly when
no column could hold it, on every operation the OpenAPI document lists.

Measured before: 2**63 in an integer parameter answered 500 'OverflowError: Python int
too large to convert to SQLite INTEGER' on 60 operations, list offsets and id path
parameters among them, and PostgreSQL's int4 columns answered 500 'integer out of range'
for a year or a day count of 2**31. A lone surrogate (JSON's '\\ud800') answered 500
UnicodeEncodeError from each route measured that stores or prints it, POST /users and the
SB 253 export's assurance provider among them, carried by the duplicate key that comes
last too; and NUL failed PostgreSQL's statement. Only the crosswalk routes refused such
text, through services.crosswalk_chain.unstorable.

Now one mechanism holds every route to one rule each: an integer parameter is held to its
column's range (PostgreSQL's integer, or bigint for LIMIT and OFFSET), a 422 naming it,
and text the database cannot store is a 422 naming where it is. A surrogate cannot arrive
in a URL (%ED%A0%80 decodes to U+FFFD), so in the path and the query string it is NUL.
PostgreSQL's half of each rule is in tests/test_request_boundary_postgres.py.
"""
import json
import pathlib
from types import UnionType
from typing import Annotated, Optional, Union, get_args, get_origin

import pytest
from fastapi import Query
from fastapi.dependencies.utils import get_dependant
from fastapi.routing import APIRoute

from app import main as main_mod
from app.database import Base, _make_engine
from app.services.report_inputs import DbInt
from tests.request_boundary_util import (
    CHECKED_BY_THE_ROUTE, INT4, INT8, NUL_CHECKED_BY_THE_ROUTE, RESOLVED_AS_MISSING, WINDOW,
    api, names_input, operations, pact_partner, refusal, request_created)
from tests.write_inputs_util import temporary_write

STORE = "which the database cannot store"
ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _make_engine(f"sqlite:///{tmp_path / 'boundary.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with api(engine, monkeypatch) as e:
        yield e
    engine.dispose()


def _ask(env, op, where, name, value, body=None, headers=None):
    """`op` with `value` as its input `name` in `where`, every credential, and `body`."""
    url = op.url(**{name: value}) if where == "path" else op.url()
    hdr = {**env.every(op), **(headers or {})}
    if body is not None:
        hdr["Content-Type"] = "application/json"
    return env.c.request(op.method, url, headers=hdr,
                         params={name: value} if where == "query" else None,
                         content=body)


def _raw(obj) -> bytes:
    """JSON as a client writes it: a lone surrogate as the '\\ud800' escape, in ASCII."""
    return json.dumps(obj).encode("ascii")


def _bound(op, name):
    return INT8 if name in WINDOW else INT4


def test_the_document_lists_every_route():
    """A walk over the document is a walk over every route."""
    listed = {(o.method, o.path) for o in operations()}
    served = {(m, r.path) for r in main_mod.app.routes if isinstance(r, APIRoute)
              for m in r.methods}
    assert listed == served and len(listed) > 150, (served ^ listed)


# --- integers -----------------------------------------------------------------------------

def test_every_integer_parameter_past_its_column_is_refused_naming_it(env):
    """One past each end of the column's range, on every integer path and query parameter
    of every operation: a 422 naming it, never a 500 and never a value taken."""
    failures, asked = [], 0
    for op in operations():
        for where in ("path", "query"):
            for name in op.params(where, "integer"):
                if (op.method, op.path, name) in RESOLVED_AS_MISSING:
                    continue
                lo, hi = _bound(op, name)
                for value in (hi + 1, lo - 1):
                    r = _ask(env, op, where, name, value)
                    asked += 1
                    if not names_input(r, op, name):
                        failures.append(f"{op.method} {op.path} [{where} {name}={value}]: "
                                        f"{r.status_code} {r.text[:120]}")
    assert asked > 300, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


_RANGE = {"less_than_equal", "greater_than_equal", "less_than", "greater_than"}


def _declared_ranges(op) -> dict:
    """{name: (lowest, highest)} each integer parameter may hold: its column's range met
    with what the route declares, read from the endpoint as written (a fresh dependant),
    not from the bounds the boundary put on the route's own."""
    out, stack = {}, [get_dependant(path=op.route.path_format, call=op.route.endpoint)]
    while stack:
        d = stack.pop()
        stack.extend(d.dependencies)
        for f in d.path_params + d.query_params:
            metas, ann = list(f.field_info.metadata), f.field_info.annotation
            while get_origin(ann) in (Annotated, Union, UnionType):
                args = get_args(ann)
                if get_origin(ann) is Annotated:
                    ann, metas = args[0], metas + list(args[1:])
                else:
                    ann = next(a for a in args if a is not type(None))
            lo, hi = _bound(op, f.alias)
            for m in metas:
                lo = max([lo] + [v for v in (getattr(m, "ge", None),) if v is not None]
                         + [v + 1 for v in (getattr(m, "gt", None),) if v is not None])
                hi = min([hi] + [v for v in (getattr(m, "le", None),) if v is not None]
                         + [v - 1 for v in (getattr(m, "lt", None),) if v is not None])
            out[f.alias] = (lo, hi)
    return out


def _range_refusal(r, op, name) -> bool:
    """The answer refuses `name` for a range, as validation refuses one: whatever range,
    so one narrower than the parameter may hold is caught, not only the column's own."""
    try:
        body = r.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    if op.pact_host:
        said = body.get("message", "")
        return said.startswith(f"{name}: Input should be ") and " than " in said
    return any(f.get("name") == name and f.get("type") in _RANGE
               for f in (body.get("error") or {}).get("fields") or [])


# A value the column holds that the route's own arithmetic cannot: 2**31 - 1 days before
# today is before year 1, and the preview's date subtraction overflows. A bound on
# retention_days is round 4's numeric-field stream (BND-08), not a column's range.
_ITS_OWN_ARITHMETIC_OVERFLOWS = {("POST", "/retention/preview", "retention_days")}


def test_the_widest_value_a_column_holds_is_still_answered(env):
    """The control: each end of what a parameter may hold is no refusal for range, and
    the widest offset is a page, empty, not an error."""
    failures = []
    for op in operations():
        declared = _declared_ranges(op)
        for where in ("path", "query"):
            for name in op.params(where, "integer"):
                lo, hi = declared.get(name, _bound(op, name))
                for value in (hi, lo):
                    r = _ask(env, op, where, name, value)
                    if (r.status_code == 500 and (op.method, op.path, name)
                            not in _ITS_OWN_ARITHMETIC_OVERFLOWS) or _range_refusal(
                                r, op, name):
                        failures.append(f"{op.method} {op.path} [{name}={value}]: "
                                        f"{r.status_code} {r.text[:120]}")
    assert failures == [], "\n".join(failures)
    for path, listed in (("/runs", "runs"), ("/activities", "items"),
                         ("/reporting_periods", "items")):
        r = env.c.get(path, headers=env.owner, params={"offset": INT8[1]})
        assert r.status_code == 200 and r.json()[listed] == [], (path, r.text[:200])


def test_every_integer_parameter_states_the_range_it_is_held_to():
    """The document says what the routes do: each integer parameter's minimum and maximum
    lie within its column's range."""
    failures = []
    for op in operations():
        for where in ("path", "query"):
            for name in op.params(where, "integer"):
                if (op.method, op.path, name) in RESOLVED_AS_MISSING:
                    continue
                s = op.schema(name)
                arms = [a for a in s.get("anyOf", [s]) if a.get("type") == "integer"]
                lo, hi = _bound(op, name)
                if not all(lo <= a.get("minimum", lo - 1) and a.get("maximum", hi + 1) <= hi
                           for a in arms):
                    failures.append(f"{op.method} {op.path} [{name}]: {s}")
    assert failures == [], "\n".join(failures)


def test_a_bound_a_parameter_declares_is_kept_and_a_wider_one_narrowed():
    """The column's range is met with what each parameter already declares, never put in
    its place: a declared le=15 still refuses 16 and a declared gt still holds, while
    DbInt's bigint range narrows to the integer column's."""
    from fastapi.testclient import TestClient

    def probe(a: int = Query(1, ge=1, le=15), b: Optional[DbInt] = None,
              c: Annotated[Optional[int], Query(le=99)] = None, d: int = Query(0, gt=-5)):
        return {"a": a, "b": b, "c": c, "d": d}

    with temporary_write("/__boundary_probe", probe):
        client = TestClient(main_mod.app)
        said = {}
        for name, value in (("a", 16), ("a", 15), ("b", INT4[1] + 1), ("b", INT4[1]),
                            ("b", INT4[0] - 1), ("c", 100), ("c", 99), ("d", -5), ("d", -4),
                            ("d", INT4[1] + 1)):
            r = client.post("/__boundary_probe", params={name: value})
            said[(name, value)] = r.status_code if r.status_code != 422 else [
                f["name"] for f in r.json()["error"]["fields"]]
    assert said == {("a", 16): ["a"], ("a", 15): 200, ("b", INT4[1] + 1): ["b"],
                    ("b", INT4[1]): 200, ("b", INT4[0] - 1): ["b"], ("c", 100): ["c"],
                    ("c", 99): 200, ("d", -5): ["d"], ("d", -4): 200,
                    ("d", INT4[1] + 1): ["d"]}, said


# --- text the database cannot store --------------------------------------------------------

def test_nul_in_any_query_parameter_is_refused_naming_it(env):
    """NUL arrives in a query string as %00. Refused on every operation's every text
    parameter; the routes that refuse it themselves (the crosswalk hop and registration
    checks) still do, with their own 400."""
    failures, asked = [], 0
    for op in operations():
        for name in op.params("query", "string"):
            r = _ask(env, op, "query", name, "a\x00b")
            asked += 1
            status, message, _ = refusal(r)
            if (op.method, op.path, ("query",)) in CHECKED_BY_THE_ROUTE or (
                    op.method, op.path, ("query", name)) in NUL_CHECKED_BY_THE_ROUTE:
                ok = 400 <= status < 500
            else:
                ok = names_input(r, op, name) and STORE in message and "U+0000" in message
            if not ok:
                failures.append(f"{op.method} {op.path} [{name}]: {status} {message[:120]}")
    assert asked > 150, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


def test_nul_in_a_path_parameter_or_an_undeclared_query_key_is_refused(env):
    failures = []
    for op in operations():
        for name in op.params("path", "string"):
            r = _ask(env, op, "path", name, "a%00b")        # a URL carries NUL encoded
            status, message, _ = refusal(r)
            if not (names_input(r, op, name) and STORE in message):
                failures.append(f"{op.method} {op.path} [{name}]: {status} {message[:120]}")
    assert failures == [], "\n".join(failures)
    # A report's export reads its inputs from the whole query string, declared or not.
    r = env.c.get("/export/secr", headers=env.owner, params={"note\x00": "x"})
    status, message, fields = refusal(r)
    assert status == 422 and STORE in message and fields == ["note\\x00"], r.text[:300]


def test_text_the_database_cannot_store_is_refused_anywhere_in_any_json_body(env):
    """A lone surrogate as a value, as a key, and NUL, on every operation that reads a JSON
    body: a 422 naming where it is, before the body's own model is read. A key is named
    escaped: a surrogate in an answer would make the answer itself unencodable."""
    failures, asked = [], 0
    probes = (({"note": "a\ud800b"}, "note", "U+D800"),
              ({"a\ud800": 1}, "a\\ud800", "U+D800"),
              ({"note": "a\x00b"}, "note", "U+0000"),
              ({"items": [{"x": 1}, {"note": "a\udfffb"}]}, "items.1.note", "U+DFFF"))
    for op in operations():
        if not op.json_body or op.pact_host:      # the PACT host's: a CloudEvents event,
            continue                              # asked below with a partner's token
        for body, named, char in probes:
            r = _ask(env, op, None, None, None, body=_raw(body))
            asked += 1
            status, message, fields = refusal(r)
            if (op.method, op.path, ("body",)) in CHECKED_BY_THE_ROUTE:
                ok = 400 <= status < 500
            else:
                ok = status == 422 and named in fields and char in message and STORE in message
            if not ok:
                failures.append(f"{op.method} {op.path} {body!r}: {status} {message[:100]}")
    assert asked > 100, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


USER = '{"email":"%s@acme.test","role":"member","name":%s}'


@pytest.mark.parametrize("body,named", [
    (USER % ("ann", '"\\ud800"'), "name"),
    ('{"email":"b\\ud800@acme.test","role":"member"}', "email"),
    # json keeps the LAST of two keys; the first was the one any check had read.
    ('{"email":"d@acme.test","role":"member","name":"Ann","name":"\\ud800"}', "name"),
])
def test_a_surrogate_in_a_new_user_is_refused_and_no_user_is_added(env, body, named):
    """Measured before: 500 UnicodeEncodeError, from POST /users."""
    before = env.c.get("/users", headers=env.owner).json()["items"]
    r = env.c.post("/users", headers={**env.owner, "Content-Type": "application/json"},
                   content=body.encode("ascii"))
    status, message, fields = refusal(r)
    assert (status, fields) == (422, [named]) and "U+D800" in message, r.text[:300]
    assert env.c.get("/users", headers=env.owner).json()["items"] == before
    # The control: the same request with the name written is a user.
    ok = env.c.post("/users", headers={**env.owner, "Content-Type": "application/json"},
                    content=(USER % ("ann", '"Ann"')).encode())
    assert ok.status_code == 200, ok.text[:300]


def test_a_surrogate_in_a_reports_narrative_is_refused(env):
    """Measured before: POST /export/sb253 answered 500 for an assurance provider holding
    one; the provider is printed in the filed CSV."""
    run = env.c.post("/calculate/run", headers=env.owner).json()["run"]["id"]
    for path in ("/export/sb253", "/reports/sb253", "/compliance/sb253"):
        r = env.c.post(path, headers={**env.owner, "Content-Type": "application/json"},
                       params={"run_id": run, "format": "csv"} if "export" in path
                       else {"run_id": run},
                       content=_raw({"assurance_provider": "Assure \ud800 LLP"}))
        status, message, fields = refusal(r)
        assert (status, fields) == (422, ["assurance_provider"]), (path, r.text[:300])


def _queued(env) -> int:
    from app.models import PactOutboundEvent
    with env.Session() as s:
        return s.query(PactOutboundEvent).count()


def test_text_the_database_cannot_store_in_a_pact_event_is_refused_and_nothing_queued(
        env, monkeypatch):
    """Measured before: POST /3/events answered a lone surrogate in the event's id with
    500 UnicodeEncodeError, from pact_outbound.accept_request_created, which stores it (and
    PostgreSQL NUL with 500). The PACT host's body was left to its handler, which never
    asked. Refused with the host's own 400 BadRequest naming where, after its token."""
    bearer, product = pact_partner(env, monkeypatch)
    h = {**bearer, "Content-Type": "application/cloudevents+json"}
    for event, named in ((request_created("a\ud800", product), "id"),
                         (request_created("a\x00b", product), "id"),
                         ({**request_created("Run/2", product),
                           "data": {"productId": [product, "urn:\udfff"]}}, "data.productId.1")):
        r = env.c.post("/3/events", headers=h, content=_raw(event))
        status, message, _ = refusal(r)
        assert status == 400 and r.json()["code"] == "BadRequest" and message.startswith(
            f"{named}: ") and STORE in message, r.text[:300]
    assert _queued(env) == 0
    # The control: the same request with an id written is answered, and queued once.
    ok = env.c.post("/3/events", headers=h, content=_raw(request_created("Run/1", product)))
    assert ok.status_code == 200 and _queued(env) == 1, ok.text[:300]


SAMPLE = (ROOT / "sample_data" / "sample_activities.csv").read_bytes()


def _upload(env, path, filename: bytes, content: bytes = SAMPLE):
    body = (b'--B\r\nContent-Disposition: form-data; name="file"; filename="' + filename
            + b'"\r\nContent-Type: text/csv\r\n\r\n' + content + b"\r\n--B--\r\n")
    return env.c.post(path, content=body, headers={
        **env.owner, "Content-Type": "multipart/form-data; boundary=B"})


def test_nul_in_an_uploads_file_name_is_refused_and_nothing_is_stored(env):
    """Measured before, on PostgreSQL: 500 ValueError from POST /activities/upload_csv,
    which stores the name as each row's source_file; the hourly and Green Button uploads
    store it too. Refused on every backend, naming the file's name, before it is read."""
    from app.models import ActivityRecord, HourlyLoad
    for path in ("/activities/upload_csv", "/hourly/loads", "/hourly/loads/green_button"):
        r = _upload(env, path, b"a\x00b.csv")
        status, message, fields = refusal(r)
        assert (status, fields) == (422, ["file.filename"]) and "U+0000" in message, \
            (path, r.text[:300])
    with env.Session() as s:
        assert (s.query(ActivityRecord).count(), s.query(HourlyLoad).count()) == (0, 0)
    # The control: the same upload under a name the database can store is read, every row
    # of the sample (8 lines: a header and 7 activities).
    ok = _upload(env, "/activities/upload_csv", b"ok.csv")
    assert ok.status_code == 200 and ok.json()["records_ingested"] == 7, ok.text[:300]


# --- the built frontend's mount ------------------------------------------------------------

def test_with_the_frontend_built_the_api_still_answers_its_own_methods(tmp_path):
    """The image builds the frontend, and the suite runs without it. Mounted as the app
    mounts it, a method an API path does not offer is the router's 405 naming the methods
    it does, a GET on a POST-only path is no 404, and the SPA is still served at /. CONTROL,
    the cause varied: StaticFiles mounted plainly answers the same requests itself."""
    from fastapi.staticfiles import StaticFiles
    from fastapi.testclient import TestClient
    from starlette.routing import Mount

    from app.services.request_boundary import SpaMount
    (tmp_path / "index.html").write_text("<!doctype html><title>the spa</title>")
    asked = (("DELETE", "/healthz"), ("POST", "/3/footprints"), ("GET", "/3/events"))
    said, routes = {}, main_mod.app.router.routes
    built = [r for r in routes if getattr(r, "name", None) == "frontend"]   # a build present
    for r in built:
        routes.remove(r)
    try:
        for kind in (SpaMount, Mount):
            mount = kind("/", app=StaticFiles(directory=tmp_path, html=True), name="frontend")
            routes.append(mount)
            try:
                client = TestClient(main_mod.app)
                said[kind] = {(m, p): client.request(m, p) for m, p in asked}
                index = client.get("/")
            finally:
                routes.remove(mount)
            assert index.status_code == 200 and "the spa" in index.text, (kind, index.text)
    finally:
        routes.extend(built)
    allow = {k: (r.status_code, set((r.headers.get("allow") or "").split(", ")) - {""})
             for k, r in said[SpaMount].items()}
    assert allow[("DELETE", "/healthz")][0] == 405 and "GET" in allow[("DELETE", "/healthz")][1]
    assert allow[("POST", "/3/footprints")][0] == 405 and "GET" in allow[("POST", "/3/footprints")][1]
    assert allow[("GET", "/3/events")] == (405, {"POST"}), allow
    assert {k: (r.status_code, r.headers.get("allow")) for k, r in said[Mount].items()} == {
        ("DELETE", "/healthz"): (405, None), ("POST", "/3/footprints"): (405, None),
        ("GET", "/3/events"): (404, None)}

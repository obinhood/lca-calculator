"""Every input a route takes in its path or query string is refused cleanly when no column
could hold it, on every operation the OpenAPI document lists.

Measured before: 2**63 in an integer parameter answered 500 'OverflowError: Python int
too large to convert to SQLite INTEGER' on 60 operations, list offsets and id path
parameters among them, and PostgreSQL's int4 columns answered 500 'integer out of range'
for a year or a day count of 2**31.

Now one mechanism holds every route to one rule: an integer parameter is held to its
column's range (PostgreSQL's integer, or bigint for LIMIT and OFFSET), a 422 naming it.
PostgreSQL's half is in tests/test_request_boundary_postgres.py.
"""
from typing import Annotated, Optional

import pytest
from fastapi import Query
from fastapi.routing import APIRoute

from app import main as main_mod
from app.database import Base, _make_engine
from app.services.report_inputs import DbInt
from tests.request_boundary_util import (
    INT4, INT8, RESOLVED_AS_MISSING, WINDOW, api, names_input, operations)
from tests.write_inputs_util import temporary_write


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
    hdr = {**env.every(), **(headers or {})}
    if body is not None:
        hdr["Content-Type"] = "application/json"
    return env.c.request(op.method, url, headers=hdr,
                         params={name: value} if where == "query" else None,
                         content=body)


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


def _range_refusal(r, op, name, lo, hi) -> bool:
    """The answer refuses `name` for the column's range itself: a validation message of
    its that names an end of the range (a handler's own sentence may echo the value)."""
    try:
        body = r.json()
    except ValueError:
        return False
    if op.pact_host:
        said = [body.get("message", "")] if isinstance(body, dict) else []
    else:
        said = [f.get("message", "") for f in (body.get("error") or {}).get("fields") or []
                if f.get("name") == name] if isinstance(body, dict) else []
    return any(str(hi) in m or str(lo) in m for m in said)


# A value the column holds that the route's own arithmetic cannot: 2**31 - 1 days before
# today is before year 1, and the preview's date subtraction overflows. A bound on
# retention_days is round 4's numeric-field stream (BND-08), not a column's range.
_ITS_OWN_ARITHMETIC_OVERFLOWS = {("POST", "/retention/preview", "retention_days")}


def test_the_widest_value_a_column_holds_is_still_answered(env):
    """The control: the edge of the range itself is no refusal for range, and the widest
    offset is a page, empty, not an error."""
    failures = []
    for op in operations():
        for where in ("path", "query"):
            for name in op.params(where, "integer"):
                lo, hi = _bound(op, name)
                for value in (hi, lo):
                    r = _ask(env, op, where, name, value)
                    if (r.status_code == 500 and (op.method, op.path, name)
                            not in _ITS_OWN_ARITHMETIC_OVERFLOWS) or _range_refusal(
                                r, op, name, lo, hi):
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

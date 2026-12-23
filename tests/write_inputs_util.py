"""Every input a write takes, read from the application itself, for a walk that must not
miss one (tests/test_tenant_ids_on_writes.py).

A name is written as the body nests it: `activity_id` at the top, `lines[].activity_id` in
each item of a list, `by_site{}.site_id` in each value of a map, `[].from_code` in each item
of a body that is itself a list. The OpenAPI document describes a write's path, query and
body inputs, and `documented_inputs` reads all of them, at any depth. A handler that takes
its body undecoded (`main._request_body` or `main._request_form`, the only ways a handler
may, tests/test_handlers_off_event_loop.py) can read what the document never describes, so
`unseen_bodies` names each write that does so without describing it: a walk must be given
a reason for each. A walk that read only the top level passed over an id nested one level
down, and over every undescribed body.
"""
import re
from contextlib import contextmanager

from fastapi.routing import APIRoute

from app import main as main_mod

_ID, _CAMEL_ID = re.compile(r"(^|_)ids?$"), re.compile(r"[a-z0-9]I[Dd]s?$")


def is_id(name):
    """Whether an input names a record by id: its last part is id(s), *_id(s) or *Id(s),
    in any case and with its words joined by _ or by -, as the document writes a header
    (`entity_id` is `entity-id`) and a query alias may be (`ENTITY_ID`)."""
    last = name.replace("[]", "").replace("{}", "").rsplit(".", 1)[-1]
    return bool(_ID.search(last.replace("-", "_").lower()) or _CAMEL_ID.search(last))


def _is_write(method, path):
    """A write, unless it is one of the POSTs that only read (main._READ_ONLY_POST_ROUTES,
    which tests/test_read_only_posts.py holds to writing nothing)."""
    return method in ("POST", "PUT", "PATCH", "DELETE") and not (
        method == "POST" and path in main_mod._READ_ONLY_POST_ROUTES)


def _names(s, prefix, root, schemas, seen=frozenset()):
    """Every property name in schema `s`, at any depth, written under `prefix`. A $ref is
    to the document's components, or to the `$defs` of a body documented inline
    (`main._documented_body`); one it cannot resolve is a KeyError, never a silence."""
    if not isinstance(s, dict) or s.get("$ref") in seen:
        return set()
    if "$ref" in s:
        table = root["$defs"] if s["$ref"].startswith("#/$defs/") else schemas
        return _names(table[s["$ref"].rsplit("/", 1)[-1]], prefix, root, schemas,
                      seen | {s["$ref"]})
    out = set()
    for sub in s.get("anyOf", []) + s.get("allOf", []) + s.get("oneOf", []):
        out |= _names(sub, prefix, root, schemas, seen)
    for name, sub in s.get("properties", {}).items():
        full = f"{prefix}.{name}" if prefix else name
        out |= {full} | _names(sub, full, root, schemas, seen)
    for sub in [s.get("items")] + s.get("prefixItems", []):
        out |= _names(sub, prefix + "[]", root, schemas, seen)
    return out | _names(s.get("additionalProperties"), prefix + "{}", root, schemas, seen)


def documented_inputs():
    """{(METHOD, path, name)} of every input the OpenAPI document gives a write: its path
    and query parameters, and every field of its body at any depth."""
    spec = main_mod.app.openapi()
    schemas = spec.get("components", {}).get("schemas", {})
    out = set()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if not _is_write(method.upper(), path):
                continue
            names = {p["name"] for p in op.get("parameters", [])}
            for content in op.get("requestBody", {}).get("content", {}).values():
                names |= _names(content.get("schema", {}), "", content.get("schema", {}),
                                schemas)
            out |= {(method.upper(), path, n) for n in names}
    return out


def _calls(dependant):
    for d in dependant.dependencies:
        yield d.call
        yield from _calls(d)


def unseen_bodies():
    """{(METHOD, path)} of every write that reads its body undecoded while the OpenAPI
    document describes no body for it, or that the document leaves out altogether."""
    paths = main_mod.app.openapi()["paths"]
    raw = {main_mod._request_body, main_mod._request_form}
    out = set()
    for r in main_mod.app.routes:
        for method in (r.methods if isinstance(r, APIRoute) else ()):
            op = paths.get(r.path, {}).get(method.lower())
            if _is_write(method, r.path) and (
                    op is None or (raw & set(_calls(r.dependant))
                                   and "requestBody" not in op)):
                out.add((method, r.path))
    return out


def body_names(value, prefix=""):
    """Every name in a request body as it is sent, written as documented_inputs writes
    them. A map's keys are the sender's own, so an input inside a map is not named here:
    a case for one must be written by hand."""
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            name = f"{prefix}.{k}" if prefix else k
            out += [name] + body_names(v, name)
    elif isinstance(value, list):
        for v in value:
            out += body_names(v, prefix + "[]")
    return list(dict.fromkeys(out))


def put(value, name, new):
    """`value`, a body as it is sent, with every input called `name` set to `new`."""
    head, _, rest = name.partition(".")
    key = head[:-2] if head.endswith("[]") else head
    inner = value[key] if key else value
    if head.endswith("[]"):
        inner = [put(v, rest, new) if rest else new for v in inner]
    else:
        inner = put(inner, rest, new) if rest else new
    return {**value, key: inner} if key else inner


def get(value, name):
    """The first input called `name` in `value`, a body as it is sent."""
    for part in name.split("."):
        value = value[part[:-2]] if part.endswith("[]") and part[:-2] else value
        value = value[0] if part.endswith("[]") else value[part]
    return value


@contextmanager
def temporary_write(path, endpoint, **extra):
    """The app with `endpoint` added as a POST at `path`, its OpenAPI document built anew
    with it and again without it."""
    app = main_mod.app
    app.add_api_route(path, endpoint, methods=["POST"], **extra)
    route, app.openapi_schema = app.router.routes[-1], None
    try:
        yield
    finally:
        app.router.routes.remove(route)
        app.openapi_schema = None

"""What a request body is, decided at the boundary for every operation the OpenAPI document
lists: whether the route reads one, whether the caller may send it, and whether it is JSON.

Measured before:
- Malformed JSON answered 422 before the credential on every route whose body FastAPI
  parses itself, where no key, a bad key or a read-only token on a write should decide
  401 or 403, and a malformed upload 400. Only the routes that take their body undecoded
  (`main._narrative_body`) checked the credential first.
"""
import pytest

from app.database import Base, _make_engine
from tests.request_boundary_util import api, operations

MALFORMED = b'{"x": '
NOT_TEXT = b'{"x": "\xff"}'          # not UTF-8: no text to decode


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _make_engine(f"sqlite:///{tmp_path / 'bodies.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with api(engine, monkeypatch) as e:
        yield e
    engine.dispose()


def _send(env, op, headers, content, ctype="application/json", **kw):
    return env.c.request(op.method, op.url(), headers={**headers, "Content-Type": ctype},
                         content=content, **kw)


# --- BND-12: the credential, then the body --------------------------------------------------

def test_malformed_json_from_a_caller_who_may_not_call_is_401_or_403(env):
    """No key and a bad key are 401, and a read-only token on a write is 403, whatever the
    body holds: on every operation that reads a JSON body and checks its caller in a
    dependency (the PACT host checks its bearer token in its handler, first)."""
    failures, asked = [], 0
    for op in operations():
        if not op.json_body or op.credential not in ("tenant", "admin"):
            continue
        bad = {"X-API-Key": "not-a-key"} if op.credential == "tenant" else {
            "X-Admin-Key": "not-the-admin-key"}
        cases = [("no credential", {}, 401), ("a bad credential", bad, 401)]
        if op.credential == "tenant" and op.writes:
            cases.append(("a read-only token", env.reader, 403))
        for label, headers, want in cases:
            for content in (MALFORMED, NOT_TEXT, b"[" * 2000):
                r = _send(env, op, headers, content)
                asked += 1
                if r.status_code != want:
                    failures.append(f"{op.method} {op.path} [{label}, {content[:8]!r}]: "
                                    f"{r.status_code} {r.text[:100]}")
    assert asked > 150, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


def test_malformed_json_from_a_caller_who_may_call_is_still_refused(env):
    """The control: the refusal moved after the credential, and is the one it was: 422
    json_invalid at the byte it failed on, or 400 for a body that is not text."""
    failures = []
    for op in operations():
        if not op.json_body or op.credential not in ("tenant", "admin") or op.raw_body:
            continue
        r = _send(env, op, env.every(), MALFORMED)
        fields = (r.json().get("error") or {}).get("fields") or []
        if r.status_code != 422 or [f["type"] for f in fields] != ["json_invalid"]:
            failures.append(f"{op.method} {op.path}: {r.status_code} {r.text[:120]}")
        r = _send(env, op, env.every(), NOT_TEXT)
        if r.status_code != 400 or "error parsing the body" not in r.text:
            failures.append(f"{op.method} {op.path} [not text]: {r.status_code} {r.text[:120]}")
    assert failures == [], "\n".join(failures)


def test_a_malformed_upload_from_a_caller_who_may_not_call_is_401_or_403(env):
    """The same order for a form or an upload, which FastAPI parses itself too. Measured
    before: a multipart body without its boundary answered 400 'Missing boundary in
    multipart.' to no key, a bad key and a read-only token alike, on each upload route."""
    failures, asked = [], 0
    for op in operations():
        if not op.form_body:
            continue
        cases = [("no credential", {}, 401), ("a bad credential", {"X-API-Key": "nope"}, 401)]
        if op.writes:
            cases.append(("a read-only token", env.reader, 403))
        cases.append(("the owner", env.owner, 400))      # the control: refused, after
        for label, headers, want in cases:
            r = _send(env, op, headers, b"x", ctype="multipart/form-data")
            asked += 1
            if r.status_code != want or (want == 400 and "boundary" not in r.text):
                failures.append(f"{op.method} {op.path} [{label}]: {r.status_code} "
                                f"{r.text[:100]}")
    assert asked >= 12, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


def test_a_well_formed_body_is_still_read(env):
    """The control for reading the body ahead of the handler: it is the body the route
    validates and acts on, once."""
    r = env.c.post("/users", headers=env.owner,
                   json={"email": "ann@acme.test", "role": "member", "name": "Ann"})
    assert r.status_code == 200 and r.json()["name"] == "Ann", r.text[:300]

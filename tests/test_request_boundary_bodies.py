"""What a request body is, decided at the boundary for every operation the OpenAPI document
lists: whether the route reads one, whether the caller may send it, and whether it is JSON.

Measured before:
- Malformed JSON answered 422 before the credential on every route whose body FastAPI
  parses itself, where no key, a bad key or a read-only token on a write should decide
  401 or 403, and a malformed upload 400. Only the routes that take their body undecoded
  (`main._narrative_body`) checked the credential first.
- A body sent to a route that reads none was dropped: POST /calculate/run with
  {"reporting_period_id": 1} computed and stored an all-time run, and GET /reports/secr
  answered 200, while GET /export/{key} and three report GETs refused one.
- The routes that take their body undecoded acted on JSON sent as text/plain, as a form
  or as XML: POST /pact/footprints/import stored a footprint so sent.
"""
import json

import pytest

from app.database import Base, _make_engine
from app.models import CalculationRun, ProductFootprint
from tests.request_boundary_util import REFUSE_THEIR_OWN_BODY, api, operations, refusal
from tests.test_read_only_posts import _requests

MALFORMED = b'{"x": '
NOT_TEXT = b'{"x": "\xff"}'          # not UTF-8: no text to decode
NOT_JSON = ("text/plain", "application/x-www-form-urlencoded", "application/xml")
JSON_ONLY = "the body must be JSON, sent as Content-Type: application/json"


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


def _pact_doc():
    return _requests(1, 2)["/pact/validate"][1]["json"]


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
        r = _send(env, op, env.every(op), MALFORMED)
        fields = (r.json().get("error") or {}).get("fields") or []
        if r.status_code != 422 or [f["type"] for f in fields] != ["json_invalid"]:
            failures.append(f"{op.method} {op.path}: {r.status_code} {r.text[:120]}")
        r = _send(env, op, env.every(op), NOT_TEXT)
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


# --- BND-14: a body sent to a route that reads none -----------------------------------------

def test_a_body_on_a_route_that_reads_none_is_refused_not_dropped(env):
    """Every operation that reads no body refuses one, before it acts, once the caller
    has been checked: 400 saying the route reads none. The four report GETs refuse it
    themselves, naming the POST form that takes their narrative."""
    failures, asked = [], 0
    for op in operations():
        if op.reads_body:
            continue
        asked += 1
        r = _send(env, op, env.every(op), json.dumps({"probe": 1}).encode())
        status, message, _ = refusal(r)
        own = op.method == "GET" and op.path in REFUSE_THEIR_OWN_BODY
        if status != 400 or ("reads no request body" not in message and not own):
            failures.append(f"{op.method} {op.path}: {status} {message[:120]}")
        if op.credential in ("tenant", "admin"):
            r = _send(env, op, {}, json.dumps({"probe": 1}).encode())
            if r.status_code != 401:
                failures.append(f"{op.method} {op.path} [no credential]: {r.status_code}")
    assert asked > 120, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


def _runs(env):
    with env.Session() as s:
        return [(r.id, r.reporting_period_id) for r in s.query(CalculationRun)]


@pytest.mark.parametrize("framing", ["content-length", "chunked"])
def test_a_run_sent_its_period_in_a_body_is_refused_and_computes_nothing(env, framing):
    """Measured before: 200, and an all-time run stored with reporting_period_id None."""
    p = env.c.post("/reporting_periods", headers=env.owner,
                   params={"label": "FY25", "start_date": "2025-01-01",
                           "end_date": "2025-12-31"}).json()["id"]
    raw = json.dumps({"reporting_period_id": p}).encode()
    r = env.c.post("/calculate/run", headers={**env.owner, "Content-Type": "application/json"},
                   content=raw if framing == "content-length" else iter([raw]))
    status, message, _ = refusal(r)
    assert status == 400 and message.startswith("POST /calculate/run reads no request body"), \
        r.text[:300]
    assert "reporting_period_id" in message, message      # where its inputs go instead
    assert _runs(env) == []
    # The control: the same value in the query string scopes the run.
    ok = env.c.post("/calculate/run", headers=env.owner, params={"reporting_period_id": p})
    assert ok.status_code == 200 and _runs(env) == [(ok.json()["run"]["id"], p)], ok.text[:300]


def test_an_empty_body_is_no_body(env):
    for method, path in (("POST", "/calculate/run"), ("GET", "/runs"), ("GET", "/reports/secr")):
        r = env.c.request(method, path, headers={**env.owner, "Content-Length": "0"},
                          content=b"")
        assert r.status_code == 200, (method, path, r.text[:200])


def test_a_report_get_sent_a_body_is_refused(env):
    """Measured before: GET /reports/secr with a JSON body answered 200."""
    r = env.c.request("GET", "/reports/secr", headers={**env.owner,
                      "Content-Type": "application/json"}, content=b'{"run_id": 1}')
    status, message, _ = refusal(r)
    assert status == 400 and message.startswith("GET /reports/secr reads no request body"), \
        r.text[:300]
    assert r.json()["error"]["context"]["remedy"] == "send no request body"


# --- BND-15: a body that must be JSON is sent as JSON ---------------------------------------

def test_every_route_taking_its_body_undecoded_refuses_one_that_is_not_json(env):
    """Each route that decodes its own body (main._request_body) answers a body sent under
    another media type as /crosswalks/own already did, before decoding it. The PACT host
    keeps its own: CloudEvents, after its bearer token."""
    failures, asked = [], 0
    for op in operations():
        if not op.raw_body or op.pact_host:
            continue
        for ctype in NOT_JSON:
            asked += 1
            r = _send(env, op, env.every(op), b'{"probe": 1}', ctype=ctype)
            status, message, _ = refusal(r)
            if status != 422 or JSON_ONLY not in message:
                failures.append(f"{op.method} {op.path} [{ctype}]: {status} {message[:120]}")
    assert asked >= 27, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


def _footprints(env):
    with env.Session() as s:
        return s.query(ProductFootprint).count()


@pytest.mark.parametrize("ctype", NOT_JSON)
def test_a_footprint_sent_as_another_media_type_is_refused_and_not_stored(env, ctype):
    """Measured before: 200, and the footprint stored."""
    doc = json.dumps(_pact_doc()).encode()
    r = env.c.post("/pact/footprints/import", headers={**env.owner, "Content-Type": ctype},
                   content=doc)
    status, message, _ = refusal(r)
    assert status == 422 and JSON_ONLY in message, r.text[:300]
    assert _footprints(env) == 0
    # The control: the same document as JSON is stored, with or without a charset.
    for sent in ("application/json", "application/json; charset=utf-8"):
        ok = env.c.post("/pact/footprints/import", headers={**env.owner, "Content-Type": sent},
                        content=doc)
        assert ok.status_code == 200, (sent, ok.text[:300])
    assert _footprints(env) == 1


def test_the_pact_host_checks_its_token_before_its_media_type(env):
    """The control for leaving the PACT host's media type to it: no token is still the 401
    it was, whatever the media type."""
    r = env.c.post("/3/events", headers={"Content-Type": "text/plain"}, content=b"{}")
    assert r.status_code == 401, r.text[:200]

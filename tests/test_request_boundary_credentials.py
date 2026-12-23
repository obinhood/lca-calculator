"""A route that checks its caller in its own handler decides the credential first, before
anything else about the request, as every route whose credential is a dependency does.

Measured at c9f4f5c, the boundary's first form: its refusals ran before such a handler,
so a caller with no credential or a bad one was told about its input instead of 401.
GET /assurance/engagements/1 with a JSON body answered 400, with ?q=NUL 422, and its
lineage with offset=2**63 422; GET /3/footprints with a body or offset=2**63 answered
400, GET /3/footprints/a%00b 400 and POST /3/events?x=NUL 400; with REGISTRATION_TOKEN set,
POST /organisations with NUL in its name answered 422 and with a body 400. At a0c23bb
each was the 401. FastAPI's own validation ran before such a handler at both, so a caller
with no credential heard 400 for /3/footprints?limit=abc and 422 for
/assurance/engagements/abc and for a registration that named no organisation.
"""
import json

import pytest

from app.database import Base, _make_engine
from tests.request_boundary_util import INT4, INT8, WINDOW, api, operations, pact_partner, \
    refusal, request_created

# Routes that take no credential at all.
PUBLIC = {("GET", "/healthz"), ("GET", "/applicability/vocabulary"), ("GET", "/sectors"),
          ("GET", "/.well-known/openid-configuration"), ("GET", "/frameworks"),
          ("GET", "/frameworks/{key}")}
# The token endpoint's request is itself the credential it is asked to accept.
IS_THE_CREDENTIAL = {("POST", "/auth/token")}
# Routes that check their caller in the handler, each with a credential that admits no one.
OWN_CHECK = {
    ("GET", "/assurance/engagements/{engagement_id}"):
        {"X-API-Key": "not-a-key", "X-Assurance-Token": "not-a-token"},
    ("GET", "/assurance/engagements/{engagement_id}/lineage"):
        {"X-API-Key": "not-a-key", "X-Assurance-Token": "not-a-token"},
    ("GET", "/3/footprints"): {"Authorization": "Bearer not-a-token"},
    ("GET", "/3/footprints/{footprint_id}"): {"Authorization": "Bearer not-a-token"},
    ("POST", "/3/events"): {"Authorization": "Bearer not-a-token"},
    ("POST", "/organisations"): {"X-Registration-Token": "not-the-token"},
}
# What each handler answered a caller it did not admit, at a0c23bb: (no credential, the
# one above). The PACT host's is the spec's Error object, {code, message}.
_READER = "valid X-API-Key (owner) or X-Assurance-Token required"
_REGISTRAR = "registration requires a valid X-Registration-Token"
WORDS = {"/assurance": (_READER, _READER), "/organisations": (_REGISTRAR, _REGISTRAR),
         "/3/": ({"code": "BadRequest", "message": "a Bearer token is required"},
                 {"code": "BadRequest", "message": "invalid access token"})}
REGISTRATION = "boundary-registration-token"
J = {"Content-Type": "application/json"}


def _words(op, r, who: int):
    """The answer's words, and the ones the route's handler gave this caller."""
    want = next(w for prefix, w in WORDS.items() if op.path.startswith(prefix))[who]
    return (r.json() if op.pact_host else r.json().get("detail")), want


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = _make_engine(f"sqlite:///{tmp_path / 'credentials.db'}",
                          connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with api(engine, monkeypatch) as e:
        run = e.c.post("/calculate/run", headers=e.owner).json()["run"]["id"]
        e.eng = e.c.post("/assurance/engagements", headers=e.owner, params={
            "run_id": run, "standard": "ISAE_3410", "level": "limited"}).json()["id"]
        e.assuror = {"X-Assurance-Token": e.c.post(
            f"/assurance/engagements/{e.eng}/grant_access",
            headers=e.owner).json()["assurance_token"]}
        monkeypatch.setenv("REGISTRATION_TOKEN", REGISTRATION)
        yield e
    engine.dispose()


def test_every_route_without_a_credential_dependency_is_known():
    """A route added tomorrow that checks its caller in its handler is not left out."""
    found = {(o.method, o.path) for o in operations() if o.credential in (None, "handler")}
    assert found == PUBLIC | IS_THE_CREDENTIAL | set(OWN_CHECK), sorted(
        found ^ (PUBLIC | IS_THE_CREDENTIAL | set(OWN_CHECK)))


def _defects(op, env):
    """(label, url, params, content) for each thing the boundary or FastAPI refuses."""
    out = [("NUL in the query", op.url(), {"q": "a\x00b"}, None),
           ("a body", op.url(), {"name": "Beta"} if op.path == "/organisations" else None,
            b'{"probe": 1}')]
    if op.method == "POST" and op.path == "/3/events":
        out[1] = ("NUL in the event", op.url(), None,
                  json.dumps(request_created("a\x00b", "urn:x")).encode())
    for where in ("path", "query"):
        for name in op.params(where, "integer"):
            hi = (INT8 if name in WINDOW else INT4)[1]
            for value in (hi + 1, "abc"):
                out.append((f"{name}={value}", op.url(**{name: value}) if where == "path"
                            else op.url(), {name: value} if where == "query" else None, None))
    for name in op.params("path", "string"):
        out.append((f"NUL in {name}", op.url(**{name: "a%00b"}), None, None))
    if op.path == "/organisations":
        out += [("NUL in the name", op.url(), {"name": "a\x00b"}, None),
                ("no name", op.url(), None, None)]
    return out


def test_a_caller_no_credential_admits_is_the_401_whatever_else_the_request_holds(env):
    """No credential and one that admits no one: the 401 its handler gave the same caller
    at a0c23bb, word for word, whatever else is wrong with the request."""
    failures, asked = [], 0
    for op in operations():
        bad = OWN_CHECK.get((op.method, op.path))
        if bad is None:
            continue
        for who, (label_who, headers) in enumerate((("no credential", {}), ("a bad one", bad))):
            clean = env.c.request(op.method, op.url(), headers=headers,
                                  params={"name": "Beta"} if op.path == "/organisations"
                                  else None)
            said, want = _words(op, clean, who)
            assert (clean.status_code, said) == (401, want), (op.path, label_who, clean.text)
            for label, url, params, content in _defects(op, env):
                r = env.c.request(op.method, url, params=params, content=content,
                                  headers={**headers, **(J if content else {})})
                asked += 1
                if (r.status_code, r.json()) != (401, clean.json()):
                    failures.append(f"{op.method} {op.path} [{label_who}, {label}]: "
                                    f"{r.status_code} {r.text[:110]}")
    assert asked >= 54, asked
    assert failures == [], f"{len(failures)} of {asked}:\n" + "\n".join(failures)


def test_a_caller_the_credential_admits_still_hears_what_is_wrong_with_its_request(
        env, monkeypatch):
    """The control: deciding the credential first decides nothing else. Each refusal is
    the one the same request gets with a dependency-checked credential."""
    eng = f"/assurance/engagements/{env.eng}"
    bearer, product = pact_partner(env, monkeypatch)
    said = {
        "owner, NUL": env.c.get(eng, headers=env.owner, params={"q": "a\x00b"}),
        "assuror, NUL": env.c.get(eng, headers=env.assuror, params={"q": "a\x00b"}),
        "assuror, a body": env.c.request("GET", f"{eng}/lineage", content=b"{}",
                                         headers={**env.assuror, **J}),
        "owner, id past int4": env.c.get(f"/assurance/engagements/{INT4[1] + 1}",
                                         headers=env.owner),
        "partner, offset past int8": env.c.get("/3/footprints", headers=bearer,
                                               params={"offset": INT8[1] + 1}),
        "partner, NUL in the id": env.c.get("/3/footprints/a%00b", headers=bearer),
        "registrar, NUL": env.c.post("/organisations", params={"name": "a\x00b"},
                                     headers={"X-Registration-Token": REGISTRATION}),
    }
    got = {k: refusal(r)[0] for k, r in said.items()}
    assert got == {"owner, NUL": 422, "assuror, NUL": 422, "assuror, a body": 400,
                   "owner, id past int4": 422, "partner, offset past int8": 400,
                   "partner, NUL in the id": 400, "registrar, NUL": 422}, \
        {k: r.text[:120] for k, r in said.items()}
    # An assuror's token admits only its engagement, so an id no engagement can have is
    # the assuror's 401, as any engagement but its own is.
    other = env.c.get(f"/assurance/engagements/{INT4[1] + 1}", headers=env.assuror)
    assert other.status_code == 401, other.text[:200]
    # And each admitted caller is still answered.
    assert env.c.get(eng, headers=env.assuror).status_code == 200
    assert env.c.get("/3/footprints", headers=bearer).status_code == 200
    ok = env.c.post("/organisations", params={"name": "Beta"},
                    headers={"X-Registration-Token": REGISTRATION})
    assert ok.status_code == 200, ok.text[:200]
    assert env.c.post("/3/events", headers={**bearer, "Content-Type":
                      "application/cloudevents+json"}, content=json.dumps(
                          request_created("Run/1", product))).status_code == 200

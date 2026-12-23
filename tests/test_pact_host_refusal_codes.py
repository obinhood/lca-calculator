"""A /3 refusal no route handler answered carries the PACT error object (pact-numbers-10).

`_is_pact_path` says the /3 routes serve the spec's {code, message}, a code from the
closed enum of section 4.13.1, "which a conformance runner parses". Two refusals bypassed
it. A method a /3 path does not offer answered 405 with code InternalError, the code for
a server's own failure. And the rate limiter, which answers before any route, sent /3 the
platform's {detail, error} body. Now the 405 is NotImplemented: section 5.4 asks for "an
appropriate HTTP status code" AND the Error object, v3 pairs no code with a status, and
v2.3.3 section 8.9, which did, defined NotImplemented as functionality "not implemented".
The limiter's 429 on /3 is BadRequest, its Retry-After kept. A non-/3 path keeps the
platform body (the control: what varies is the path).
"""
import pytest

from app import ratelimit
from app.services.pact_host import ERROR_CODES
from tests.test_demo_seed import migrated_db, shared  # noqa: F401  (fixtures)

PACT_ID = "00000001-da16-4dc1-9185-11d97476c254"


@pytest.mark.parametrize("method,path", [
    ("POST", "/3/footprints"), ("PATCH", "/3/footprints"),
    ("DELETE", f"/3/footprints/{PACT_ID}"), ("PUT", "/3/footprints/abc"),
    ("GET", "/3/events"),
])
def test_a_method_a_pact_path_does_not_offer_is_not_implemented(shared, method, path):
    client, _ = shared
    r = client.request(method, path)
    assert r.status_code == 405, r.text
    assert set(r.json()) == {"code", "message"}, r.json()
    assert r.json()["code"] == "NotImplemented", r.json()
    assert r.json()["code"] in ERROR_CODES
    assert r.headers.get("allow"), r.headers                   # the methods it does offer


@pytest.mark.parametrize("method,path", [("GET", "/3/footprints"),
                                         ("POST", "/3/events"),
                                         ("GET", f"/3/footprints/{PACT_ID}")])
def test_the_rate_limiters_refusal_on_a_pact_path_is_the_pact_error(shared, method, path):
    client, _ = shared
    ratelimit.configure(2)
    try:
        for _ in range(2):
            assert client.request(method, path).status_code != 429
        limited = client.request(method, path)
    finally:
        ratelimit.configure(0)
    assert limited.status_code == 429, limited.text
    assert set(limited.json()) == {"code", "message"}, limited.json()
    assert limited.json()["code"] == "BadRequest"
    assert "rate limit" in limited.json()["message"]
    assert int(limited.headers["retry-after"]) >= 1


def test_the_rate_limiters_refusal_elsewhere_keeps_the_platform_body(shared):
    client, _ = shared
    ratelimit.configure(1)
    try:
        assert client.get("/healthz").status_code == 200
        limited = client.get("/healthz")
    finally:
        ratelimit.configure(0)
    assert limited.status_code == 429
    assert set(limited.json()) == {"detail", "error"}, limited.json()
    assert limited.json()["error"]["code"] == "rate_limited"
    assert int(limited.headers["retry-after"]) >= 1


def test_a_failure_no_handler_caught_on_a_pact_path_is_the_pact_error(shared, monkeypatch):
    """A 500 is a /3 refusal too. One raised where no handler catches it was Starlette's
    plain-text body; the control is the same fault on a platform path, which keeps it."""
    from app.services import pact, pact_host
    client, _ = shared

    def fault(*args, **kwargs):
        raise RuntimeError("a fault no handler catches")
    monkeypatch.setattr(pact_host, "resolve_token", fault)
    monkeypatch.setattr(pact, "validate", fault)
    r = client.get("/3/footprints", headers={"Authorization": "Bearer t"})
    assert r.status_code == 500, r.text
    assert r.headers["content-type"] == "application/json", r.text
    assert r.json() == {"code": "InternalError", "message": "internal error"}, r.text
    assert r.headers["x-request-id"]                    # still tied to its log line
    made = client.post("/organisations", params={"name": "Org"}).json()
    elsewhere = client.post("/pact/validate", headers={"X-API-Key": made["api_key"]},
                            json={"a": 1})
    assert (elsewhere.status_code, elsewhere.text) == (500, "Internal Server Error")

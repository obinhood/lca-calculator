"""POST /tokens takes the token's label in the request BODY, never in the URL.

A token's label says what the credential is for, and usually whom: "Jane Roe (Acme
Assurance LLP) - FY25 audit". A user-less token is issued to a firm rather than a seat
(an assuror, a consultancy), so its label names a counterparty, which is exactly why
`partner_name` and `assuror_name` were moved out of the query string. The production
access log records the request line verbatim, failed requests included, with no
deletion path (`schemas.py`, "Narrative request bodies").

Reproduced on main: `POST /tokens?label=Jane Roe (Acme Assurance LLP) - FY25 audit` was
minted (200), and the body form was refused (422 "label: Field required"), so the URL
was the only way to name a credential. Codes and ids (`scopes`, `user_id`,
`expires_in_days`) stay in the query string.
"""
import pytest
from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app.models import ApiToken, Organisation

H = "X-API-Key"
ORG_KEY = {H: "orgkey"}
LABEL = "Jane Roe (Acme Assurance LLP) - FY25 audit"


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    db = Session()
    db.add(Organisation(name="Acme", api_key_hash=main_mod._hash_key("orgkey")))
    db.commit()
    try:
        yield TestClient(main_mod.app), db
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _labels(db):
    db.expire_all()
    return [t.label for t in db.query(ApiToken).all()]


def test_a_label_in_the_url_is_refused_and_nothing_is_minted(env):
    """Refused, not ignored: ignoring it would mint a credential with its label dropped,
    reported as a success."""
    client, db = env
    r = client.post("/tokens", headers=ORG_KEY, params={"label": LABEL, "scopes": "read"})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["context"]["moved_parameters"] == ["label"]
    assert "api_key" not in r.text
    assert _labels(db) == []


def test_the_label_travels_in_the_body(env):
    client, db = env
    r = client.post("/tokens", headers=ORG_KEY, params={"scopes": "read"},
                    json={"label": LABEL})
    assert r.status_code == 200, r.text
    assert r.json()["label"] == LABEL
    assert _labels(db) == [LABEL]
    listed = client.get("/tokens", headers=ORG_KEY).json()["items"]
    assert [i["label"] for i in listed] == [LABEL]
    # and the credential works
    assert client.get("/me", headers={H: r.json()["api_key"]}).status_code == 200


def test_a_label_is_still_required_and_still_at_most_200_characters(env):
    """The rules the query parameter had, kept in the body: a missing body says what to
    send, and the length limit is the same."""
    client, db = env
    missing = client.post("/tokens", headers=ORG_KEY, params={"scopes": "read"})
    assert missing.status_code == 422, missing.text
    assert "label" in missing.json()["detail"]
    too_long = client.post("/tokens", headers=ORG_KEY, params={"scopes": "read"},
                           json={"label": "x" * 201})
    assert too_long.status_code == 422, too_long.text
    assert "200" in too_long.json()["detail"], too_long.text
    misspelt = client.post("/tokens", headers=ORG_KEY, params={"scopes": "read"},
                           json={"label": "ok", "lable": "typo"})
    assert misspelt.status_code == 422, misspelt.text
    assert _labels(db) == []


def test_the_label_is_not_a_query_parameter_of_post_tokens():
    """Asserted on the ROUTE's declared parameters, as for a person's email on POST
    /users: a handler that still accepted the query form would fail here even if it also
    accepted a body. Read by the name each parameter has in the URL, its alias, and over
    every dependency of the route: `label_q = Query(None, alias="label")` in the handler,
    or a `label` query parameter of a dependency, reads `?label=` too, and a check of the
    handler's own Python names passed both."""
    route = next(r for r in main_mod.app.routes
                 if isinstance(r, APIRoute) and r.path == "/tokens" and "POST" in r.methods)
    query_names = {p.alias for p in get_flat_dependant(route.dependant).query_params}
    assert "label" not in query_names, query_names
    assert {"scopes", "user_id", "expires_in_days"} <= query_names, query_names

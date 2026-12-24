"""API-key rotation, revocation, gated registration, and the two configured secrets."""
import asyncio
import os

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from app.database import Base
import app.models  # noqa: F401
from app import main as main_mod


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    yield TestClient(main_mod.app)
    main_mod.app.dependency_overrides.clear()


def test_rotate_key_invalidates_old(client):
    key = client.post("/organisations", params={"name": "A"}).json()["api_key"]
    hdr = {"X-API-Key": key}
    assert client.get("/runs", headers=hdr).status_code == 200
    new_key = client.post("/organisations/rotate_key", headers=hdr).json()["api_key"]
    assert new_key != key
    # old key no longer works; new key does
    assert client.get("/runs", headers={"X-API-Key": key}).status_code == 401
    assert client.get("/runs", headers={"X-API-Key": new_key}).status_code == 200


def test_revoke_disables_key(client):
    key = client.post("/organisations", params={"name": "A"}).json()["api_key"]
    hdr = {"X-API-Key": key}
    # wrong confirmation name rejected
    assert client.post("/organisations/revoke_key", params={"confirm_org_name": "B"},
                       headers=hdr).status_code == 400
    assert client.post("/organisations/revoke_key", params={"confirm_org_name": "A"},
                       headers=hdr).status_code == 200
    # key now rejected everywhere
    assert client.get("/runs", headers=hdr).status_code == 401
    # an admin can re-issue via a restored key path? here rotate is blocked (revoked)
    assert client.post("/organisations/rotate_key", headers=hdr).status_code == 401


def test_registration_gate(client, monkeypatch):
    # no token configured -> open registration
    monkeypatch.delenv("REGISTRATION_TOKEN", raising=False)
    assert client.post("/organisations", params={"name": "Open"}).status_code == 200
    # token configured -> registration requires it
    monkeypatch.setenv("REGISTRATION_TOKEN", "s3cret")
    assert client.post("/organisations", params={"name": "NoTok"}).status_code == 401
    assert client.post("/organisations", params={"name": "BadTok"},
                       headers={"X-Registration-Token": "wrong"}).status_code == 401
    ok = client.post("/organisations", params={"name": "GoodTok"},
                     headers={"X-Registration-Token": "s3cret"})
    assert ok.status_code == 200 and ok.json()["api_key"]


# Header values past ASCII: UTF-8 é, a bare Latin-1 byte, and UTF-8 inside ASCII.
NON_ASCII = ("é".encode("utf-8"), b"\xe9", b"abc\xc3\xa9def")
FX = {"base_currency": "EUR", "quote_currency": "GBP", "year": 2021, "rate": 0.9}


def _send(path: str, params: dict, header: str, value) -> httpx.Response:
    """POST through httpx's own ASGI transport, which hands the app the bytes it is given.
    Starlette's TestClient decodes each header value and encodes it again as UTF-8, so a
    bare b"\\xe9" reached the app as b"\\xc3\\xa9", and Latin-1 could not be told from UTF-8."""
    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app),
                                     base_url="http://testserver") as c:
            return await c.post(path, params=params, headers={header: value})
    return asyncio.run(post())


def _admin(key):
    return _send("/reference/fx_rates", FX, "X-Admin-Key", key)


def _register(token):
    return _send("/organisations", {"name": "N"}, "X-Registration-Token", token)


@pytest.mark.usefixtures("client")      # the database the app is given
@pytest.mark.parametrize("send", [_admin, _register], ids=["admin", "registration"])
def test_a_secret_sent_past_ascii_is_refused_as_a_wrong_one(monkeypatch, send):
    """`hmac.compare_digest` takes two strings only when both are ASCII. One byte past
    0x7F in X-Admin-Key or X-Registration-Token raised TypeError, a 500 where a wrong
    secret gets 401. Each is now that 401, in the same words."""
    monkeypatch.setenv("ADMIN_API_KEY", "s3cret")
    monkeypatch.setenv("REGISTRATION_TOKEN", "s3cret")
    wrong = send("wrong")
    assert wrong.status_code == 401
    for sent in NON_ASCII:
        r = send(sent)
        assert (r.status_code, r.json()) == (401, wrong.json()), sent
    assert send("s3cret").status_code == 200


@pytest.mark.usefixtures("client")
@pytest.mark.parametrize("send", [_admin, _register], ids=["admin", "registration"])
def test_a_secret_configured_past_ascii_is_the_bytes_it_is(monkeypatch, send):
    """A secret configured past ASCII answered 500 to every caller, the right one too.
    It is the bytes the environment holds, UTF-8: a header carrying them is admitted,
    and the same text in Latin-1 is other bytes, refused."""
    monkeypatch.setenv("ADMIN_API_KEY", "clé-ß")
    monkeypatch.setenv("REGISTRATION_TOKEN", "clé-ß")
    assert send("wrong").status_code == 401
    assert send("clé-ß".encode("latin-1")).status_code == 401
    assert send("clé-ß".encode("utf-8")).status_code == 200

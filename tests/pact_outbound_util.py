"""Shared fixture and helpers for the PACT outbound tests.

Not a test module (no `test_` prefix): test_pact_outbound.py pins the inbound contract and
its administration, test_pact_delivery.py the worker. No helper here touches the network —
the transport and the resolver are fakes.
"""
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_mod
from app.database import Base
from app.models import (ApiToken, Organisation, PactClient, PactDeliveryAttempt,
                        PactOutboundEvent, User)
from app.services import pact_delivery as D
from app.services import pact_outbound as O
from app.services.outbound_http import TransportResponse
from app.services.pact_host import CLOUDEVENTS_MEDIA_TYPE, EVENT_TYPES
from app.services.secret_box import KEY_ENV_VAR
from tests.test_pact_host import _doc

KEY = Fernet.generate_key().decode()
SECRET = "partner-issued-SECRET-7f3a9c"
PUBLIC_IP = "93.184.216.34"
EVENTS_URL = "https://partner.example/3/events"
TOKEN_URL = "https://partner.example/auth/token"
ISSUED_TOKEN = "bearer-from-partner-55e1"
NOW = datetime(2027, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
# Rows are accepted (and requeued) one minute before NOW, by the clock pact_outbound reads,
# so a test's NOW is "shortly after acceptance" — inside the 72-hour window — rather than
# months after whenever the suite happens to run.
ACCEPTED_AT = NOW - timedelta(minutes=1)


def _public(host, port):
    return [PUBLIC_IP]


class FakeTransport:
    """Records every call; answers from a script. Never opens a socket."""

    def __init__(self, events=(200,), token_status=200, token_body=None, token_exc=None):
        self.events = list(events)
        self.token_status = token_status
        self.token_body = (json.dumps({"access_token": ISSUED_TOKEN,
                                       "token_type": "Bearer"}).encode()
                           if token_body is None else token_body)
        self.token_exc = token_exc
        self.calls = []

    def post(self, url, *, headers, body, connect_ip):
        self.calls.append({"url": url, "headers": dict(headers), "body": body,
                           "connect_ip": connect_ip})
        if url == TOKEN_URL:
            if self.token_exc:
                raise self.token_exc
            return TransportResponse(self.token_status, self.token_body, False)
        item = self.events.pop(0) if len(self.events) > 1 else self.events[0]
        if isinstance(item, BaseException):
            raise item
        return TransportResponse(item, b"", False)

    def event_calls(self):
        return [c for c in self.calls if c["url"] == EVENTS_URL]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv(KEY_ENV_VAR, KEY)
    monkeypatch.setattr(O, "utcnow", lambda: ACCEPTED_AT)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    client = TestClient(main_mod.app)
    org_key = client.post("/organisations", params={"name": "Owner"}).json()["api_key"]
    hdr = {"X-API-Key": org_key}
    docs = [_doc(), _doc()]
    for d in docs:
        assert client.post("/pact/footprints/import", headers=hdr,
                           params={"direction": "published"}, json=d).status_code == 200
    creds = client.post("/pact/clients", headers=hdr,
                        json={"partner_name": "Partner"}).json()
    db = Session()
    try:
        yield {"client": client, "hdr": hdr, "creds": creds, "docs": docs,
               "Session": Session, "db": db}
    finally:
        db.close()
        main_mod.app.dependency_overrides.clear()


def _configure(env, creds=None, **over):
    body = {"events_url": EVENTS_URL, "token_url": TOKEN_URL,
            "recipient_client_id": "us-at-partner", "recipient_client_secret": SECRET}
    body.update(over)
    cid = (creds or env["creds"])["client_id"]
    return env["client"].put(f"/pact/clients/{cid}/recipient", headers=env["hdr"],
                             json=body)


def _bearer(env, creds=None):
    creds = creds or env["creds"]
    raw = base64.b64encode(
        f"{creds['client_id']}:{creds['client_secret']}".encode()).decode()
    r = env["client"].post("/auth/token", headers={"Authorization": f"Basic {raw}"},
                           data={"grant_type": "client_credentials"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _send(env, etype, data, *, creds=None, event_id="TestRun-ABC/13", **over):
    ev = {"type": etype, "specversion": "1.0", "id": event_id,
          "source": "//partner.example/3/events", "time": "2027-02-01T10:00:00Z",
          "data": data}
    ev.update(over)
    return env["client"].post(
        "/3/events", content=json.dumps(ev),
        headers={"Authorization": f"Bearer {_bearer(env, creds)}",
                 "Content-Type": CLOUDEVENTS_MEDIA_TYPE})


def _request(env, product_ids, **kw):
    return _send(env, EVENT_TYPES["request_created"], {"productId": product_ids}, **kw)


def _rows(env):
    env["db"].expire_all()
    return env["db"].query(PactOutboundEvent).order_by(PactOutboundEvent.id).all()


def _queued(env):
    """Configure, send one matching request, return the queued row."""
    assert _configure(env).status_code == 200
    assert _request(env, [env["docs"][0]["productIds"][0]]).status_code == 200
    (row,) = _rows(env)
    return row


def _deliver(env, transport, now=NOW, resolver=_public, **kw):
    """One worker run. Its clock stands still at `now` unless a test passes `clock=`, so
    every timestamp it writes is exact."""
    kw.setdefault("clock", lambda: now)
    db = env["Session"]()
    try:
        return D.deliver_due(db, now, transport, resolver=resolver, **kw)
    finally:
        db.close()


def _attempts(env, row_id):
    env["db"].expire_all()
    return env["db"].query(PactDeliveryAttempt).filter(
        PactDeliveryAttempt.outbound_event_id == row_id).order_by(
        PactDeliveryAttempt.attempt_no).all()


def _second_tenant(env, name="Other"):
    """Another organisation in the same database, with a published footprint, a partner
    and its recipient endpoint. Returned in the same shape as `env`, so every helper here
    works on it."""
    c = env["client"]
    hdr = {"X-API-Key": c.post("/organisations", params={"name": name}).json()["api_key"]}
    docs = [_doc()]
    assert c.post("/pact/footprints/import", headers=hdr, params={"direction": "published"},
                  json=docs[0]).status_code == 200
    creds = c.post("/pact/clients", headers=hdr, json={"partner_name": name}).json()
    other = dict(env, hdr=hdr, creds=creds, docs=docs, org_name=name)
    assert _configure(other).status_code == 200
    return other


def _revoke_org(env, name="Owner"):
    """The tenant's kill switch, `POST /organisations/revoke_key` (#121)."""
    r = env["client"].post("/organisations/revoke_key", headers=env["hdr"],
                           params={"confirm_org_name": name})
    assert r.status_code == 200, r.text


def _restore_org(env, name="Owner"):
    """What an operator does to lift a revocation: no route clears the flag (#121)."""
    env["db"].query(Organisation).filter(Organisation.name == name).update(
        {Organisation.api_key_revoked: False})
    env["db"].commit()


def _member_token(env, role="member", scopes="write"):
    db = env["db"]
    org_id = db.query(PactClient).first().organisation_id
    u = User(organisation_id=org_id, email=f"{role}@owner.test", role=role)
    db.add(u); db.commit(); db.refresh(u)
    db.add(ApiToken(organisation_id=org_id, user_id=u.id, label=role,
                    token_hash=main_mod._hash_key(f"tok-{role}-{scopes}"), scopes=scopes,
                    expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat()))
    db.commit()
    return {"X-API-Key": f"tok-{role}-{scopes}"}

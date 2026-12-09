"""PACT v3 outbound, inbound half: the /3/events contract, the outbox, and its administration.

`POST /3/events` used to answer a RequestCreatedEvent with a body describing a callback it
WOULD send, and sent nothing. These tests pin the contract that replaced it — 200 with an
empty body, exactly one answer queued in the same transaction, addressed to the
requester's CONFIGURED endpoint — and the administration around it: configuration is
tenant administration, the partner-issued secret is encrypted at rest and refused without
a key, and no export or read path returns it. The worker is pinned in
test_pact_delivery.py.
"""
import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session as SASession

from app import main as main_mod
from app.models import (PactClient, PactDeliveryAttempt, PactOutboundEvent,
                        PactRecipientEndpoint)
from app.services import pact_outbound as O
from app.services.pact_host import CLOUDEVENTS_MEDIA_TYPE, EVENT_TYPES
from app.services.secret_box import KEY_ENV_VAR
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    KEY, SECRET, EVENTS_URL, TOKEN_URL, FakeTransport, env, _configure, _bearer, _send,
    _request, _rows, _queued, _deliver, _member_token,
)


# --- the inbound contract and the outbox ------------------------------------------------

def test_an_accepted_request_is_200_with_an_empty_body_and_one_queued_answer(env):
    assert _configure(env).status_code == 200
    r = _request(env, [env["docs"][0]["productIds"][0]])
    assert r.status_code == 200
    assert r.content == b"", "the spec's accepted event has an EMPTY body"
    (row,) = _rows(env)
    evt = json.loads(row.payload)
    assert row.status == "pending"
    assert row.pact_client_id == env["db"].query(PactClient).filter(
        PactClient.client_id == env["creds"]["client_id"]).one().id
    assert evt["type"] == EVENT_TYPES["request_fulfilled"]
    assert evt["data"]["requestEventId"] == "TestRun-ABC/13"      # byte-for-byte
    assert [p["id"] for p in evt["data"]["pfs"]] == [env["docs"][0]["id"]]
    assert evt["id"] == row.event_id and evt["specversion"] == "1.0"


def test_an_unmatched_request_queues_a_rejected_answer_not_an_empty_fulfilled(env):
    assert _configure(env).status_code == 200
    assert _request(env, ["urn:nothing:matches"]).status_code == 200
    (row,) = _rows(env)
    evt = json.loads(row.payload)
    assert evt["type"] == EVENT_TYPES["request_rejected"]
    assert evt["data"]["error"]["code"] == "NotFound"
    assert "pfs" not in evt["data"]


def test_a_resent_request_is_acknowledged_but_answered_exactly_once(env):
    assert _configure(env).status_code == 200
    pid = env["docs"][0]["productIds"][0]
    assert _request(env, [pid]).status_code == 200
    assert _request(env, [pid]).status_code == 200
    assert len(_rows(env)) == 1


def test_the_same_id_from_another_client_is_another_request(env):
    other = env["client"].post("/pact/clients", headers=env["hdr"],
                               json={"partner_name": "Other"}).json()
    assert _configure(env).status_code == 200
    assert _configure(env, creds=other).status_code == 200
    pid = env["docs"][0]["productIds"][0]
    assert _request(env, [pid]).status_code == 200
    assert _request(env, [pid], creds=other).status_code == 200
    assert len({r.pact_client_id for r in _rows(env)}) == 2


def test_a_client_with_nowhere_to_answer_is_refused_and_nothing_is_queued(env):
    r = _request(env, [env["docs"][0]["productIds"][0]])
    assert r.status_code == 400
    assert r.json()["code"] == "BadRequest"
    assert "no events endpoint" in r.json()["message"]
    assert _rows(env) == []


def test_a_request_too_large_for_one_event_is_refused_not_truncated(env, monkeypatch):
    monkeypatch.setattr(O, "MAX_CALLBACK_FOOTPRINTS", 1)
    assert _configure(env).status_code == 200
    r = _request(env, [d["productIds"][0] for d in env["docs"]])
    assert r.status_code == 400
    assert "matches 2 footprints" in r.json()["message"]
    assert _rows(env) == []


def test_other_event_types_are_acknowledged_with_an_empty_body_and_queue_nothing(env):
    assert _configure(env).status_code == 200
    r = _send(env, EVENT_TYPES["published"], {"pfIds": [env["docs"][0]["id"]]})
    assert r.status_code == 200 and r.content == b""
    assert _rows(env) == []


def test_no_200_is_sent_unless_the_answer_committed(env, monkeypatch):
    """The decision and its outbox row are one transaction. A commit that fails must not
    leave the requester holding a 200 for an answer that was never recorded."""
    assert _configure(env).status_code == 200
    token = _bearer(env)

    def boom(self):
        raise RuntimeError("disk full")
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    ev = {"type": EVENT_TYPES["request_created"], "specversion": "1.0", "id": "x/1",
          "source": "//p", "time": "2027-02-01T10:00:00Z",
          "data": {"productId": [env["docs"][0]["productIds"][0]]}}
    with monkeypatch.context() as m:
        m.setattr(SASession, "commit", boom)
        r = client.post("/3/events", content=json.dumps(ev),
                        headers={"Authorization": f"Bearer {token}",
                                 "Content-Type": CLOUDEVENTS_MEDIA_TYPE})
    assert r.status_code == 500
    assert _rows(env) == []


# --- configuring a recipient is tenant administration -------------------------------------

@pytest.mark.parametrize("role,scopes", [("member", "write"), ("auditor", "read"),
                                         ("admin", "write")])
def test_a_non_admin_credential_cannot_configure_or_read_delivery(env, role, scopes):
    h = _member_token(env, role=role, scopes=scopes)
    cid = env["creds"]["client_id"]
    body = {"events_url": EVENTS_URL, "token_url": TOKEN_URL,
            "recipient_client_id": "x", "recipient_client_secret": SECRET}
    c = env["client"]
    assert c.put(f"/pact/clients/{cid}/recipient", headers=h, json=body).status_code == 403
    assert c.get(f"/pact/clients/{cid}/recipient", headers=h).status_code == 403
    assert c.get("/pact/outbox", headers=h).status_code == 403
    assert c.post("/pact/outbox/1/requeue", headers=h).status_code == 403
    assert env["db"].query(PactRecipientEndpoint).count() == 0


def test_the_admin_refusal_says_what_it_guards(env):
    """The gate's 403 said "managing users and tokens" long after it came to guard PACT
    partners, their deliveries, grants, retention and deletion: on this route that text
    was simply wrong about what had been refused."""
    h = _member_token(env)
    for r in (env["client"].get("/pact/outbox", headers=h),
              env["client"].post("/users", headers=h, json={"email": "x@owner.test"})):
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert "users and tokens" not in detail
        assert "PACT partners" in detail and "owner or admin credential" in detail


def test_an_admin_credential_can(env):
    h = _member_token(env, role="admin", scopes="admin")
    cid = env["creds"]["client_id"]
    r = env["client"].put(f"/pact/clients/{cid}/recipient", headers=h, json={
        "events_url": EVENTS_URL, "token_url": TOKEN_URL,
        "recipient_client_id": "x", "recipient_client_secret": SECRET})
    assert r.status_code == 200, r.text
    assert env["client"].get("/pact/outbox", headers=h).status_code == 200


def test_the_secret_is_encrypted_at_rest_and_never_returned(env):
    r = _configure(env)
    assert r.status_code == 200
    assert SECRET not in r.text
    assert r.json()["client_secret_stored"] is True
    g = env["client"].get(f"/pact/clients/{env['creds']['client_id']}/recipient",
                          headers=env["hdr"])
    assert g.status_code == 200 and SECRET not in g.text
    (ep,) = env["db"].query(PactRecipientEndpoint).all()
    assert SECRET not in ep.client_secret_ciphertext
    assert ep.client_secret_ciphertext not in g.text
    # Decrypted here with the test's own key, not through the module under test.
    assert Fernet(KEY.encode()).decrypt(ep.client_secret_ciphertext.encode()).decode() \
        == SECRET


@pytest.mark.parametrize("value", [None, "", "not-a-fernet-key"])
def test_without_a_usable_key_the_secret_is_refused_and_nothing_is_stored(
        env, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(KEY_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(KEY_ENV_VAR, value)
    r = _configure(env)
    assert r.status_code == 503
    assert KEY_ENV_VAR in r.json()["detail"]
    assert SECRET not in r.text
    assert env["db"].query(PactRecipientEndpoint).count() == 0


@pytest.mark.parametrize("field,url", [
    ("events_url", "http://partner.example/3/events"),
    ("token_url", "http://partner.example/auth/token"),
    ("events_url", "https://user:pw@partner.example/3/events"),
    ("events_url", "https://partner.example/3/events?key=abc"),
    ("token_url", "ftp://partner.example/token"),
    # http.client cannot put these on the wire: refused when saved, not retried for two
    # days and dead-lettered.
    ("events_url", "https://partner.example/\u00e9vents"),
    ("events_url", "https://partner.example/a b"),
    ("token_url", "https://partner.example/auth/to\tken"),
    ("events_url", "https://p\u00e4rtner.example/3/events"),
])
def test_configured_urls_must_be_plain_https(env, field, url):
    r = _configure(env, **{field: url})
    assert r.status_code == 400, r.text
    assert env["db"].query(PactRecipientEndpoint).count() == 0


def test_a_client_id_holding_a_colon_is_accepted_because_basic_auth_encodes_it(env):
    """RFC 6749 section 2.3.1 form-urlencodes each half before joining them with ':', so a
    ':' in the id no longer splits it in the wrong place. The worker test pins the bytes."""
    assert _configure(env, recipient_client_id="us:partner").status_code == 200


def test_a_refused_body_never_echoes_the_secret(env):
    r = _configure(env, unexpected="field")
    assert r.status_code == 422
    assert SECRET not in r.text


def test_the_export_carries_no_partner_secret(env):
    row = _queued(env)
    (ep,) = env["db"].query(PactRecipientEndpoint).all()
    raw = env["client"].get("/organisations/export", headers=env["hdr"]).text
    assert SECRET not in raw
    assert ep.client_secret_ciphertext not in raw
    assert "us-at-partner" not in raw
    body = json.loads(raw)
    assert "pact_recipient_endpoints" in body["excluded"]
    assert "pact_recipient_endpoints" not in body["data"]
    assert [r["id"] for r in body["data"]["pact_outbound_events"]] == [row.id]


def test_the_central_serialiser_strips_the_ciphertext(env):
    """Belt as well as braces: the table is excluded from the export whole, but any read
    path that serialises a row through `safe_row` must still drop the ciphertext."""
    from app.services.lifecycle import safe_row
    assert _configure(env).status_code == 200
    t = PactRecipientEndpoint.__table__
    (mapping,) = [r._mapping for r in env["db"].execute(t.select())]
    out = safe_row(mapping)
    assert "events_url" in out, "the serialiser dropped the row, not just the secret"
    assert mapping["client_secret_ciphertext"] not in json.dumps(out, default=str)


def test_tenant_deletion_removes_the_outbox_and_its_attempts(env):
    _queued(env)
    _deliver(env, FakeTransport(events=(503,)))
    assert env["db"].query(PactDeliveryAttempt).count() == 1
    r = env["client"].request(
        "DELETE", "/organisations/self",
        params={"confirm_org_name": "Owner", "confirm_irreversible": True},
        headers=env["hdr"])
    assert r.status_code == 200, r.text
    assert r.json()["verified_no_orphans"] is True
    env["db"].expire_all()
    for model in (PactDeliveryAttempt, PactOutboundEvent, PactRecipientEndpoint):
        assert env["db"].query(model).count() == 0, model.__tablename__


# --- one tenant cannot see or touch another's delivery ---------------------------------

def _other_tenant(env):
    key = env["client"].post("/organisations", params={"name": "Other"}).json()["api_key"]
    return {"X-API-Key": key}


def test_another_tenant_sees_none_of_the_outbox(env):
    _queued(env)
    body = env["client"].get("/pact/outbox", headers=_other_tenant(env)).json()
    assert body["items"] == [] and body["total_matched"] == 0
    assert body["dead_letter_count"] == 0 and sum(body["counts"].values()) == 0


def test_another_tenant_cannot_read_a_recipient(env):
    assert _configure(env).status_code == 200
    cid = env["creds"]["client_id"]
    r = env["client"].get(f"/pact/clients/{cid}/recipient", headers=_other_tenant(env))
    assert r.status_code == 404
    assert EVENTS_URL not in r.text


def test_another_tenant_cannot_redirect_a_recipient(env):
    assert _configure(env).status_code == 200
    cid = env["creds"]["client_id"]
    r = env["client"].put(f"/pact/clients/{cid}/recipient", headers=_other_tenant(env),
                          json={"events_url": "https://evil.example/3/events",
                                "token_url": TOKEN_URL, "recipient_client_id": "x",
                                "recipient_client_secret": "y"})
    assert r.status_code == 404
    env["db"].expire_all()
    (ep,) = env["db"].query(PactRecipientEndpoint).all()
    assert ep.events_url == EVENTS_URL


def test_another_tenant_cannot_requeue_a_dead_letter(env):
    _queued(env)
    _deliver(env, FakeTransport(events=(410,)))
    (row,) = _rows(env)
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=_other_tenant(env))
    assert r.status_code == 404
    assert _rows(env)[0].status == "failed"

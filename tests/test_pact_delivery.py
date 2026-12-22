"""PACT v3 outbound, delivery half: the worker and every guard on an unattended client.

`deliver_due` attempts each due outbox row through an INJECTED transport and resolver, so
no test here touches the network. Pinned: authenticating at the recipient and POSTing the
stored bytes; the retry classification, which never reads an unknown as a success; the
fixed backoff ending in a dead letter; failing closed on configuration; SSRF refusal at
delivery time; and no secret in any attempt, log or view. Expected values — the schedule,
the classification table — are written out rather than read from the module under test,
so a wrong constant fails.
"""
import base64
import io
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet

from app.services import pact_delivery as D
from app.services.outbound_http import (DestinationRefused, HttpsTransport,
                                        ResolutionFailed, TransportError, read_capped)
from app.services.pact_host import CLOUDEVENTS_MEDIA_TYPE
from app.services.secret_box import KEY_ENV_VAR
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    KEY, SECRET, PUBLIC_IP, EVENTS_URL, TOKEN_URL, ISSUED_TOKEN, NOW, FakeTransport,
    env, _configure, _request, _rows, _queued, _deliver, _attempts, _public,
)


# --- the worker ----------------------------------------------------------------------------

def test_delivery_authenticates_at_the_recipient_then_posts_the_stored_event(env):
    row = _queued(env)
    t = FakeTransport()
    summary = _deliver(env, t)
    assert summary["delivered"] == 1
    tok, ev = t.calls
    assert tok["url"] == TOKEN_URL and ev["url"] == EVENTS_URL
    basic = tok["headers"]["Authorization"].split(" ", 1)[1]
    assert base64.b64decode(basic).decode() == f"us-at-partner:{SECRET}"
    assert tok["body"] == b"grant_type=client_credentials"
    assert ev["headers"]["Authorization"] == f"Bearer {ISSUED_TOKEN}"
    assert ev["headers"]["Content-Type"].startswith(CLOUDEVENTS_MEDIA_TYPE)
    assert ev["body"] == row.payload.encode()
    assert tok["connect_ip"] == ev["connect_ip"] == PUBLIC_IP
    (row,) = _rows(env)
    assert row.status == "delivered" and row.delivered_at
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.outcome, a.status_code) == ("event", "delivered", 200)


def test_the_answer_goes_to_the_configured_endpoint_never_the_event_source(env):
    assert _configure(env).status_code == 200
    assert _request(env, [env["docs"][0]["productIds"][0]],
                    source="https://169.254.169.254/latest").status_code == 200
    t = FakeTransport()
    _deliver(env, t)
    assert {c["url"] for c in t.calls} == {TOKEN_URL, EVENTS_URL}


def test_a_redelivery_sends_the_same_id_and_the_same_bytes(env):
    _queued(env)
    t = FakeTransport(events=(503, 200))
    _deliver(env, t, NOW)
    _deliver(env, t, NOW + timedelta(seconds=60))
    first, second = t.event_calls()
    assert first["body"] == second["body"]
    assert _rows(env)[0].status == "delivered"


@pytest.mark.parametrize("code", [408, 429, 500, 502, 503, 504])
def test_retryable_statuses_are_retried_after_one_minute(env, code):
    row = _queued(env)
    _deliver(env, FakeTransport(events=(code,)))
    (row,) = _rows(env)
    assert row.status == "pending"
    assert row.next_attempt_at == "2027-03-01T12:01:00Z"
    (a,) = _attempts(env, row.id)
    assert (a.outcome, a.status_code, a.stage) == ("retry", code, "event")


@pytest.mark.parametrize("code", [400, 403, 404, 405, 409, 410, 413, 422])
def test_other_4xx_is_a_permanent_failure(env, code):
    """401 is not here: it is what a PACT host answers to an expired token, and is pinned
    in test_pact_delivery_guards.py."""
    _queued(env)
    _deliver(env, FakeTransport(events=(code,)))
    (row,) = _rows(env)
    assert row.status == "failed" and row.closed_at and row.next_attempt_at is None
    assert row.last_status_code == code


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_and_ends_delivery_as_configuration(env, code):
    """Not `failed`: the partner refused nothing, its URL moved. The rest of the redirect
    contract is in test_pact_redirect_is_configuration.py."""
    _queued(env)
    t = FakeTransport(events=(code,))
    _deliver(env, t)
    assert len(t.event_calls()) == 1
    (row,) = _rows(env)
    assert row.status == "undeliverable"
    assert row.last_error_class == "redirect_not_followed"


@pytest.mark.parametrize("error_class", ["timeout", "connection", "tls"])
def test_transport_failures_are_retried(env, error_class):
    _queued(env)
    _deliver(env, FakeTransport(events=(TransportError(error_class, "x"),)))
    (row,) = _rows(env)
    assert row.status == "pending" and row.last_error_class == error_class


def test_an_unrecognised_status_is_never_read_as_delivered(env):
    _queued(env)
    _deliver(env, FakeTransport(events=(199,)))
    assert _rows(env)[0].status == "pending"


def test_the_backoff_schedule_is_fixed_and_ends_in_a_dead_letter(env):
    _queued(env)
    t = FakeTransport(events=(503,))
    expected = [60, 300, 1800, 7200, 21600, 43200, 86400]      # written out, not imported
    at = NOW
    for delay in expected:
        _deliver(env, t, at)
        (row,) = _rows(env)
        assert row.status == "pending"
        nxt = at + timedelta(seconds=delay)
        assert row.next_attempt_at == nxt.strftime("%Y-%m-%dT%H:%M:%SZ")
        # Not due a second before its time.
        _deliver(env, t, nxt - timedelta(seconds=1))
        at = nxt
    _deliver(env, t, at)                                        # the eighth attempt
    (row,) = _rows(env)
    assert row.status == "dead" and row.closed_at
    assert len(t.event_calls()) == 8
    assert [a.attempt_no for a in _attempts(env, row.id)] == list(range(1, 9))
    assert at - NOW == timedelta(hours=44, minutes=36)          # inside the spec's 72 h
    _deliver(env, t, at + timedelta(days=30))
    assert len(t.event_calls()) == 8, "a dead letter was attempted again"


def test_the_dead_letter_is_visible_to_a_tenant_admin(env):
    _queued(env)
    _deliver(env, FakeTransport(events=(410,)))
    body = env["client"].get("/pact/outbox", params={"status": "dead_letter"},
                             headers=env["hdr"]).json()
    (item,) = body["items"]
    assert item["status"] == "failed" and item["dead_letter"] is True
    assert item["recipient"]["client_id"] == env["creds"]["client_id"]
    assert item["attempts"][0]["status_code"] == 410
    assert body["dead_letter_count"] == 1 and body["counts"]["failed"] == 1
    assert "payload" not in item


def test_an_unknown_outbox_filter_is_refused_not_ignored(env):
    r = env["client"].get("/pact/outbox", params={"status": "dead"}, headers=env["hdr"])
    assert r.status_code == 200
    r = env["client"].get("/pact/outbox", params={"status": "deadletter"},
                          headers=env["hdr"])
    assert r.status_code == 400


def test_a_dead_letter_can_be_requeued_and_keeps_its_history(env):
    _queued(env)
    _deliver(env, FakeTransport(events=(404,)))
    (row,) = _rows(env)
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200, r.text
    (row,) = _rows(env)
    assert row.status == "pending" and row.attempt_count == 0
    _deliver(env, FakeTransport(), NOW + timedelta(seconds=1))
    (row,) = _rows(env)
    assert row.status == "delivered"
    assert [a.attempt_no for a in _attempts(env, row.id)] == [1, 2]
    again = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert again.status_code == 409


def test_a_row_not_yet_due_is_left_alone(env):
    _queued(env)
    t = FakeTransport()
    _deliver(env, t, datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert t.calls == [] and _rows(env)[0].status == "pending"


def test_a_claimed_row_is_not_claimed_twice(env):
    row = _queued(env)
    db = env["Session"]()
    try:
        lease = "2027-03-01T12:05:00Z"
        assert D._claim(db, row.id, row.next_attempt_at, lease) is True
        assert D._claim(db, row.id, row.next_attempt_at, lease) is False
    finally:
        db.close()


# --- fail closed: configuration ------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "not-a-fernet-key"])
def test_without_a_key_the_worker_sends_nothing_and_records_why(env, monkeypatch, value):
    _queued(env)
    if value is None:
        monkeypatch.delenv(KEY_ENV_VAR)
    else:
        monkeypatch.setenv(KEY_ENV_VAR, value)
    t = FakeTransport()
    summary = _deliver(env, t)
    assert t.calls == [], "sent without the credential the recipient requires"
    assert summary["undeliverable"] == 1
    (row,) = _rows(env)
    assert row.status == "undeliverable" and row.last_error_class == "key_unavailable"
    dl = env["client"].get("/pact/outbox", params={"status": "dead_letter"},
                           headers=env["hdr"]).json()
    assert [i["id"] for i in dl["items"]] == [row.id]


def test_a_secret_under_a_rotated_away_key_is_undeliverable(env, monkeypatch):
    _queued(env)
    monkeypatch.setenv(KEY_ENV_VAR, Fernet.generate_key().decode())
    t = FakeTransport()
    _deliver(env, t)
    assert t.calls == []
    assert _rows(env)[0].last_error_class == "secret_undecryptable"


def test_a_rotated_key_list_still_decrypts_the_old_secret(env, monkeypatch):
    _queued(env)
    monkeypatch.setenv(KEY_ENV_VAR, f"{Fernet.generate_key().decode()},{KEY}")
    _deliver(env, FakeTransport())
    assert _rows(env)[0].status == "delivered"


def test_a_revoked_partner_does_not_receive_its_answer(env):
    _queued(env)
    cid = env["creds"]["client_id"]
    assert env["client"].post(f"/pact/clients/{cid}/revoke",
                              headers=env["hdr"]).status_code == 200
    t = FakeTransport()
    _deliver(env, t)
    assert t.calls == []
    (row,) = _rows(env)
    assert row.status == "failed" and row.last_error_class == "recipient_revoked"


# --- SSRF ---------------------------------------------------------------------------------

@pytest.mark.parametrize("addr", [
    "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254",
    "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1", "::1", "fe80::1", "fc00::1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::",
    "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe",          # NAT64 of 127.0.0.1, 169.254.169.254
    "fec0::1",                                        # deprecated site-local
])
def test_a_destination_resolving_to_a_non_global_address_is_refused(env, addr):
    _queued(env)
    t = FakeTransport()
    _deliver(env, t, resolver=lambda h, p: [addr])
    assert t.calls == [], f"connected to {addr}"
    (row,) = _rows(env)
    assert row.status == "undeliverable"
    assert row.last_error_class == "destination_refused"


def test_one_private_address_among_public_ones_refuses_the_lot(env):
    _queued(env)
    t = FakeTransport()
    _deliver(env, t, resolver=lambda h, p: [PUBLIC_IP, "10.1.2.3"])
    assert t.calls == []


def test_a_refusal_never_tells_a_tenant_where_its_hostname_points(env):
    """The dead-letter view must not become a resolver for the platform's internal DNS."""
    _queued(env)
    _deliver(env, FakeTransport(), resolver=lambda h, p: ["10.20.30.40"])
    view = env["client"].get("/pact/outbox", headers=env["hdr"]).text
    assert "10.20.30.40" not in view and "private" not in view


def test_a_name_that_does_not_resolve_is_retried(env):
    _queued(env)

    def nx(host, port):
        raise ResolutionFailed(f"{host} did not resolve")
    t = FakeTransport()
    _deliver(env, t, resolver=nx)
    assert t.calls == []
    (row,) = _rows(env)
    assert row.status == "pending" and row.last_error_class == "dns"


def test_the_production_transport_refuses_an_unvetted_destination_without_connecting():
    tr = HttpsTransport()
    with pytest.raises(DestinationRefused):
        tr.post("http://partner.example/3/events", headers={}, body=b"",
                connect_ip=PUBLIC_IP)
    with pytest.raises(DestinationRefused):
        tr.post(EVENTS_URL, headers={}, body=b"", connect_ip="127.0.0.1")


def test_the_response_body_is_capped_and_deadlined():
    class R:
        def __init__(self, data):
            self.buf = io.BytesIO(data)

        def read(self, n):
            return self.buf.read(n)
    body, truncated = read_capped(R(b"x" * 100), 10, deadline=1e18)
    assert (len(body), truncated) == (10, True)
    body, truncated = read_capped(R(b"x" * 10), 10, deadline=1e18)
    assert (len(body), truncated) == (10, False)
    with pytest.raises(TransportError) as exc:
        read_capped(R(b"x" * 100), 50, deadline=5, clock=lambda: 6)
    assert exc.value.error_class == "timeout"


# --- the token stage ----------------------------------------------------------------------

@pytest.mark.parametrize("code", [400, 401])
def test_a_rejected_token_request_ends_delivery_before_any_event_is_sent(env, code):
    """The recipient refuses the credentials it issued: configuration, not a retry and not
    a permanent verdict on the event — fix the credentials and requeue."""
    _queued(env)
    t = FakeTransport(token_status=code)
    _deliver(env, t)
    assert t.event_calls() == []
    (row,) = _rows(env)
    assert row.status == "undeliverable"
    assert row.last_error_class == "credentials_rejected"
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.status_code) == ("token", code)


def test_an_unavailable_token_endpoint_is_retried(env):
    _queued(env)
    t = FakeTransport(token_status=503)
    _deliver(env, t)
    assert t.event_calls() == [] and _rows(env)[0].status == "pending"


@pytest.mark.parametrize("body", [b"", b"not json", b'{"token_type":"Bearer"}',
                                  b'{"access_token":"t","token_type":"mac"}'])
def test_a_2xx_token_response_without_a_bearer_token_is_not_used(env, body):
    _queued(env)
    t = FakeTransport(token_body=body)
    _deliver(env, t)
    assert t.event_calls() == []
    assert _rows(env)[0].last_error_class == "token_response_invalid"


# --- nothing secret escapes ---------------------------------------------------------------

def test_no_secret_or_token_reaches_an_attempt_a_log_or_the_outbox_view(env, caplog):
    _queued(env)
    basic = base64.b64encode(f"us-at-partner:{SECRET}".encode()).decode()

    class Leaky(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == EVENTS_URL:
                raise RuntimeError(f"boom {headers}")
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)
    caplog.set_level(logging.DEBUG)
    _deliver(env, Leaky())
    (a,) = _attempts(env, _rows(env)[0].id)
    assert a.error_class == "transport_error"
    view = env["client"].get("/pact/outbox", headers=env["hdr"]).text
    for needle in (SECRET, basic, ISSUED_TOKEN):
        for col in (a.detail, a.error_class, _rows(env)[0].last_error):
            assert needle not in (col or "")
        assert needle not in caplog.text
        assert needle not in view


# --- classification, written out ------------------------------------------------------------

@pytest.mark.parametrize("code,expected", [
    (200, "delivered"), (201, "delivered"), (202, "delivered"), (204, "delivered"),
    (299, "delivered"), (408, "retry"), (429, "retry"), (500, "retry"), (503, "retry"),
    (599, "retry"), (400, "permanent"), (401, "permanent"), (404, "permanent"),
    (499, "permanent"), (300, "configuration"), (301, "configuration"),
    (302, "configuration"), (303, "configuration"), (307, "configuration"),
    (308, "configuration"), (399, "configuration"), (100, "retry"),
    (199, "retry"), (600, "retry"), (None, "retry"),
])
def test_status_classification(code, expected):
    assert D.classify_status(code) == expected


# --- the cron entry point -------------------------------------------------------------------

def test_the_cron_script_delivers_and_reports(env, capsys):
    from scripts.deliver_pact_events import main
    _queued(env)
    t = FakeTransport()
    assert main([], session_factory=env["Session"], transport=t, resolver=_public,
                now=NOW) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["delivered"] == 1
    assert _rows(env)[0].status == "delivered"


def test_the_cron_script_exits_nonzero_when_something_is_dead_lettered(
        env, monkeypatch, capsys):
    from scripts.deliver_pact_events import main
    _queued(env)
    monkeypatch.delenv(KEY_ENV_VAR)
    assert main([], session_factory=env["Session"], transport=FakeTransport(),
                resolver=_public, now=NOW) == 1
    assert json.loads(capsys.readouterr().out)["undeliverable"] == 1

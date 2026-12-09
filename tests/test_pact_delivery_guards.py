"""PACT outbound delivery: leases, token expiry, abandonment, key rotation, resends.

The guards here were each found by an adversarial review reproducing a failure by
execution: a lease stamped from the run's start, so a row claimed late in a long run could
be claimed again mid-send; a late worker overwriting `delivered` with `failed`; a 401 —
what a PACT host MUST answer to an expired token — dead-lettering every remaining row for
that partner; nothing abandoning an event at 72 hours; a rotated-out key that could never
be retired; and a resend of a dead-lettered request acknowledged with 200 and never
answered. The last section is a reproduced defect too: after `revoke_key`, the worker kept
sending the revoked tenant's footprints.
"""
import base64
import json
from datetime import timedelta
from urllib.parse import unquote_plus

from cryptography.fernet import Fernet

from app.models import PactClient, PactOutboundEvent, PactRecipientEndpoint
from app.services.outbound_http import TransportResponse
from app.services.secret_box import KEY_ENV_VAR
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    ACCEPTED_AT, KEY, SECRET, EVENTS_URL, TOKEN_URL, NOW, FakeTransport, env, _configure,
    _request, _rows, _queued, _deliver, _attempts, _revoke_org, _restore_org,
    _second_tenant,
)


def _two_rows(env):
    assert _configure(env).status_code == 200
    pid = env["docs"][0]["productIds"][0]
    assert _request(env, [pid], event_id="req/A").status_code == 200
    assert _request(env, [pid], event_id="req/B").status_code == 200
    return _rows(env)


# --- leases -------------------------------------------------------------------------------

def test_a_row_claimed_late_in_a_run_holds_a_full_lease(env):
    """Run 1 spends six minutes on row A before it claims row B. B's lease must run from
    THAT claim, so a second cron run starting then finds B taken, not expired."""
    a, b = _two_rows(env)
    clock = [NOW]
    posted = []

    class Run2(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == EVENTS_URL:
                posted.append(("run2", json.loads(body)["id"]))
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)

    class Run1(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == EVENTS_URL:
                ev = json.loads(body)["id"]
                posted.append(("run1", ev))
                if ev == a.event_id:
                    clock[0] = NOW + timedelta(minutes=6)        # A's partner was slow
                else:                                            # mid-send of B ...
                    second = _deliver(env, Run2(), now=clock[0] + timedelta(seconds=30))
                    assert second["skipped_claimed_elsewhere"] == 0
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)

    _deliver(env, Run1(), now=NOW, clock=lambda: clock[0])
    assert [p for p in posted if p[1] == b.event_id] == [("run1", b.event_id)]
    assert {r.status for r in _rows(env)} == {"delivered"}


def test_a_worker_that_lost_its_lease_cannot_overwrite_a_delivered_row(env):
    _queued(env)

    class Late(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == EVENTS_URL:          # a second run, ten minutes on, delivers it ...
                _deliver(env, FakeTransport(), now=NOW + timedelta(minutes=10))
                return TransportResponse(404, b"", False)    # ... then we hear a 404
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)

    summary = _deliver(env, Late(), now=NOW)
    (row,) = _rows(env)
    assert row.status == "delivered"
    assert summary["lease_lost"] == 1
    late = [a for a in _attempts(env, row.id) if a.status_code == 404]
    assert late and "lease was lost" in late[0].detail, "the late attempt was not recorded"


# --- tokens -------------------------------------------------------------------------------

class _OneUseTokens(FakeTransport):
    """Issues tok-1, tok-2, ...; each is good for ONE event POST, after which the partner
    answers 401 — what a PACT host MUST answer to an expired token."""

    def __init__(self, expires_in=3600, always_401=False):
        super().__init__()
        self.n, self.used, self.expires_in, self.always_401 = 0, set(), expires_in, always_401

    def post(self, url, *, headers, body, connect_ip):
        self.calls.append({"url": url, "headers": dict(headers)})
        if url == TOKEN_URL:
            self.n += 1
            return TransportResponse(200, json.dumps(
                {"access_token": f"tok-{self.n}", "token_type": "Bearer",
                 "expires_in": self.expires_in}).encode(), False)
        tok = headers["Authorization"].split()[1]
        if self.always_401 or tok in self.used:
            return TransportResponse(401, b'{"code":"TokenExpired"}', False)
        self.used.add(tok)
        return TransportResponse(200, b"", False)

    def tokens_fetched(self):
        return sum(1 for c in self.calls if c["url"] == TOKEN_URL)


def test_an_expired_token_is_refreshed_and_the_event_sent_once_more(env):
    pid = env["docs"][0]["productIds"][0]
    assert _configure(env).status_code == 200
    for i in range(3):
        assert _request(env, [pid], event_id=f"req/{i}").status_code == 200
    t = _OneUseTokens()
    summary = _deliver(env, t)
    assert summary["delivered"] == 3
    assert {r.status for r in _rows(env)} == {"delivered"}
    assert t.tokens_fetched() == 3


def test_a_401_to_a_freshly_issued_token_is_a_credentials_problem(env):
    _queued(env)
    t = _OneUseTokens(always_401=True)
    _deliver(env, t)
    (row,) = _rows(env)
    assert row.status == "undeliverable"
    assert row.last_error_class == "credentials_rejected"
    assert len(t.event_calls()) == 2, "exactly one resend under a fresh token"


def test_a_token_is_reused_until_expires_in_says_otherwise(env):
    clock = [NOW]

    class Ticking(FakeTransport):
        """Each event POST takes 100 s of the run's clock."""
        def __init__(self, expires_in):
            super().__init__(token_body=json.dumps(
                {"access_token": "t", "token_type": "Bearer",
                 "expires_in": expires_in}).encode())

        def post(self, url, *, headers, body, connect_ip):
            r = super().post(url, headers=headers, body=body, connect_ip=connect_ip)
            if url == EVENTS_URL:
                clock[0] += timedelta(seconds=100)
            return r

        def fetched(self):
            return sum(1 for c in self.calls if c["url"] == TOKEN_URL)

    _two_rows(env)
    long_lived = Ticking(3600)
    _deliver(env, long_lived, clock=lambda: clock[0])
    assert long_lived.fetched() == 1

    pid = env["docs"][0]["productIds"][0]
    for ev in ("req/C", "req/D"):
        assert _request(env, [pid], event_id=ev).status_code == 200
    clock[0] = NOW
    short_lived = Ticking(120)          # 120 s less a 60 s margin: stale after 100 s
    _deliver(env, short_lived, clock=lambda: clock[0])
    assert short_lived.fetched() == 2
    assert {r.status for r in _rows(env)} == {"delivered"}


def test_basic_credentials_are_form_urlencoded_before_base64(env):
    """RFC 6749 section 2.3.1. A secret with '+' or '%' — or an id with ':' — must
    arrive intact at a server that decodes as the RFC says."""
    secret, cid = "a+b%2Fc d", "us:partner"
    assert _configure(env, recipient_client_secret=secret,
                      recipient_client_id=cid).status_code == 200
    assert _request(env, [env["docs"][0]["productIds"][0]]).status_code == 200
    t = FakeTransport()
    _deliver(env, t)
    raw = base64.b64decode(t.calls[0]["headers"]["Authorization"].split()[1]).decode()
    user, pw = raw.split(":", 1)
    assert (unquote_plus(user), unquote_plus(pw)) == (cid, secret)


# --- a 2xx is a 2xx -----------------------------------------------------------------------

def test_a_2xx_whose_body_failed_is_delivered_not_resent(env):
    _queued(env)

    class StalledBody(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == EVENTS_URL:
                self.calls.append({"url": url})
                return TransportResponse(200, b"", False, "timeout")
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)
    _deliver(env, StalledBody())
    (row,) = _rows(env)
    assert row.status == "delivered"


def test_a_token_body_that_failed_is_retried(env):
    _queued(env)

    class StalledToken(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == TOKEN_URL:
                return TransportResponse(200, b"", False, "timeout")
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)
    _deliver(env, StalledToken())
    (row,) = _rows(env)
    assert row.status == "pending"
    assert row.last_error_class == "token_response_incomplete"


# --- 72 hours -----------------------------------------------------------------------------

def test_an_answer_not_delivered_within_72_hours_is_abandoned_unsent(env):
    _queued(env)
    t = FakeTransport()
    _deliver(env, t, now=ACCEPTED_AT + timedelta(hours=72, seconds=1))
    assert t.calls == []
    (row,) = _rows(env)
    assert row.status == "dead" and row.last_error_class == "abandoned_after_72h"
    item = env["client"].get("/pact/outbox", params={"status": "dead_letter"},
                             headers=env["hdr"]).json()["items"][0]
    assert item["abandoned"] is True


def test_up_to_72_hours_it_is_still_sent(env):
    _queued(env)
    _deliver(env, FakeTransport(), now=ACCEPTED_AT + timedelta(hours=72))
    assert _rows(env)[0].status == "delivered"


def test_a_requeue_re_arms_the_72_hour_window(env, monkeypatch):
    from app.services import pact_outbound as O
    _queued(env)
    late = ACCEPTED_AT + timedelta(hours=80)
    _deliver(env, FakeTransport(), now=late)
    (row,) = _rows(env)
    assert row.status == "dead"
    monkeypatch.setattr(O, "utcnow", lambda: late)       # the admin requeues at 80 h
    assert env["client"].post(f"/pact/outbox/{row.id}/requeue",
                              headers=env["hdr"]).status_code == 200
    assert _rows(env)[0].abandon_after == \
        (late + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _deliver(env, FakeTransport(), now=late + timedelta(seconds=1))
    assert _rows(env)[0].status == "delivered"


def test_a_row_without_a_window_falls_back_to_acceptance_not_to_no_limit(env):
    _queued(env)
    env["db"].query(PactOutboundEvent).update({PactOutboundEvent.abandon_after: None})
    env["db"].commit()
    t = FakeTransport()
    _deliver(env, t, now=ACCEPTED_AT + timedelta(hours=73))
    assert t.calls == [] and _rows(env)[0].status == "dead"


# --- key rotation ---------------------------------------------------------------------------

def test_the_worker_reencrypts_a_secret_so_the_old_key_can_be_retired(env, monkeypatch):
    _queued(env)
    k2 = Fernet.generate_key().decode()
    monkeypatch.setenv(KEY_ENV_VAR, f"{k2},{KEY}")
    _deliver(env, FakeTransport(events=(503,)))          # a use, under the rotated list
    env["db"].expire_all()
    (ep,) = env["db"].query(PactRecipientEndpoint).all()
    assert Fernet(k2.encode()).decrypt(ep.client_secret_ciphertext.encode()).decode() \
        == SECRET
    monkeypatch.setenv(KEY_ENV_VAR, k2)                  # retire the old key
    _deliver(env, FakeTransport(), now=NOW + timedelta(minutes=2))
    assert _rows(env)[0].status == "delivered"


def test_the_rotation_script_reencrypts_every_secret(env, monkeypatch, capsys):
    from scripts.rotate_pact_secrets import main
    assert _configure(env).status_code == 200            # no traffic at all
    k2 = Fernet.generate_key().decode()
    monkeypatch.setenv(KEY_ENV_VAR, f"{k2},{KEY}")
    assert main([], session_factory=env["Session"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rotated"] == 1 and out["undecryptable_ids"] == []
    assert SECRET not in json.dumps(out)
    env["db"].expire_all()
    (ep,) = env["db"].query(PactRecipientEndpoint).all()
    assert Fernet(k2.encode()).decrypt(ep.client_secret_ciphertext.encode()).decode() \
        == SECRET
    assert main([], session_factory=env["Session"]) == 0     # idempotent
    assert json.loads(capsys.readouterr().out)["already_current"] == 1


# --- a resend ---------------------------------------------------------------------------------

def test_a_resend_of_a_dead_lettered_request_re_arms_the_same_answer(env):
    row = _queued(env)
    _deliver(env, FakeTransport(events=(410,)))
    assert _rows(env)[0].status == "failed"
    r = _request(env, [env["docs"][0]["productIds"][0]])
    assert r.status_code == 200
    (again,) = _rows(env)
    assert again.status == "pending" and again.event_id == row.event_id
    t = FakeTransport()
    _deliver(env, t, now=NOW + timedelta(minutes=1))
    assert len(t.event_calls()) == 1 and _rows(env)[0].status == "delivered"
    assert json.loads(t.event_calls()[0]["body"])["id"] == row.event_id


def test_a_resend_of_a_delivered_request_sends_nothing_again(env):
    _queued(env)
    _deliver(env, FakeTransport())
    assert _request(env, [env["docs"][0]["productIds"][0]]).status_code == 200
    t = FakeTransport()
    _deliver(env, t, now=NOW + timedelta(minutes=1))
    assert t.calls == [] and _rows(env)[0].status == "delivered"


# --- a suspended organisation -----------------------------------------------------------------
# `POST /organisations/revoke_key` is the tenant's kill switch (#121). A revoked tenant is
# presumed compromised, and whoever held admin could have pointed a partner's recipient
# endpoint anywhere, so the worker must not send that tenant's footprints. Revocation is a
# SUSPENSION, so its answers are HELD — not failed, not retried — until it is lifted or the
# 72 hours of section 5.8 run out.

def test_a_revoked_organisation_s_answer_is_held_and_nothing_is_sent(env):
    _queued(env)
    _revoke_org(env)
    t = FakeTransport()
    summary = _deliver(env, t)
    assert t.calls == []
    assert summary["held"] == 1 and summary["attempted"] == 0
    (row,) = _rows(env)
    assert row.status == "pending"
    assert row.last_error_class == "organisation_revoked"
    assert row.next_attempt_at == "2027-03-01T12:15:00Z"
    # Nothing was attempted, so nothing says it was: no attempt row, no attempt counted.
    assert _attempts(env, row.id) == []
    assert row.attempt_count == 0 and row.last_attempt_at is None


def test_lifting_the_revocation_releases_the_held_answer_with_its_full_budget(env):
    _queued(env)
    _revoke_org(env)
    for minutes in (0, 15, 30, 45):                      # held four times over an hour
        _deliver(env, FakeTransport(), now=NOW + timedelta(minutes=minutes))
    _restore_org(env)
    t = FakeTransport(events=(503,))
    _deliver(env, t, now=NOW + timedelta(minutes=60))
    (row,) = _rows(env)
    assert len(t.event_calls()) == 1
    # The first real attempt is attempt 1, retried on the FIRST backoff step: the hold
    # consumed none of the eight.
    assert row.status == "pending" and row.attempt_count == 1
    assert row.next_attempt_at == "2027-03-01T13:01:00Z"
    assert [a.attempt_no for a in _attempts(env, row.id)] == [1]
    _deliver(env, FakeTransport(), now=NOW + timedelta(minutes=61))
    assert _rows(env)[0].status == "delivered"


def test_a_held_answer_is_still_abandoned_72_hours_after_acceptance(env):
    _queued(env)
    _revoke_org(env)
    t = FakeTransport()
    _deliver(env, t, now=ACCEPTED_AT + timedelta(hours=71))
    assert _rows(env)[0].status == "pending"
    _deliver(env, t, now=ACCEPTED_AT + timedelta(hours=72, seconds=1))
    assert t.calls == []
    (row,) = _rows(env)
    assert row.status == "dead" and row.last_error_class == "abandoned_after_72h"
    assert "revoke" in row.last_error                     # why it never went
    _restore_org(env)
    item = env["client"].get("/pact/outbox", headers=env["hdr"]).json()["items"][0]
    assert item["abandoned"] is True and item["held"] is False


def test_a_hold_never_pushes_the_next_check_past_the_72_hour_window(env):
    """Lifted five minutes before the deadline, the answer still goes at the deadline."""
    _queued(env)
    _revoke_org(env)
    _deliver(env, FakeTransport(), now=ACCEPTED_AT + timedelta(hours=71, minutes=50))
    _restore_org(env)
    t = FakeTransport()
    _deliver(env, t, now=ACCEPTED_AT + timedelta(hours=72))
    assert len(t.event_calls()) == 1 and _rows(env)[0].status == "delivered"


def test_the_outbox_says_why_an_answer_is_held(env):
    _queued(env)
    _revoke_org(env)
    _deliver(env, FakeTransport())
    _restore_org(env)          # the admin can read again; the worker has not run since
    item = env["client"].get("/pact/outbox", headers=env["hdr"]).json()["items"][0]
    assert item["status"] == "pending" and item["held"] is True
    assert item["dead_letter"] is False
    assert item["last_error_class"] == "organisation_revoked"
    assert "/organisations/revoke_key" in item["last_error"]
    assert item["attempts"] == [] and item["attempt_count"] == 0


def test_a_live_organisation_s_partner_still_gets_its_answer_in_the_same_run(env):
    _queued(env)
    other = _second_tenant(env)
    assert _request(other, [other["docs"][0]["productIds"][0]]).status_code == 200
    _revoke_org(env)
    t = FakeTransport()
    summary = _deliver(env, t)
    assert summary["delivered"] == 1 and summary["held"] == 1
    (sent,) = t.event_calls()
    status = {r.organisation_id: r.status for r in _rows(env)}
    assert sorted(status.values()) == ["delivered", "pending"]
    held_org = next(o for o, s in status.items() if s == "pending")
    assert held_org == env["db"].query(PactClient).filter(
        PactClient.client_id == env["creds"]["client_id"]).one().organisation_id
    assert json.loads(sent["body"])["data"]["pfs"][0]["id"] == other["docs"][0]["id"]

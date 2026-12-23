"""A token endpoint that answers 4xx has a URL or credentials to fix: no event was refused.

The worker fetches a client-credentials token from the partner's configured `token_url`
before it sends anything. Only 400 and 401 there were read as configuration
(`credentials_rejected`). Every other 4xx — a 404 or 405 from a token_url with a mistyped
path, the commonest misconfiguration of all, or a 403 or 410 — went through the EVENT
stage's classification: `permanent`, so the row became `failed`, which says "the partner
refused THIS event" and is never revived by a read. But the token is fetched per
recipient, not per event, and no event had been sent. Once the admin corrected
`token_url`, every notice the bad URL had touched stayed dead until each was found and
requeued by hand (pact-2) — the failure #143 removed for a 2xx answer without a token.

Now a 4xx at the token stage other than 408 and 429 (which are retried) is
configuration: `undeliverable`, `credentials_rejected` for 400 and 401 and
`token_endpoint_refused` for the rest, its reason naming the PUT that fixes it, and
revived like any `undeliverable` row once the endpoint is configured anew. A 4xx from the
EVENTS endpoint still means the partner refused the event: `failed`. A token is fetched
before the event is sent, except the fresh one asked for after the events endpoint's 401:
a reason for that one says the event was sent and answered 401, and not sent again.
"""
import json
from datetime import timedelta

import pytest

from app.services import pact_outbound as O
from app.services.outbound_http import TransportResponse
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, NOW, TOKEN_URL, FakeTransport, env, _attempts, _configure, _deliver,
    _queued, _request, _rows,
)
from tests.test_pact_published_event import _get
from tests.test_pact_refused_notice import _held_notice, _state
from tests.test_pact_token_response_is_configuration import FIXED, Partner, _issuing

WRONG = "https://partner.example/wrong/token"        # a mistyped path: nothing is there
LATER = NOW + timedelta(minutes=5)
PUT = "(PUT /pact/clients/{client_id}/recipient)"


ONCE_IT_DOES = ("once it does, or token_url is corrected, re-save the endpoint (PUT "
                "/pact/clients/{client_id}/recipient) and requeue the row (POST "
                "/pact/outbox/{id}/requeue); a notice is also revived by the partner's "
                "next read after the re-save")


def _refused_by(code, token_url=WRONG):
    return Partner(b"<html>Not here</html>" if code == 404 else b"", token_url=token_url,
                   token_status=code)


def _reason(code, unsent="so the event was not sent"):
    """A 403 is seldom a wrong URL: the partner forbids our client, or where we call from."""
    if code == 403:
        return (f"token endpoint answered 403, {unsent}: the partner must allow this "
                f"client (or the address it calls from); {ONCE_IT_DOES}")
    return f"token endpoint answered {code}, {unsent}: correct this partner's token_url {PUT}"


@pytest.mark.parametrize("code", [403, 404, 405, 410])
def test_a_4xx_from_the_token_endpoint_is_undeliverable_and_revived_once_reconfigured(
        env, monkeypatch, code):
    assert _configure(env, token_url=WRONG).status_code == 200
    d0, n, row = _held_notice(env)
    t = _refused_by(code)
    s = _deliver(env, t)
    assert (s["undeliverable"], s["failed"], s["retry_scheduled"]) == (1, 0, 0)
    died = _state(env, row.id)
    assert (died["status"], died["last_error_class"], died["last_status_code"]) == (
        "undeliverable", "token_endpoint_refused", code)
    assert died["last_error"] == _reason(code)
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.outcome, a.status_code, a.error_class) == (
        "token", "configuration", code, "token_endpoint_refused")
    assert [c["url"] for c in t.calls] == [WRONG]                # nothing reached EVENTS_URL
    # Wanted again before anything is fixed: left as it is, and not sent for nothing.
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died
    # The admin corrects token_url; the partner reads again: revived, then delivered.
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, token_url=FIXED).status_code == 200
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id)["status"] == "pending"
    ok = _issuing(token_url=FIXED)
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.calls] == [FIXED, EVENTS_URL]


@pytest.mark.parametrize("code", [400, 401])
def test_a_400_or_401_from_the_token_endpoint_names_the_credentials_and_the_fix(env, code):
    row = _queued(env)
    t = Partner(json.dumps({"error": "invalid_client"}).encode(), token_status=code)
    assert _deliver(env, t)["undeliverable"] == 1
    (row,) = _rows(env)
    assert (row.status, row.last_error_class, row.last_status_code) == (
        "undeliverable", "credentials_rejected", code)
    assert row.last_error == (
        f"token endpoint answered {code}: it refuses the client credentials configured "
        f"for it, so the event was not sent: correct recipient_client_id and "
        f"recipient_client_secret, or token_url {PUT}")
    assert [c["url"] for c in t.calls] == [TOKEN_URL]


def test_an_answer_refused_at_the_token_stage_goes_after_the_fix_and_a_requeue(
        env, monkeypatch):
    row = _queued(env)                                           # a RequestFulfilledEvent
    _deliver(env, Partner(b"", token_status=404))
    assert _rows(env)[0].status == "undeliverable"
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, token_url=FIXED).status_code == 200
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    ok = _issuing(token_url=FIXED)
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.calls] == [FIXED, EVENTS_URL]


@pytest.mark.parametrize("kind", ["answer", "notice"])
def test_a_403_names_the_partner_and_doing_what_it_says_delivers_the_row(
        env, monkeypatch, kind):
    """A 403 from a token endpoint at the right URL: the partner forbids our client, or
    the address we call from. The reason said "correct this partner's token_url", which
    is the one thing not wrong. It says the partner must allow us, and what releases the
    row once it has: a re-save and a requeue, token_url unchanged."""
    assert _configure(env).status_code == 200
    if kind == "answer":
        assert _request(env, [env["docs"][0]["productIds"][0]]).status_code == 200
        (row,) = _rows(env)
    else:
        _d0, _n, row = _held_notice(env)
    assert _deliver(env, _refused_by(403, token_url=TOKEN_URL))["undeliverable"] == 1
    died = _state(env, row.id)
    assert (died["last_error_class"], died["last_error"]) == (
        "token_endpoint_refused", _reason(403))
    monkeypatch.setattr(O, "utcnow", lambda: LATER)              # the partner allows us
    assert _configure(env).status_code == 200                    # "re-save the endpoint"
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text  # "requeue"
    ok = _issuing()
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.calls] == [TOKEN_URL, EVENTS_URL]


@pytest.mark.parametrize("code,status,error_class", [
    (408, "pending", "http_status"), (429, "pending", "http_status"),
    (500, "pending", "http_status"), (503, "pending", "http_status"),
])
def test_a_token_answer_worth_retrying_is_still_retried(env, code, status, error_class):
    _queued(env)
    t = Partner(b"", token_status=code)
    assert _deliver(env, t)["retry_scheduled"] == 1
    (row,) = _rows(env)
    assert (row.status, row.last_error_class, row.last_status_code) == (
        status, error_class, code)
    assert row.next_attempt_at == "2027-03-01T12:01:00Z"
    assert [c["url"] for c in t.calls] == [TOKEN_URL]


@pytest.mark.parametrize("code", [400, 403, 404, 405, 410, 422])
def test_a_4xx_from_the_events_endpoint_is_still_the_partner_refusing_the_event(env, code):
    """The other stage, unchanged: the token was issued, the event went, and the partner
    refused it. The same bytes would be refused again, so the row is `failed`."""
    assert _configure(env).status_code == 200
    d0, n, row = _held_notice(env)
    t = FakeTransport(events=(code,))
    assert _deliver(env, t)["failed"] == 1
    died = _state(env, row.id)
    assert (died["status"], died["last_error_class"], died["last_error"]) == (
        "failed", "http_status", f"event endpoint answered {code}")
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL]
    assert _configure(env).status_code == 200                    # a re-save changes nothing
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died
    assert _deliver(env, t, now=LATER)["attempted"] == 0


# --- the token fetched again after the events endpoint's 401: that event WAS sent -----------

class RefusedOnRefetch(FakeTransport):
    """The token endpoint issues one token, then answers every later request with
    `refetch` (status, body). The events endpoint answers `events` in turn, the last one
    for ever: the partner stops accepting our token after the first event."""

    def __init__(self, refetch, events=(200, 401)):
        super().__init__(events=events)
        self.refetch = refetch

    def post(self, url, *, headers, body, connect_ip):
        if url == TOKEN_URL and any(c["url"] == TOKEN_URL for c in self.calls):
            self.calls.append({"url": url, "headers": dict(headers), "body": body,
                               "connect_ip": connect_ip})
            return TransportResponse(*self.refetch, False)
        return super().post(url, headers=headers, body=body, connect_ip=connect_ip)


AFTER_401 = "events endpoint answered 401, so a fresh token was requested: "
HTML = b"<html>Sign in</html>"
REFETCH = {
    "credentials": ((401, b""), "credentials_rejected",
                    "token endpoint answered 401: it refuses the client credentials "
                    "configured for it, so the event was not sent again: correct "
                    f"recipient_client_id and recipient_client_secret, or token_url {PUT}"),
    "not-found": ((404, b""), "token_endpoint_refused",
                  "token endpoint answered 404, so the event was not sent again: correct "
                  f"this partner's token_url {PUT}"),
    "forbidden": ((403, b""), "token_endpoint_refused",
                  _reason(403, "so the event was not sent again")),
    "no-token": ((200, HTML), "token_response_invalid",
                 f"token endpoint answered 200 with no Content-Type and {len(HTML)} "
                 "bytes, not JSON; it issued no bearer token, so the event was not sent "
                 f"again: correct this partner's token_url {PUT}"),
}


@pytest.mark.parametrize("refetch,error_class,reason", list(REFETCH.values()),
                         ids=list(REFETCH))
def test_a_refused_token_after_a_401_never_says_the_event_was_not_sent(
        env, refetch, error_class, reason):
    """Two answers in one run. The first goes under a fresh token, which the run caches;
    the second is SENT under it, the events endpoint answers 401, and the token endpoint
    refuses the fresh token asked for. That event reached the partner: its reason said
    "no event was sent", and nothing else on the row says one was."""
    assert _configure(env).status_code == 200
    pid = env["docs"][0]["productIds"][0]
    for ev in ("req/1", "req/2"):
        assert _request(env, [pid], event_id=ev).status_code == 200
    t = RefusedOnRefetch(refetch)
    s = _deliver(env, t)
    assert (s["delivered"], s["undeliverable"]) == (1, 1)
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL, EVENTS_URL, TOKEN_URL]
    second = _rows(env)[1]
    assert (second.status, second.last_error_class, second.last_status_code) == (
        "undeliverable", error_class, refetch[0])
    assert second.last_error == AFTER_401 + reason
    (a,) = _attempts(env, second.id)
    assert (a.stage, a.outcome, a.detail) == ("token", "configuration", second.last_error)


@pytest.mark.parametrize("refetch,status,reason", [
    ((404, b""), "undeliverable", REFETCH["not-found"][2]),
    ((503, b""), "pending", "token endpoint answered 503"),
], ids=["refused", "retried"])
def test_a_token_fetched_again_after_a_401_to_a_fresh_one_says_so_too(
        env, refetch, status, reason):
    """Nothing cached: the token is fetched, the event sent and answered 401, and the
    fresh token asked for is refused or fails. Whatever the outcome, the reason says the
    events endpoint answered 401 first."""
    _queued(env)
    t = RefusedOnRefetch(refetch, events=(401,))
    _deliver(env, t)
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL, TOKEN_URL]
    (row,) = _rows(env)
    assert (row.status, row.last_error) == (status, AFTER_401 + reason)

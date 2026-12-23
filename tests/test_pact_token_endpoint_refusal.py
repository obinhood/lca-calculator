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
EVENTS endpoint still means the partner refused the event: `failed`.
"""
import json
from datetime import timedelta

import pytest

from app.services import pact_outbound as O
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, NOW, TOKEN_URL, FakeTransport, env, _attempts, _configure, _deliver,
    _queued, _rows,
)
from tests.test_pact_published_event import _get
from tests.test_pact_refused_notice import _held_notice, _state
from tests.test_pact_token_response_is_configuration import FIXED, Partner, _issuing

WRONG = "https://partner.example/wrong/token"        # a mistyped path: nothing is there
LATER = NOW + timedelta(minutes=5)
PUT = "(PUT /pact/clients/{client_id}/recipient)"


def _refused_by(code):
    return Partner(b"<html>Not here</html>" if code == 404 else b"", token_url=WRONG,
                   token_status=code)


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
    assert died["last_error"] == (
        f"token endpoint answered {code}, so no event was sent: correct this partner's "
        f"token_url {PUT}")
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
        f"for it, so no event was sent: correct recipient_client_id and "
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

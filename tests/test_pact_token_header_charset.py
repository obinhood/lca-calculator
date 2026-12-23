"""A token the Authorization header cannot carry is refused where it is read, not sent.

The worker sends the partner's token as `Authorization: Bearer <token>`. Before, nothing
checked that the token could be written there, and what happened depended on the
character, never on what was wrong:

  a line break      http.client refused the header, the transport reported it as
                    `transport_error`, and the event was retried until it died —
                    "event request failed: transport_error", with nothing to fix
  CRLF + space      WENT OUT, as an obsolete folded header the partner must reject
  a space           went out as `Bearer a b`, which no parser reads as one credential
  past Latin-1      `destination_refused`, blaming the EVENT URL for the token

Now each is `token_response_invalid`: configuration, the row undeliverable, nothing sent,
the reason naming what the token held (never the token) and what releases the row once
the partner issues tokens that can be sent: a re-save of the endpoint and a requeue (a
notice is also revived by the partner's next read after the re-save). The reason used to
say a re-PUT alone released it, which released nothing (pact-3). A visible-ASCII token outside
RFC 6750's narrower b64token still goes: refusing one a partner's server accepts would
stop deliveries that work. The worker really runs, and one test sends its event leg
through the production transport to a local TLS listener.
"""
import json
import logging
from datetime import timedelta

import pytest

from app.services import pact_outbound as O
from app.services.outbound_http import TransportResponse
from app.services.pact_tokens import TokenResponseUnusable, read_token_response
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, NOW, TOKEN_URL, env, _attempts, _configure, _deliver, _queued, _rows,
)
from tests.test_pact_published_event import _get
from tests.test_pact_refused_notice import _held_notice, _state
from tests.test_pact_token_response_is_configuration import Partner, _everything_stored
from tests.test_pact_transport import HOST, _transport, cert, server  # noqa: F401

TOK = "tok-sentinel-9c2a"                   # inside every bad token: must never be recorded
LATER = NOW + timedelta(minutes=5)
FIX = ("it issued a token that cannot be sent, so the event was not sent: the partner's "
       "token endpoint must issue visible-ASCII tokens (RFC 6750 section 2.1); once it "
       "does, or token_url is corrected, re-save the endpoint (PUT "
       "/pact/clients/{client_id}/recipient) and requeue the row (POST "
       "/pact/outbox/{id}/requeue); a notice is also revived by the partner's next read "
       "after the re-save")

BAD = {
    "crlf-then-header": (f"{TOK}\r\nX-Injected: 1", "a line break and a space"),
    "trailing-newline": (f"{TOK}\n", "a line break"),
    "folded": (f"{TOK}\r\n X-Folded: 1", "a line break and a space"),
    "tab": (f"{TOK}\tx", "a control character"),
    "nul": (f"{TOK}\x00", "a control character"),
    "del": (f"{TOK}\x7f", "a control character"),
    "space": (f"{TOK} x", "a space"),
    "latin-1": (f"{TOK}\u00f6", "a character outside ASCII"),
    "past-latin-1": (f"{TOK}\u20ac", "a character outside ASCII"),
}


def _body(token):
    return json.dumps({"access_token": token, "token_type": "Bearer"}).encode()


@pytest.mark.parametrize("token,held", list(BAD.values()), ids=list(BAD))
def test_a_token_no_header_can_carry_is_undeliverable_and_nothing_is_sent(
        env, caplog, token, held):
    row = _queued(env)
    t = Partner(_body(token), content_type="application/json")
    with caplog.at_level(logging.DEBUG):
        s = _deliver(env, t)
    assert (s["undeliverable"], s["retry_scheduled"], s["failed"]) == (1, 0, 0)
    (row,) = _rows(env)
    assert (row.status, row.last_error_class, row.last_status_code) == (
        "undeliverable", "token_response_invalid", 200)
    assert row.closed_at == O.iso(NOW) and row.next_attempt_at is None
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.outcome, a.status_code, a.error_class) == (
        "token", "configuration", 200, "token_response_invalid")
    assert [c["url"] for c in t.calls] == [TOKEN_URL]            # the event never went
    want = (f"token endpoint answered 200 with application/json and {len(_body(token))} "
            f"bytes, an access_token holding {held}, which no Authorization header can "
            f"carry; {FIX}")
    assert row.last_error == want
    # Nothing of the token anywhere: the row, its attempt, the outbox view, every table,
    # and every log record WHOLE (caplog.text omits the structured fields).
    logged = "\n".join(repr(vars(r)) for r in caplog.records)
    assert "'last_error_class': 'token_response_invalid'" in logged    # sees the fields
    view = env["client"].get("/pact/outbox", headers=env["hdr"]).text
    for where in (row.last_error, a.detail, view, _everything_stored(env), logged):
        assert TOK not in where


@pytest.mark.parametrize("token", [
    'a!b"c,d;e#f$%&\'()*:<>?@[]^`{|}=',                       # visible, not b64token
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln-_",              # a JWT
    "x" * 4096,
], ids=["visible-ascii", "jwt", "long"])
def test_a_visible_ascii_token_is_sent_as_it_was_issued(env, token):
    _queued(env)
    t = Partner(_body(token))
    assert _deliver(env, t)["delivered"] == 1
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL]
    assert t.calls[1]["headers"]["Authorization"] == f"Bearer {token}"


# --- through the production transport: the partner hears nothing --------------------------

class _RealEventLeg:
    """Token endpoint scripted; the event leg goes through the real HttpsTransport to a
    local TLS listener, so http.client's own header rules would run on the token."""

    def __init__(self, token, real, port):
        self.token, self.real, self.port, self.calls = token, real, port, []

    def post(self, url, *, headers, body, connect_ip):
        self.calls.append(url)
        if url == TOKEN_URL:
            return TransportResponse(200, _body(self.token), False)
        return self.real.post(f"https://{HOST}:{self.port}/3/events", headers=headers,
                              body=body, connect_ip="127.0.0.1")


@pytest.mark.parametrize("name", ["crlf-then-header", "folded", "space", "past-latin-1"])
def test_through_the_real_transport_the_partner_receives_nothing(env, cert, server, name):
    port, seen = server(lambda s: s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))
    _queued(env)
    t = _RealEventLeg(BAD[name][0], _transport(cert), port)
    _deliver(env, t)
    (row,) = _rows(env)
    # Before: transport_error retried for ever, a malformed request delivered, or the
    # event URL blamed — never the token.
    assert (row.status, row.last_error_class) == ("undeliverable", "token_response_invalid")
    assert t.calls == [TOKEN_URL] and seen["heads"] == []


# --- released as the reason says, once the partner issues tokens that can be sent ---------

@pytest.mark.parametrize("kind", ["answer", "notice"])
def test_doing_exactly_what_the_reason_says_delivers_the_row(env, monkeypatch, kind):
    """Re-save the endpoint, requeue the row, and the next run sends it. The reason used
    to promise that the re-PUT alone released the row; it released nothing, and an answer
    the partner already had a 200 for would never be asked for again."""
    if kind == "answer":
        _queued(env)                                         # a RequestFulfilledEvent
        (row,) = _rows(env)
    else:
        assert _configure(env).status_code == 200
        _d0, _n, row = _held_notice(env)
    assert _deliver(env, Partner(_body(BAD["space"][0])))["undeliverable"] == 1
    died = _state(env, row.id)
    assert died["last_error"].endswith(FIX)
    assert "again to release what it held" not in died["last_error"]
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env).status_code == 200                # "re-save the endpoint"
    assert _state(env, row.id) == died                       # which alone moves nothing
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text  # "requeue"
    ok = Partner(_body("fixed-token"))
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert ok.calls[1]["headers"]["Authorization"] == "Bearer fixed-token"


def test_a_held_notice_is_revived_by_a_read_after_a_re_save_and_then_delivered(
        env, monkeypatch):
    assert _configure(env).status_code == 200
    d0, _n, row = _held_notice(env)
    assert _deliver(env, Partner(_body(BAD["crlf-then-header"][0])))["undeliverable"] == 1
    died = _state(env, row.id)
    assert died["last_error"].endswith(FIX)
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env).status_code == 200        # the same settings, saved again
    assert _get(env, env["creds"], d0).status_code == 200            # wanted: revived
    assert _state(env, row.id)["status"] == "pending"
    ok = Partner(_body("fixed-token"))
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert ok.calls[1]["headers"]["Authorization"] == "Bearer fixed-token"


def test_the_reason_names_every_kind_the_token_holds_and_nothing_of_it():
    resp = TransportResponse(200, _body(f"{TOK}\r\n\u20ac\x01 "), False)
    with pytest.raises(TokenResponseUnusable) as e:
        read_token_response(resp)
    assert e.value.unsendable is True
    assert e.value.missing == (
        "an access_token holding a line break and a control character and a space and a "
        "character outside ASCII, which no Authorization header can carry")
    with pytest.raises(TokenResponseUnusable) as e:
        read_token_response(TransportResponse(200, b"<html>", False))
    assert e.value.unsendable is False                       # the old remedy still applies

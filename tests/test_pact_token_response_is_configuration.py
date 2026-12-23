"""A token endpoint that answers 2xx without a usable token has a URL to fix, not an event
it refused.

The worker fetches a client-credentials token from the partner's configured `token_url`
before it sends anything. A 2xx answer with no usable bearer token — an HTML login page
because `token_url` names the partner's website, JSON with no `access_token`, a
`token_type` other than bearer, a body over the size cap — was `permanent`, so the row
became `failed`, and `failed` means "the partner refused THIS event": `pact_holdings._queue`
never revives it. But the token is fetched per recipient, not per event; nothing in that
answer refuses the event. Once the admin corrected `token_url`, every notice the bad URL
had touched stayed dead until each was found and requeued by hand.

Now it is CONFIGURATION: `undeliverable`, `token_response_invalid`, revived like any
`undeliverable` row once the endpoint has been re-saved since its attempt. What the admin
needs is recorded — the status, the media type, the length and what was missing — and the
body, which could carry anything, never is; nor is a token. A body that FAILED to arrive
(`token_response_incomplete`) is still retried. Here the worker really runs, against a
fake partner.
"""
import json
import logging
from datetime import timedelta

import pytest

from app.database import Base
from app.models import PactOutboundEvent
from app.services import pact_outbound as O
from app.services.outbound_http import TransportResponse
from app.services.pact_tokens import MAX_TOKEN_LIFETIME_SECONDS, read_token_response
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, ISSUED_TOKEN, NOW, SECRET, TOKEN_URL, FakeTransport, env, _attempts,
    _configure, _deliver, _public, _queued, _rows,
)
from tests.test_pact_published_event import _get
from tests.test_pact_refused_notice import _held_notice, _state
from tests.test_pact_transport import HOST, _transport, cert, server  # noqa: F401

WEBSITE = "https://partner.example/login"            # what the admin typed as token_url
FIXED = "https://auth.partner.example/auth/token"    # the partner's real token endpoint
SENTINEL = "SENTINEL-in-the-body-6b1e"
HTML = f"<!doctype html><html><body>Sign in {SENTINEL}</body></html>".encode()
CAP = 64 * 1024
LATER = NOW + timedelta(minutes=5)                   # after the row closed at NOW
FIX = ("it issued no bearer token, so the event was not sent: correct this partner's "
       "token_url (PUT /pact/clients/{client_id}/recipient)")


class Partner(FakeTransport):
    """FakeTransport whose token endpoint is `token_url` and answers `token_status` with
    `token_body`, cut at the cap when `truncated`, carrying `content_type` if one is
    given — as the production transport reports a real partner's answer."""

    def __init__(self, token_body=HTML, *, token_url=TOKEN_URL, content_type=None,
                 truncated=False, **kw):
        super().__init__(token_body=token_body, **kw)
        self.token_url, self.content_type = token_url, content_type
        self.truncated = truncated

    def post(self, url, *, headers, body, connect_ip):
        if url != self.token_url:
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)
        self.calls.append({"url": url, "headers": dict(headers), "body": body,
                           "connect_ip": connect_ip})
        r = TransportResponse(self.token_status, self.token_body, self.truncated)
        return r._replace(content_type=self.content_type) if self.content_type else r


def _issuing(**kw):
    """A token endpoint at `kw['token_url']` that issues a usable token."""
    return Partner(json.dumps({"access_token": ISSUED_TOKEN,
                               "token_type": "Bearer"}).encode(), **kw)


def _everything_stored(env):
    """Every row of every table, as text: where a leaked body would land."""
    s = env["Session"]()
    try:
        return "\n".join(repr(row) for t in Base.metadata.sorted_tables
                         for row in s.execute(t.select()).all())
    finally:
        s.close()


# --- each unusable answer is configuration, and no event goes ---------------------------

SHAPES = {
    "html-page": (HTML, False, "not JSON"),
    "empty": (b"", False, "not JSON"),
    "not-utf8": (b"\xff\xfe{}", False, "not JSON"),
    "nested-past-the-parser": (b"[" * 50000, False, "not JSON"),     # was a crash
    "no-access-token": (b'{"token_type":"Bearer"}', False, "JSON with no access_token"),
    "array": (b"[]", False, "JSON with no access_token"),
    "null": (b"null", False, "JSON with no access_token"),
    "empty-token": (b'{"access_token":""}', False,
                    "an access_token that is empty or not a string"),
    "numeric-token": (b'{"access_token":42}', False,
                      "an access_token that is empty or not a string"),
    "mac-token-type": (b'{"access_token":"t","token_type":"mac"}', False,
                       "token_type 'mac', not bearer"),
    "over-the-cap": (b'{"access_token":"t","token_type":"Bearer"}', True,
                     "over the size cap"),
}


@pytest.mark.parametrize("body,truncated,missing", list(SHAPES.values()), ids=list(SHAPES))
def test_an_unusable_token_answer_is_undeliverable_and_sends_no_event(
        env, body, truncated, missing):
    _queued(env)
    t = Partner(body, truncated=truncated)
    s = _deliver(env, t)
    assert (s["undeliverable"], s["failed"], s["retry_scheduled"]) == (1, 0, 0)
    (row,) = _rows(env)
    assert (row.status, row.last_error_class, row.last_status_code) == (
        "undeliverable", "token_response_invalid", 200)
    assert row.closed_at == O.iso(NOW) and row.next_attempt_at is None
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.outcome, a.status_code, a.error_class) == (
        "token", "configuration", 200, "token_response_invalid")
    size = f"{'more than ' if truncated else ''}{len(body)} bytes"
    assert row.last_error == (f"token endpoint answered 200 with no Content-Type and "
                              f"{size}, {missing}; {FIX}")
    assert a.detail == row.last_error
    assert [c["url"] for c in t.calls] == [TOKEN_URL]          # no event was sent


@pytest.mark.parametrize("status", [200, 201, 203])
def test_the_detail_names_status_media_type_length_and_the_fix(env, status):
    _queued(env)
    _deliver(env, Partner(token_status=status, content_type="text/html; charset=UTF-8"))
    assert _rows(env)[0].last_error == (
        f"token endpoint answered {status} with text/html and {len(HTML)} bytes, "
        f"not JSON; {FIX}")


def test_an_answer_over_the_cap_says_more_than_the_cap(env):
    _queued(env)
    _deliver(env, Partner(b"x" * CAP, truncated=True, content_type="application/json"))
    assert _rows(env)[0].last_error == (
        f"token endpoint answered 200 with application/json and more than {CAP} bytes, "
        f"over the size cap; {FIX}")


@pytest.mark.parametrize("raw,shown", [
    ("text/html", "text/html"),
    ("TEXT/HTML; charset=UTF-8; secret=abc", "text/html"),
    ("application/problem+json", "application/problem+json"),
    (None, "no Content-Type"),
    ("  ", "no Content-Type"),
    ("text/html, application/json", "a Content-Type that does not parse (not recorded)"),
    ("t\u00e9xt/html", "a Content-Type that does not parse (not recorded)"),
    ("html", "a Content-Type that does not parse (not recorded)"),
    ("text/html\r\nX-Leak: 1", "a Content-Type that does not parse (not recorded)"),
    (b"text/html", "a Content-Type that does not parse (not recorded)"),
    ("a/" + "b" * 100, "a/" + "b" * 58 + " [truncated]"),
], ids=["plain", "parameters-dropped", "structured-suffix", "none", "blank", "two-joined",
        "non-ascii", "no-subtype", "header-injection", "bytes", "long"])
def test_a_content_type_is_reduced_to_type_and_subtype(raw, shown):
    from app.services.outbound_http import media_type
    assert media_type(raw) == shown


@pytest.mark.parametrize("ttype,shown", [
    ("MAC", "token_type 'MAC', not bearer"),
    ("DPoP", "token_type 'DPoP', not bearer"),
    ("x" * 30, f"token_type '{'x' * 20} [truncated]', not bearer"),
    ("Bearer extra", "a token_type that is not bearer (not recorded)"),
    ("it's\nhere", "a token_type that is not bearer (not recorded)"),
    (5, "a token_type that is not bearer (not recorded)"),
    ({"k": SENTINEL}, "a token_type that is not bearer (not recorded)"),
], ids=["MAC", "DPoP", "long", "two-words", "quote-and-newline", "number", "object"])
def test_a_token_type_is_shown_only_short_and_plain(env, ttype, shown):
    _queued(env)
    _deliver(env, Partner(json.dumps({"access_token": "t", "token_type": ttype}).encode()))
    (row,) = _rows(env)
    assert row.status == "undeliverable"
    assert f", {shown}; " in row.last_error, row.last_error


# --- what is never recorded ---------------------------------------------------------------

@pytest.mark.parametrize("content_type,shown", [
    (None, "no Content-Type"),
    (f"text/html; charset=utf-8; x={SENTINEL}", "text/html"),
], ids=["no-content-type", "sentinel-in-a-parameter"])
@pytest.mark.parametrize("body,truncated", [
    (HTML, False),
    (json.dumps({"access_token": SENTINEL, "token_type": "mac"}).encode(), False),
    (json.dumps({"token": SENTINEL, "error": SENTINEL}).encode(), False),
    (json.dumps({"access_token": "", "error_description": SENTINEL}).encode(), False),
    (json.dumps({"access_token": SENTINEL, "token_type": "Bearer"}).encode(), True),
], ids=["html-page", "token-with-mac-type", "no-access-token", "empty-token",
        "token-over-the-cap"])
def test_neither_the_body_nor_a_token_is_recorded_or_logged(
        env, caplog, body, truncated, content_type, shown):
    row = _queued(env)
    with caplog.at_level(logging.DEBUG):
        _deliver(env, Partner(body, truncated=truncated, content_type=content_type))
    st = _state(env, row.id)
    assert st["status"] == "undeliverable"
    assert st["last_error"].startswith(f"token endpoint answered 200 with {shown} and ")
    assert st["last_error"].endswith(FIX)
    view = env["client"].get("/pact/outbox", headers=env["hdr"]).text
    stored = _everything_stored(env)
    assert "token_response_invalid" in stored            # the dump does see the row
    # Every record whole: caplog.text renders the message alone, not the
    # extra={"fields": ...} this app logs with, so a body logged there would not show.
    logged = "\n".join(repr(vars(r)) for r in caplog.records)
    assert "'last_error_class': 'token_response_invalid'" in logged    # sees the fields
    for where in (st["last_error"], *(a.detail for a in _attempts(env, row.id)), view,
                  stored, logged):
        assert SENTINEL not in where and SECRET not in where


# --- revived once token_url is fixed, then delivered there ---------------------------------

def test_a_notice_is_revived_by_a_read_once_token_url_is_fixed_and_then_delivered(
        env, monkeypatch):
    assert _configure(env, token_url=WEBSITE).status_code == 200
    d0, n, row = _held_notice(env)
    t = Partner(token_url=WEBSITE)
    assert _deliver(env, t)["undeliverable"] == 1                # closed at NOW
    died = _state(env, row.id)
    assert (died["status"], died["last_error_class"]) == (
        "undeliverable", "token_response_invalid")
    # Wanted again BEFORE the fix: left exactly as it is, and not sent for nothing.
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died
    _deliver(env, t, now=NOW + timedelta(minutes=1))
    assert len(_attempts(env, row.id)) == 1
    # The admin reads what was wrong and re-PUTs the endpoint with the real token URL.
    assert "correct this partner's token_url" in died["last_error"]
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, token_url=FIXED).status_code == 200
    assert _state(env, row.id) == died                           # the PUT alone moves nothing
    assert _get(env, env["creds"], d0).status_code == 200        # wanted again: revived
    back = _state(env, row.id)
    assert (back["status"], back["attempt_count"], back["closed_at"]) == ("pending", 0, None)
    assert back["next_attempt_at"] == O.iso(LATER)
    ok = _issuing(token_url=FIXED)
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.calls] == [FIXED, EVENTS_URL]
    assert ok.calls[1]["headers"]["Authorization"] == f"Bearer {ISSUED_TOKEN}"
    env["db"].expire_all()
    assert ok.calls[1]["body"] == env["db"].get(PactOutboundEvent, row.id).payload.encode()
    assert [(a.stage, a.outcome, a.status_code) for a in _attempts(env, row.id)] == [
        ("token", "configuration", 200), ("event", "delivered", 200)]


def test_an_answer_goes_after_a_requeue_once_token_url_is_fixed(env, monkeypatch):
    row = _queued(env)                                           # a RequestFulfilledEvent
    _deliver(env, Partner())
    assert _rows(env)[0].status == "undeliverable"
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, token_url=FIXED).status_code == 200
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    ok = _issuing(token_url=FIXED)
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.calls] == [FIXED, EVENTS_URL]


def test_the_cron_script_exits_nonzero_and_counts_it_undeliverable(env, capsys):
    from scripts.deliver_pact_events import main
    _queued(env)
    assert main([], session_factory=env["Session"], transport=Partner(),
                resolver=_public, now=NOW) == 1
    out = json.loads(capsys.readouterr().out)
    assert (out["undeliverable"], out["failed"]) == (1, 0)


# --- what did not change -----------------------------------------------------------------

@pytest.mark.parametrize("partial", [b"", b'{"access_tok', HTML[:20]],
                         ids=["nothing", "half-json", "half-html"])
def test_a_token_body_that_failed_to_arrive_is_still_retried(env, partial):
    _queued(env)

    class Stalled(FakeTransport):
        def post(self, url, *, headers, body, connect_ip):
            if url == TOKEN_URL:
                self.calls.append({"url": url})
                return TransportResponse(200, partial, False, "timeout")
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)
    t = Stalled()
    assert _deliver(env, t)["retry_scheduled"] == 1
    (row,) = _rows(env)
    assert (row.status, row.last_error_class) == ("pending", "token_response_incomplete")
    assert row.next_attempt_at == "2027-03-01T12:01:00Z"
    assert row.last_error == "token endpoint answered 200 but its body failed (timeout)"
    assert t.event_calls() == []


@pytest.mark.parametrize("doc", [
    {"access_token": ISSUED_TOKEN, "token_type": "Bearer"},
    {"access_token": ISSUED_TOKEN, "token_type": "bearer"},
    {"access_token": ISSUED_TOKEN},
    {"access_token": ISSUED_TOKEN, "token_type": None},
    {"access_token": ISSUED_TOKEN, "token_type": "BEARER", "expires_in": 3600,
     "scope": "events", "refresh_token": "r"},
    {"access_token": ISSUED_TOKEN, "token_type": "Bearer", "expires_in": "soon"},
])
def test_a_usable_token_is_still_used(env, doc):
    _queued(env)
    t = FakeTransport(token_body=json.dumps(doc).encode())
    assert _deliver(env, t)["delivered"] == 1
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL]
    assert t.calls[1]["headers"]["Authorization"] == f"Bearer {ISSUED_TOKEN}"
    (row,) = _rows(env)
    assert (row.status, row.last_error_class) == ("delivered", None)


@pytest.mark.parametrize("expires_in,held_for", [
    ("Infinity", MAX_TOKEN_LIFETIME_SECONDS), ("1e400", MAX_TOKEN_LIFETIME_SECONDS),
    ("100000000000000000000", MAX_TOKEN_LIFETIME_SECONDS), ("-Infinity", 0),
    ("-5", 0), ("NaN", None), ("3600", 3600),
])
def test_an_expires_in_past_any_datetime_never_stops_the_run(env, expires_in, held_for):
    """An `expires_in` of Infinity, or a number too large to add to a datetime, raised
    OverflowError out of the run: every other partner's due notice went unsent, and the
    next run hit the same partner and stopped again. It is a usable token; past a year
    is the same as "for the run", since a token is held for one run only."""
    _queued(env)
    t = FakeTransport(token_body=('{"access_token": "%s", "token_type": "Bearer", '
                                  '"expires_in": %s}' % (ISSUED_TOKEN, expires_in)).encode())
    assert _deliver(env, t)["delivered"] == 1
    (row,) = _rows(env)
    assert (row.status, row.last_error_class) == ("delivered", None)
    r = TransportResponse(200, t.token_body, False)
    assert read_token_response(r) == (ISSUED_TOKEN, held_for)


@pytest.mark.parametrize("code,status", [(400, "undeliverable"), (401, "undeliverable"),
                                         (503, "pending"), (408, "pending"),
                                         (429, "pending"), (404, "undeliverable")])
def test_a_non_2xx_token_answer_is_classified(env, code, status):
    """A 4xx from the token endpoint is configuration, like an unusable 2xx: no event was
    sent, and the token is per recipient. It was `failed` — "the partner refused this
    event" — for any code but 400 and 401 (pact-2; test_pact_token_endpoint_refusal)."""
    _queued(env)
    _deliver(env, Partner(token_status=code))
    assert _rows(env)[0].status == status


# --- rows stored `failed` by an unusable token answer before this change -------------------

def test_a_row_failed_by_a_token_answer_before_this_change_is_requeued_by_hand(
        env, monkeypatch):
    """Left as stored (pact_delivery's docstring says why): a read never revives it, even
    after the fix. The admin finds it by its error class and requeues it."""
    assert _configure(env).status_code == 200
    d0, n, row = _held_notice(env)
    assert _deliver(env, FakeTransport(events=(404,)))["failed"] == 1
    s = env["Session"]()                    # what the old classification wrote
    s.query(PactOutboundEvent).filter_by(id=row.id).update({
        "last_status_code": 200, "last_error_class": "token_response_invalid",
        "last_error": "token endpoint answered 2xx without a usable bearer access_token"})
    s.commit()
    s.close()
    legacy = _state(env, row.id)
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, token_url=FIXED).status_code == 200
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == legacy                         # not revived by a read
    page = env["client"].get("/pact/outbox", params={"status": "failed"},
                             headers=env["hdr"]).json()
    assert [i["id"] for i in page["items"]
            if i["last_error_class"] == "token_response_invalid"] == [row.id]
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200, r.text
    ok = _issuing(token_url=FIXED)
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.calls] == [FIXED, EVENTS_URL]


# --- the production transport hands back the Content-Type, nothing else of the body -------

def test_the_real_transport_reports_the_content_type(cert, server):
    def page(s):
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                  b"Content-Length: " + str(len(HTML)).encode() + b"\r\n\r\n" + HTML)
    port, _ = server(page)
    r = _transport(cert).post(f"https://{HOST}:{port}/login", headers={}, body=b"x",
                              connect_ip="127.0.0.1")
    assert (r.status, r.content_type, r.body, r.location) == (
        200, "text/html; charset=utf-8", HTML, None)


def test_the_real_transport_reports_no_content_type_when_there_is_none(cert, server):
    def bare(s):
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
    port, _ = server(bare)
    r = _transport(cert).post(f"https://{HOST}:{port}/auth/token", headers={}, body=b"x",
                              connect_ip="127.0.0.1")
    assert (r.status, r.content_type) == (200, None)

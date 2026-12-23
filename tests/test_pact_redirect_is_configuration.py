"""A partner that redirects has a URL to fix, not an event it refused.

A 3xx at the token or the event stage was `permanent`, so the row became `failed`, and
`failed` means "the partner refused THIS event": `pact_holdings._queue` never revives it.
A partner whose endpoint moved (301/308), or sits behind a redirect (302/303/307), had
every notice filed as a refusal, and once the admin fixed the URL none came back; each
waited in the dead-letter queue for a hand requeue.

Now a 3xx is CONFIGURATION: `undeliverable`, `redirect_not_followed`, revived like any
`undeliverable` row once the endpoint has been re-saved since its attempt. It is still
never followed — that would carry the client secret or the bearer token to an address the
SSRF guard never vetted — and what the admin needs is recorded: the scheme and host of the
`Location`, never its path or query. Here the worker really runs, against a fake partner.
"""
import json
import logging
import time
from datetime import timedelta

import pytest

from app.models import PactOutboundEvent
from app.services import pact_outbound as O
from app.services.outbound_http import (MAX_REDIRECT_TARGET_CHARS, TransportResponse,
                                        redirect_target)
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    EVENTS_URL, NOW, SECRET, TOKEN_URL, FakeTransport, env, _attempts, _configure,
    _deliver, _public, _queued, _rows,
)
from tests.test_pact_published_event import _get, _published
from tests.test_pact_refused_notice import _held_notice, _state
from tests.test_pact_transport import HOST, _transport, cert, server  # noqa: F401

MOVED = "https://moved.partner.example"
MOVED_EVENTS = MOVED + "/3/events"
IN_QUERY = "sig-7Qx2-TOKEN-IN-THE-QUERY"
IN_PATH = "p-91fe-TOKEN-IN-THE-PATH"
LOCATION = f"{MOVED}:8443/{IN_PATH}/events?access_token={IN_QUERY}#frag"
REDIRECTS = [301, 302, 303, 307, 308]
LATER = NOW + timedelta(minutes=5)          # after the row closed at NOW


class Partner(FakeTransport):
    """FakeTransport whose 3xx answers carry a Location, as a real partner's would."""

    def __init__(self, events=(200,), token_status=200, location=LOCATION,
                 token_location=LOCATION):
        super().__init__(events=events, token_status=token_status)
        self.location, self.token_location = location, token_location

    def post(self, url, *, headers, body, connect_ip):
        r = super().post(url, headers=headers, body=body, connect_ip=connect_ip)
        if not 300 <= r.status <= 399:
            return r
        return r._replace(location=self.token_location if url == TOKEN_URL
                          else self.location)

    def sent_events(self):
        return [c for c in self.calls if c["url"] != TOKEN_URL]


def _only_configured_urls_were_called(t):
    """Not followed: nothing went anywhere but the two URLs the admin configured."""
    assert {c["url"] for c in t.calls} <= {TOKEN_URL, EVENTS_URL}
    assert not any("moved" in c["url"] for c in t.calls)


def _recorded(env, row_id):
    """Everywhere the redirect's description lands: the row, its attempts, the view."""
    row = _state(env, row_id)
    view = env["client"].get("/pact/outbox", headers=env["hdr"]).text
    return [row["last_error"], *(a.detail for a in _attempts(env, row_id)), view]


# --- the classification, at each stage -----------------------------------------------------

@pytest.mark.parametrize("code", REDIRECTS)
def test_a_redirect_at_the_event_stage_is_undeliverable_and_not_followed(env, code):
    row = _queued(env)
    t = Partner(events=(code,))
    s = _deliver(env, t)
    assert (s["undeliverable"], s["failed"], s["retry_scheduled"]) == (1, 0, 0)
    (row,) = _rows(env)
    assert (row.status, row.last_error_class, row.last_status_code) == (
        "undeliverable", "redirect_not_followed", code)
    assert row.closed_at == O.iso(NOW) and row.next_attempt_at is None
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.outcome, a.status_code, a.error_class) == (
        "event", "configuration", code, "redirect_not_followed")
    assert len(t.calls) == 2 and len(t.sent_events()) == 1     # token, event: no third
    _only_configured_urls_were_called(t)


@pytest.mark.parametrize("code", REDIRECTS)
def test_a_redirect_at_the_token_stage_is_undeliverable_and_sends_no_event(env, code):
    _queued(env)
    t = Partner(token_status=code)
    assert _deliver(env, t)["undeliverable"] == 1
    (row,) = _rows(env)
    assert (row.status, row.last_error_class, row.last_status_code) == (
        "undeliverable", "redirect_not_followed", code)
    (a,) = _attempts(env, row.id)
    assert (a.stage, a.outcome) == ("token", "configuration")
    assert [c["url"] for c in t.calls] == [TOKEN_URL]          # the secret went nowhere else
    assert "token_url" in row.last_error


# --- what is recorded, and what never is ----------------------------------------------------

@pytest.mark.parametrize("stage", ["event", "token"])
def test_the_target_is_recorded_as_scheme_and_host_never_path_or_query(env, stage, caplog):
    row = _queued(env)
    t = Partner(events=(308,)) if stage == "event" else Partner(token_status=308)
    with caplog.at_level(logging.DEBUG):
        _deliver(env, t)
    want = (f"{stage} endpoint answered 308 redirecting to "
            f"https://moved.partner.example:8443 (path and query not recorded)")
    recorded = _recorded(env, row.id)
    assert recorded[0].startswith(want), recorded[0]
    # Every log record WHOLE: caplog.text renders the message alone, not the
    # extra={"fields": ...} this app logs with, so a target logged there would not show.
    logged = "\n".join(repr(vars(r)) for r in caplog.records)
    assert "'last_error_class': 'redirect_not_followed'" in logged      # sees the fields
    for text in recorded + [logged]:
        for needle in (IN_QUERY, IN_PATH, "access_token", "frag", SECRET):
            assert needle not in (text or ""), (needle, text)


def test_a_default_port_is_not_shown_and_a_relative_location_names_the_same_host(env):
    row = _queued(env)
    _deliver(env, Partner(events=(301,), location=f"{MOVED}:443/x?{IN_QUERY}"))
    assert "redirecting to https://moved.partner.example (path" in _state(
        env, row.id)["last_error"]
    assert redirect_target(f"/v2/{IN_PATH}?t={IN_QUERY}", EVENTS_URL) == (
        "redirecting to https://partner.example (path and query not recorded)")
    assert redirect_target("http://plain.example:80/x", EVENTS_URL) == (
        "redirecting to http://plain.example (path and query not recorded)")
    assert redirect_target("https://user:pw@evil.example/x", EVENTS_URL) == (
        "redirecting to https://evil.example (path and query not recorded)")
    assert redirect_target("https://[2001:db8::1]:8443/x", EVENTS_URL) == (
        "redirecting to https://[2001:db8::1]:8443 (path and query not recorded)")


@pytest.mark.parametrize("location", [
    "https://[::1", "https://h.example:notaport/x", "https://h.example:99999/x",
    "javascript:alert(1)", "ftp://files.example/x", "https://bad host.example/x",
    "https://%65vil.example/x", "https://\u00e9.example/x",
    "https://a.example/x, https://b.example/y",          # two headers, joined
    "https://ok.example/\x00x",
])
def test_a_location_that_does_not_parse_is_said_so_and_none_of_it_recorded(env, location):
    row = _queued(env)
    _deliver(env, Partner(events=(302,), location=location))
    (row,) = _rows(env)
    assert (row.status, row.last_error_class) == ("undeliverable", "redirect_not_followed")
    assert row.last_error.startswith(
        "event endpoint answered 302 with a Location header that does not parse as an "
        "http(s) URL (not recorded)")
    for text in _recorded(env, row.id):
        for part in ("::1", "notaport", "99999", "alert", "files.example", "bad host",
                     "%65vil", "\u00e9", "a.example", "b.example", "ok.example"):
            assert part not in text, (part, text)


@pytest.mark.parametrize("location", [None, "", "   "])
def test_a_redirect_without_a_location_is_still_configuration_and_says_so(env, location):
    _queued(env)
    _deliver(env, Partner(events=(307,), location=location))
    (row,) = _rows(env)
    assert row.status == "undeliverable"
    assert row.last_error.startswith("event endpoint answered 307 with no Location header")


def test_a_test_double_without_a_location_attribute_still_works(env):
    """`TransportResponse.location` is new; a transport returning something without it is
    read as a redirect with no Location, not an error."""
    class Bare:
        status, body, truncated, body_error = 301, b"", False, None

    class Old(FakeTransport):
        def post(self, url, **kw):
            r = super().post(url, **kw)
            return Bare() if url == EVENTS_URL else r
    _queued(env)
    _deliver(env, Old())
    (row,) = _rows(env)
    assert row.status == "undeliverable" and "no Location header" in row.last_error


def test_a_long_host_is_truncated():
    long_host = "a" * 240 + ".example"
    out = redirect_target(f"https://{long_host}/x", EVENTS_URL)
    assert out == (f"redirecting to https://{long_host[:112]} [truncated] "
                   f"(path and query not recorded)")
    assert len("https://" + long_host[:112]) == MAX_REDIRECT_TARGET_CHARS


# --- revived once the endpoint is fixed, and not before ---------------------------------------

def test_a_redirected_notice_is_revived_by_a_read_once_the_endpoint_is_fixed(
        env, monkeypatch):
    assert _configure(env).status_code == 200                   # at ACCEPTED_AT, 11:59
    d0, n, row = _held_notice(env)
    t = Partner(events=(308,))
    assert _deliver(env, t)["undeliverable"] == 1               # closed at NOW
    died = _state(env, row.id)
    assert (died["status"], died["last_error_class"]) == (
        "undeliverable", "redirect_not_followed")
    # Wanted again BEFORE the fix: left exactly as it is, and not sent for nothing.
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died
    _deliver(env, t, now=NOW + timedelta(minutes=1))
    assert len(_attempts(env, row.id)) == 1
    # The admin reads where it pointed and re-PUTs the endpoint with the new URL.
    assert "https://moved.partner.example:8443" in died["last_error"]
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, events_url=MOVED_EVENTS).status_code == 200
    assert _state(env, row.id) == died                          # the PUT alone moves nothing
    assert _get(env, env["creds"], d0).status_code == 200       # wanted again: revived
    back = _state(env, row.id)
    assert (back["status"], back["attempt_count"], back["closed_at"]) == ("pending", 0, None)
    assert back["next_attempt_at"] == O.iso(LATER)
    ok = Partner()
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    (sent,) = ok.sent_events()
    assert sent["url"] == MOVED_EVENTS
    assert sent["body"] == t.sent_events()[0]["body"]           # the same notice, same bytes
    assert [(a.outcome, a.status_code) for a in _attempts(env, row.id)] == [
        ("configuration", 308), ("delivered", 200)]


def test_a_redirected_answer_goes_to_the_fixed_endpoint_after_a_requeue(env, monkeypatch):
    row = _queued(env)                                          # a RequestFulfilledEvent
    _deliver(env, Partner(events=(301,)))
    assert _rows(env)[0].status == "undeliverable"
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, events_url=MOVED_EVENTS).status_code == 200
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    ok = Partner()
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.sent_events()] == [MOVED_EVENTS]


# --- what did not change -----------------------------------------------------------------------

@pytest.mark.parametrize("code", [400, 403, 404, 410, 422])
def test_a_refusal_is_still_failed_and_a_new_endpoint_does_not_revive_it(
        env, monkeypatch, code):
    assert _configure(env).status_code == 200
    d0, n, row = _held_notice(env)
    assert _deliver(env, Partner(events=(code,)))["failed"] == 1
    died = _state(env, row.id)
    assert (died["status"], died["last_error_class"]) == ("failed", "http_status")
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, events_url=MOVED_EVENTS).status_code == 200
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died


@pytest.mark.parametrize("code", [200, 202, 204])
def test_a_2xx_is_still_delivered(env, code):
    _queued(env)
    assert _deliver(env, Partner(events=(code,)))["delivered"] == 1
    assert _rows(env)[0].status == "delivered"


@pytest.mark.parametrize("stage,code", [("event", 199), ("event", 600), ("token", 600),
                                        ("event", 408), ("event", 429), ("event", 503)])
def test_an_unrecognised_or_transient_status_still_retries(env, stage, code):
    _queued(env)
    t = Partner(events=(code,)) if stage == "event" else Partner(token_status=code)
    assert _deliver(env, t)["retry_scheduled"] == 1
    (row,) = _rows(env)
    assert row.status == "pending" and row.next_attempt_at == "2027-03-01T12:01:00Z"


def test_a_status_that_is_not_a_number_is_retried_not_a_crashed_run(env):
    """`_http_stop` compared it with 300 and raised TypeError out of the run."""
    _queued(env)
    assert _deliver(env, FakeTransport(events=(None,)))["retry_scheduled"] == 1
    assert _rows(env)[0].status == "pending"


def test_the_cron_script_still_exits_nonzero_on_a_redirect(env, capsys):
    from scripts.deliver_pact_events import main
    _queued(env)
    assert main([], session_factory=env["Session"], transport=Partner(events=(308,)),
                resolver=_public, now=NOW) == 1
    out = json.loads(capsys.readouterr().out)
    assert (out["undeliverable"], out["failed"]) == (1, 0)


def test_a_redirect_shows_in_the_dead_letter_view_as_undeliverable(env):
    _queued(env)
    _deliver(env, Partner(events=(308,)))
    body = env["client"].get("/pact/outbox", params={"status": "dead_letter"},
                             headers=env["hdr"]).json()
    (item,) = body["items"]
    assert (item["status"], item["dead_letter"], item["last_error_class"]) == (
        "undeliverable", True, "redirect_not_followed")
    assert body["counts"]["undeliverable"] == 1 and body["counts"]["failed"] == 0
    only = env["client"].get("/pact/outbox", params={"status": "undeliverable"},
                             headers=env["hdr"]).json()
    assert [i["id"] for i in only["items"]] == [item["id"]]


# --- rows stored `failed` by a redirect before this change -------------------------------------

def test_a_row_failed_by_a_redirect_before_this_change_is_found_and_requeued_by_hand(
        env, monkeypatch):
    """Left as stored (pact_delivery's docstring says why): a read never revives it, even
    after the fix. The admin finds it by its error class and requeues it."""
    assert _configure(env).status_code == 200
    d0, n, row = _held_notice(env)
    assert _deliver(env, Partner(events=(404,)))["failed"] == 1
    s = env["Session"]()                    # what the old classification wrote
    s.query(PactOutboundEvent).filter_by(id=row.id).update({
        "last_status_code": 308, "last_error_class": "redirect_not_followed",
        "last_error": "event endpoint answered 308; redirects are never followed"})
    s.commit()
    s.close()
    legacy = _state(env, row.id)
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _configure(env, events_url=MOVED_EVENTS).status_code == 200
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == legacy                        # not revived by a read
    page = env["client"].get("/pact/outbox", params={"status": "failed"},
                             headers=env["hdr"]).json()
    found = [i["id"] for i in page["items"]
             if i["last_error_class"] == "redirect_not_followed"]
    assert found == [row.id]
    r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
    assert r.status_code == 200, r.text
    ok = Partner()
    assert _deliver(env, ok, now=LATER)["delivered"] == 1
    assert [c["url"] for c in ok.sent_events()] == [MOVED_EVENTS]


# --- the production transport: reports the Location, never follows it -------------------------

def test_the_real_transport_reports_a_redirect_s_location_and_does_not_follow_it(
        cert, server):
    port = {}

    def moved(s):
        s.sendall(f"HTTP/1.1 308 Permanent Redirect\r\nLocation: https://{HOST}:"
                  f"{port['n']}/elsewhere?token={IN_QUERY}\r\nContent-Length: 0\r\n\r\n"
                  .encode())
    port["n"], seen = server(moved)
    r = _transport(cert).post(f"https://{HOST}:{port['n']}/3/events",
                              headers={"Authorization": "Bearer x"}, body=b"{}",
                              connect_ip="127.0.0.1")
    assert isinstance(r, TransportResponse)
    assert (r.status, r.location) == (
        308, f"https://{HOST}:{port['n']}/elsewhere?token={IN_QUERY}")
    time.sleep(0.2)                         # a followed redirect would have arrived by now
    assert len(seen["heads"]) == 1 and seen["heads"][0].startswith("POST /3/events ")


def test_the_real_transport_hands_back_no_location_but_a_redirect_s(cert, server):
    def ok_with_location(s):
        s.sendall(b"HTTP/1.1 200 OK\r\nLocation: https://elsewhere.invalid/x\r\n"
                  b"Content-Length: 0\r\n\r\n")
    port, _ = server(ok_with_location)
    r = _transport(cert).post(f"https://{HOST}:{port}/3/events", headers={}, body=b"{}",
                              connect_ip="127.0.0.1")
    assert (r.status, r.location) == (200, None)

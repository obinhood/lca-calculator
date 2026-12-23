"""Which configuration an attempt used is a VERSION, never a timestamp in whole seconds.

`PactRecipientEndpoint.updated_at` is written by every PUT, truncated to the second, and
two things were keyed by it:

  * the worker's per-run token cache, `(endpoint id, updated_at)`. A re-PUT landing in
    the same second as the PUT a token was fetched under — a new events_url, token_url
    and secret — left the key as it was, so the token the OLD token endpoint issued was
    sent to the NEW events_url, and the new token endpoint was never called (pact-4);
  * revival of an `undeliverable` row, `updated_at > closed_at`. `closed_at` is when the
    failing attempt ENDED, so a fix that landed while the attempt was in flight on the
    old configuration, or in the same second the row closed, never counted as
    "configured since": the row stayed stuck until someone requeued it (pact-7).

Now every PUT bumps `config_version`, in SQL so two PUTs never share one; each attempt
records on its row the version it read (`endpoint_version`; 0 when nothing was
configured); the token cache is keyed by that version and by everything the token depends
on; and an undeliverable row is revived when the endpoint's version differs from the one
its attempt used. A row recorded before versions existed (NULL) keeps the old rule. The
worker really runs, against fake partners; every PUT and read goes through the API.
"""
import base64
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app import main as main_mod
from app.models import PactOutboundEvent
from app.services import pact_outbound as O
from app.services.outbound_http import TransportResponse
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    ACCEPTED_AT, EVENTS_URL, NOW, TOKEN_URL, FakeTransport, env, _attempts, _configure,
    _deliver, _queued, _request, _rows,
)
from tests.postgres_util import AtStatement, InFlight, until_it_waits
from tests.test_pact_published_chain import file_env  # noqa: F401  (a fixture)
from tests.test_pact_published_event import _get
from tests.test_pact_refused_notice import _held_notice, _state
from tests.test_pact_token_response_is_configuration import FIXED, Partner, _issuing

WRONG = "https://partner.example/login"              # a web page, not a token endpoint
B_EVENTS = "https://other.example/3/events"
B_TOKEN = "https://other.example/auth/token"
LATER = NOW + timedelta(minutes=5)


def _clock(*times):
    """A run clock that reads each of `times` in turn, then stays at the last."""
    it, last = iter(times), [None]

    def clock():
        last[0] = next(it, last[0])
        return last[0]
    return clock


def _outbox_item(env, row_id):
    page = env["client"].get("/pact/outbox", headers=env["hdr"]).json()
    return next(i for i in page["items"] if i["id"] == row_id)


def _recipient(env):
    r = env["client"].get(f"/pact/clients/{env['creds']['client_id']}/recipient",
                          headers=env["hdr"])
    assert r.status_code == 200, r.text
    return r.json()


# --- the token cache (pact-4) ----------------------------------------------------------------

class TwoHosts:
    """Partner A at partner.example, partner B at other.example. Each token endpoint
    issues a token naming its issuer. While A's events endpoint is answering the first
    event, the admin re-points the recipient at B (at `put_at`)."""

    def __init__(self, env, monkeypatch, put_at):
        self.env, self.mp, self.put_at, self.calls, self.repointed = (
            env, monkeypatch, put_at, [], False)

    def post(self, url, *, headers, body, connect_ip):
        self.calls.append((url, headers.get("Authorization", "")))
        if url in (TOKEN_URL, B_TOKEN):
            issuer = "A" if url == TOKEN_URL else "B"
            return TransportResponse(200, json.dumps(
                {"access_token": f"token-issued-by-{issuer}", "token_type": "Bearer",
                 "expires_in": 3600}).encode(), False)
        if url == EVENTS_URL and not self.repointed:
            self.repointed = True
            self.mp.setattr(O, "utcnow", lambda: self.put_at)
            assert _configure(self.env, events_url=B_EVENTS, token_url=B_TOKEN,
                              recipient_client_secret="b-secret").status_code == 200
        return TransportResponse(200, b"", False)

    def sent_to(self, url):
        return [auth for u, auth in self.calls if u == url]


@pytest.mark.parametrize("put_after", [timedelta(milliseconds=400), timedelta(seconds=1)],
                         ids=["same-second", "next-second"])
def test_a_re_point_mid_run_fetches_a_token_from_the_new_token_endpoint(
        env, monkeypatch, put_after):
    monkeypatch.setattr(O, "utcnow", lambda: NOW)                # config A at 12:00:00.000
    assert _configure(env).status_code == 200
    pid = env["docs"][0]["productIds"][0]
    for ev in ("req/1", "req/2"):
        assert _request(env, [pid], event_id=ev).status_code == 200
    t = TwoHosts(env, monkeypatch, NOW + put_after)
    assert _deliver(env, t)["delivered"] == 2
    assert t.sent_to(EVENTS_URL) == ["Bearer token-issued-by-A"]
    # B's token endpoint is asked, as B's credential, and only B's token goes to B.
    assert len(t.sent_to(B_TOKEN)) == 1
    assert t.sent_to(B_EVENTS) == ["Bearer token-issued-by-B"]
    assert [u for u, _ in t.calls] == [TOKEN_URL, EVENTS_URL, B_TOKEN, B_EVENTS]


def test_a_re_save_of_the_same_settings_mid_run_fetches_a_fresh_token(env, monkeypatch):
    """Any PUT starts a new cache key, even one that changes nothing visible: the admin
    re-saves because something changed where this database cannot see it."""
    monkeypatch.setattr(O, "utcnow", lambda: NOW)
    assert _configure(env).status_code == 200
    pid = env["docs"][0]["productIds"][0]
    for ev in ("req/1", "req/2"):
        assert _request(env, [pid], event_id=ev).status_code == 200

    class ReSaved(Partner):
        def post(self, url, *, headers, body, connect_ip):
            if url == EVENTS_URL and not self.event_calls():
                assert _configure(env).status_code == 200        # same second, same values
            return super().post(url, headers=headers, body=body, connect_ip=connect_ip)
    t = ReSaved(json.dumps({"access_token": "t", "token_type": "Bearer"}).encode())
    assert _deliver(env, t)["delivered"] == 2
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL, TOKEN_URL, EVENTS_URL]


def test_two_concurrent_puts_never_share_a_version(file_env):
    """PUT B commits between PUT A reading the endpoint and writing it. Incremented in
    Python, both would store version 2 — two configurations under one version. In SQL,
    A's write counts B's."""
    env = file_env
    assert _configure(env).status_code == 200
    engine = env["Session"].kw["bind"]
    fired, inner = [], []

    def b_commits_first(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("UPDATE PACT_RECIPIENT_ENDPOINTS") \
                and not fired:
            fired.append(1)                         # B's own UPDATE must not recurse
            inner.append(_configure(env, events_url=B_EVENTS, token_url=B_TOKEN))
    event.listen(engine, "before_cursor_execute", b_commits_first)
    try:
        a = _configure(env, recipient_client_secret="a-secret")
    finally:
        event.remove(engine, "before_cursor_execute", b_commits_first)
    (b,) = inner
    assert a.status_code == 200 and b.status_code == 200, (a.text, b.text)
    assert (b.json().get("config_version"), a.json().get("config_version")) == (2, 3)
    assert _recipient(env).get("config_version") == 3


def test_two_concurrent_puts_store_one_whole_configuration_never_a_mix(file_env):
    """The ORM writes only the columns whose value differs from the one it read. PUT A
    re-saves partner.example with a new secret; PUT B, re-pointing to other.example,
    commits between A's read and its write. A's UPDATE carried only what A changed — the
    secret — and kept B's URLs: a configuration nobody submitted, under which the worker
    sent the secret A gave for partner.example to other.example's token endpoint. Every
    PUT replaces every field, so the last to write is the configuration, whole."""
    env = file_env
    row = _queued(env)                              # partner.example, one answer queued
    engine = env["Session"].kw["bind"]
    fired = []

    def b_commits_first(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("UPDATE PACT_RECIPIENT_ENDPOINTS") \
                and not fired:
            fired.append(1)
            assert _configure(env, events_url=B_EVENTS, token_url=B_TOKEN,
                              recipient_client_secret="b-secret").status_code == 200
    event.listen(engine, "before_cursor_execute", b_commits_first)
    try:
        assert _configure(env, recipient_client_secret="a-secret").status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", b_commits_first)
    assert fired, "B never ran inside A's write"
    stored = _recipient(env)
    assert (stored["events_url"], stored["token_url"]) == (EVENTS_URL, TOKEN_URL)  # A's
    t = FakeTransport()
    assert _deliver(env, t)["delivered"] == 1
    assert [c["url"] for c in t.calls] == [TOKEN_URL, EVENTS_URL]
    basic = t.calls[0]["headers"]["Authorization"].split(" ", 1)[1]
    assert base64.b64decode(basic).decode() == "us-at-partner:a-secret"
    assert _rows(env)[0].id == row.id and _rows(env)[0].status == "delivered"


def test_a_put_answers_with_the_configuration_it_stored_not_one_committed_after_it(
        file_env):
    """PUT A commits, and PUT B commits before A has read back what to answer. A read it
    back in a NEW transaction, after its commit, so it answered B's version and URLs as
    its own: two admins could each be told version 3, and A shown URLs it never sent. A
    reads it back inside its own transaction, where its write still holds the row."""
    env = file_env
    assert _configure(env).status_code == 200                    # version 1
    engine, maker = env["Session"].kw["bind"], env["Session"]
    a_wrote, inner = [], []

    def a_writes(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("UPDATE PACT_RECIPIENT_ENDPOINTS"):
            a_wrote.append(1)

    def b_puts_once_a_has_committed(session):
        if a_wrote and not inner:
            inner.append("B is running")                         # B's commit must not recurse
            inner[0] = _configure(env, events_url=B_EVENTS, token_url=B_TOKEN,
                                  recipient_client_secret="b-secret")
    event.listen(engine, "before_cursor_execute", a_writes)
    event.listen(maker, "after_commit", b_puts_once_a_has_committed)
    try:
        a = _configure(env, recipient_client_secret="a-secret")
    finally:
        event.remove(maker, "after_commit", b_puts_once_a_has_committed)
        event.remove(engine, "before_cursor_execute", a_writes)
    (b,) = inner
    assert a.status_code == 200 and b.status_code == 200, (a.text, b.text)
    shown = [(r.json().get("config_version"), r.json()["events_url"],
              r.json()["token_url"]) for r in (a, b)]
    assert shown == [(2, EVENTS_URL, TOKEN_URL), (3, B_EVENTS, B_TOKEN)]
    stored = _recipient(env)
    assert (stored.get("config_version"), stored["events_url"]) == (3, B_EVENTS)


def test_a_put_sent_while_another_is_committing_waits_and_counts_it(file_env):
    """PUT A has written and not committed when PUT B arrives. B's write waits for A's
    (on PostgreSQL for A's row lock, which the server shows), and its `config_version + 1`
    is evaluated against what A committed: A answers 2 and B 3. Incremented in Python
    from the version B read while A was uncommitted, both stored 2."""
    env = file_env
    assert _configure(env).status_code == 200                    # version 1
    engine, put = env["Session"].kw["bind"], "UPDATE PACT_RECIPIENT_ENDPOINTS"

    def configure(**over):
        own = {**env, "client": TestClient(main_mod.app)}        # one client per thread
        return InFlight(lambda: _configure(own, **over))
    with AtStatement(engine, put, hold=True) as a_wrote, \
            AtStatement(engine, put, skip=1) as b_writes:
        a = configure(recipient_client_secret="a-secret")
        assert a_wrote.reached.wait(30), f"PUT A never wrote: {a!r}"
        b = configure(events_url=B_EVENTS, token_url=B_TOKEN)
        waited = until_it_waits(engine, b_writes, lambda: not b.is_alive())
        a_wrote.release()
        a, b = a.answered(), b.answered()
    assert (a.status_code, b.status_code) == (200, 200), (a.text, b.text)
    assert (a.json().get("config_version"), b.json().get("config_version")) == (2, 3)
    stored = _recipient(env)
    assert (stored.get("config_version"), stored["events_url"]) == (3, B_EVENTS)
    if engine.dialect.name == "postgresql":
        assert waited and all(q.startswith(put) for q in waited), waited


def test_two_first_puts_at_once_both_land_and_the_second_counts_the_first(file_env):
    """Nothing is configured yet. PUT A has inserted the partner's endpoint and not
    committed when PUT B looks, finds none, and inserts one too. B's write waits for A's:
    on PostgreSQL its insert, for A's uncommitted key, which the server shows; on SQLite,
    which admits one writer, the BEGIN IMMEDIATE that opens the savepoint its insert runs
    under. Once A commits the unique index refuses B's row: B answered a bare 500. B
    replaces A's instead, as a PUT arriving just after it would: A answers 1, B 2, and
    B's is stored."""
    env = file_env
    engine, ins = env["Session"].kw["bind"], "INSERT INTO PACT_RECIPIENT_ENDPOINTS"
    b_waits_at = ins if engine.dialect.name == "postgresql" else "BEGIN IMMEDIATE"

    def configure(**over):                                       # answered as a client sees it
        own = {**env, "client": TestClient(main_mod.app, raise_server_exceptions=False)}
        return InFlight(lambda: _configure(own, **over))
    with AtStatement(engine, ins, hold=True) as a_wrote, \
            AtStatement(engine, b_waits_at, when=a_wrote.reached.is_set) as b_writes:
        a = configure(recipient_client_secret="a-secret")
        assert a_wrote.reached.wait(30), f"PUT A never wrote: {a!r}"
        b = configure(events_url=B_EVENTS, token_url=B_TOKEN)
        waited = until_it_waits(engine, b_writes, lambda: not b.is_alive())
        a_wrote.release()
        a, b = a.answered(), b.answered()
    assert (a.status_code, b.status_code) == (200, 200), (a.text, b.text)
    assert (a.json().get("config_version"), b.json().get("config_version")) == (1, 2)
    stored = _recipient(env)
    assert (stored.get("config_version"), stored["events_url"]) == (2, B_EVENTS)
    assert waited, "PUT B's insert never met PUT A's"
    if engine.dialect.name == "postgresql":
        assert all(q.startswith(ins) for q in waited), waited


def test_every_put_bumps_the_version_and_the_attempt_records_the_one_it_used(env):
    assert _recipient(env)["configured"] is False
    row = _queued(env)
    assert _recipient(env).get("config_version") == 1
    _deliver(env, Partner(token_url=TOKEN_URL))                  # an HTML page: undeliverable
    assert _outbox_item(env, row.id).get("endpoint_version") == 1
    assert _configure(env, token_url=FIXED).status_code == 200
    assert _recipient(env).get("config_version") == 2
    assert _outbox_item(env, row.id).get("endpoint_version") == 1   # what it used


def test_an_attempt_that_found_no_endpoint_records_version_0(env):
    d0, n, row = _held_notice(env)                               # nothing configured
    assert _deliver(env, Partner())["undeliverable"] == 1
    item = _outbox_item(env, row.id)
    assert (item["last_error_class"], item.get("endpoint_version")) == (
        "no_recipient_endpoint", 0)


# --- revival (pact-7) ------------------------------------------------------------------------

class FixedMidFlight(Partner):
    """The token endpoint at WRONG answers an HTML page. While that request is in flight
    the admin re-PUTs the endpoint with the real token URL, at `put_at`."""

    def __init__(self, env, monkeypatch, put_at, **kw):
        super().__init__(token_url=WRONG, **kw)
        self.env, self.mp, self.put_at = env, monkeypatch, put_at

    def post(self, url, *, headers, body, connect_ip):
        if url == WRONG:
            self.mp.setattr(O, "utcnow", lambda: self.put_at)
            assert _configure(self.env, token_url=FIXED).status_code == 200
        return super().post(url, headers=headers, body=body, connect_ip=connect_ip)


def _read_then_deliver(env, monkeypatch, d0):
    """The partner reads the footprint again; then a worker run against a partner whose
    real token endpoint issues a token. Returns (status after the read, delivered)."""
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _get(env, env["creds"], d0).status_code == 200
    env["db"].expire_all()
    status = env["db"].get(PactOutboundEvent, _held_row_id(env)).status
    ok = _issuing(token_url=FIXED)
    delivered = _deliver(env, ok, now=LATER)["delivered"]
    if delivered:
        assert [c["url"] for c in ok.calls] == [FIXED, EVENTS_URL]
    return status, delivered


def _held_row_id(env):
    (row,) = [r for r in _rows(env) if r.published_pf_id]
    return row.id


def test_a_fix_landing_while_the_failing_attempt_is_in_flight_is_revived_by_a_read(
        env, monkeypatch):
    assert _configure(env, token_url=WRONG).status_code == 200
    d0, n, row = _held_notice(env)
    t = FixedMidFlight(env, monkeypatch, NOW + timedelta(seconds=10))
    # Started at 12:00:00 on token_url WRONG; the fix lands at 12:00:10; recorded 12:00:20.
    assert _deliver(env, t, clock=_clock(NOW, NOW + timedelta(seconds=20)))[
        "undeliverable"] == 1
    died = _state(env, row.id)
    assert (died["closed_at"], died["last_error_class"]) == (
        "2027-03-01T12:00:20Z", "token_response_invalid")
    assert [c["url"] for c in t.calls] == [WRONG]                # it used the old one
    assert _read_then_deliver(env, monkeypatch, d0) == ("pending", 1)


def test_a_fix_in_the_same_second_the_row_closed_is_revived_by_a_read(env, monkeypatch):
    assert _configure(env, token_url=WRONG).status_code == 200
    d0, n, row = _held_notice(env)
    assert _deliver(env, Partner(token_url=WRONG))["undeliverable"] == 1   # 12:00:00.000
    monkeypatch.setattr(O, "utcnow", lambda: NOW + timedelta(milliseconds=600))
    assert _configure(env, token_url=FIXED).status_code == 200   # after the close
    assert _state(env, row.id)["status"] == "undeliverable"      # the PUT alone moves nothing
    assert _read_then_deliver(env, monkeypatch, d0) == ("pending", 1)


def test_a_fix_after_the_close_is_still_revived_by_a_read(env, monkeypatch):
    assert _configure(env, token_url=WRONG).status_code == 200
    d0, n, row = _held_notice(env)
    assert _deliver(env, Partner(token_url=WRONG))["undeliverable"] == 1
    monkeypatch.setattr(O, "utcnow", lambda: NOW + timedelta(seconds=30))
    assert _configure(env, token_url=FIXED).status_code == 200
    assert _read_then_deliver(env, monkeypatch, d0) == ("pending", 1)


def test_an_attempt_that_already_used_the_new_configuration_is_not_revived(
        env, monkeypatch):
    """The control: the admin's change landed BEFORE the attempt read the endpoint, and
    the new configuration fails too. Nothing has changed since; a read must not send it
    again for nothing."""
    assert _configure(env, token_url=WRONG).status_code == 200
    d0, n, row = _held_notice(env)
    monkeypatch.setattr(O, "utcnow", lambda: NOW - timedelta(seconds=10))
    assert _configure(env, token_url=WRONG + "/v2").status_code == 200  # still wrong
    t = Partner(token_url=WRONG + "/v2")
    assert _deliver(env, t)["undeliverable"] == 1
    died = _state(env, row.id)
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died
    assert _deliver(env, t, now=LATER)["attempted"] == 0
    assert len(_attempts(env, row.id)) == 1


def test_a_clock_ahead_on_the_api_host_does_not_revive_a_row_on_its_own_configuration(
        env, monkeypatch):
    """The API host's clock runs a minute ahead of the worker's: its PUT is stamped after
    the row closes although the attempt read it. Comparing the stamps revived the row to
    fail again on the very configuration it had used; the version does not."""
    d0, n, row = _held_notice(env)
    monkeypatch.setattr(O, "utcnow", lambda: NOW + timedelta(minutes=1))
    assert _configure(env, token_url=WRONG).status_code == 200   # stamped 12:01:00
    assert _deliver(env, Partner(token_url=WRONG))["undeliverable"] == 1  # closed 12:00:00
    died = _state(env, row.id)
    monkeypatch.setattr(O, "utcnow", lambda: LATER)
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died


@pytest.mark.parametrize("closed_at,revived", [
    ("2027-03-01T11:00:00Z", True),          # the endpoint (11:59) was configured since
    ("2027-03-01T12:30:00Z", False),         # it was not
], ids=["configured-since", "configured-before"])
def test_a_row_recorded_before_versions_keeps_the_updated_at_rule(env, closed_at, revived):
    """No version was recorded for an attempt made before the column existed. Its row is
    judged as it always was, by the endpoint's `updated_at` against `closed_at`."""
    assert _configure(env).status_code == 200                    # at ACCEPTED_AT, 11:59
    d0, n, row = _held_notice(env)
    env["db"].query(PactOutboundEvent).filter_by(id=row.id).update(
        {"status": "undeliverable", "next_attempt_at": None, "closed_at": closed_at,
         "last_error_class": "credentials_rejected"})
    env["db"].commit()
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id)["status"] == ("pending" if revived else "undeliverable")


def test_a_row_that_died_again_on_the_new_configuration_while_a_read_looked_is_left_alone(
        file_env, monkeypatch):
    """A read judges the row revivable: the endpoint is no longer the configuration its
    attempt used. Between that look and its write the admin requeues the row, and it dies
    again ON THE NEW configuration in the second it first closed: the status and
    `closed_at` the read judged by are back as they were. Only the version the attempt
    recorded tells the two deaths apart. The compare-and-set must hold it, or the read
    revives the row to fail again on the configuration it has just failed on."""
    env, still_wrong = file_env, WRONG + "/v2"

    def at(ms):
        return NOW + timedelta(milliseconds=ms)

    assert _configure(env, token_url=WRONG).status_code == 200             # version 1
    d0, n, row = _held_notice(env)
    assert _deliver(env, Partner(token_url=WRONG))["undeliverable"] == 1   # 12:00:00.000
    monkeypatch.setattr(O, "utcnow", lambda: at(200))
    assert _configure(env, token_url=still_wrong).status_code == 200       # version 2
    engine, fired, inside = env["Session"].kw["bind"], [], []

    def died_again_before_the_write(conn, cursor, statement, params, context, many):
        sql = " ".join(statement.split()).upper()
        if sql.startswith("UPDATE PACT_OUTBOUND_EVENTS") and not fired \
                and "CLOSED_AT =" in sql.split(" WHERE ", 1)[-1]:    # the revival's CAS
            fired.append(1)
            r = env["client"].post(f"/pact/outbox/{row.id}/requeue", headers=env["hdr"])
            inside.append(r.status_code)
            inside.append(_deliver(env, Partner(token_url=still_wrong),
                                   now=at(600))["undeliverable"])       # 12:00:00.600
    event.listen(engine, "before_cursor_execute", died_again_before_the_write)
    try:
        monkeypatch.setattr(O, "utcnow", lambda: at(400))
        assert _get(env, env["creds"], d0).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", died_again_before_the_write)
    assert (fired, inside) == ([1], [200, 1])
    again = _state(env, row.id)
    assert (again["status"], again["closed_at"]) == ("undeliverable", "2027-03-01T12:00:00Z")
    assert _outbox_item(env, row.id)["endpoint_version"] == 2
    assert _deliver(env, Partner(token_url=still_wrong), now=LATER)["attempted"] == 0
    assert len(_attempts(env, row.id)) == 2

"""A PublishedEvent that died, wanted again: sent again only when that could succeed.

`pact_holdings._queue` revived every dead letter whenever its notice was wanted again —
after every read of a superseded footprint by its holder, and every import of its chain —
and cleared the row's error as it did. But the three dead-letter states say different
things (`pact_delivery._record`):

  failed         the partner refused THIS event (a 4xx from its events endpoint): the
                 same bytes are refused again. NOT revived; an admin's requeue sends it
                 again.
  undeliverable  configuration (no endpoint, credentials rejected, a token endpoint's
                 refusal, a redirect — test_pact_redirect_is_configuration.py):
                 unchanged, it fails again. Revived only once the endpoint is no longer
                 the configuration the failing attempt used (test_pact_endpoint_version).
  dead           transient failures exhausted the retries, or 72 hours passed: it may
                 succeed now. Revived, as #124 intended.

So a partner that refused a notice was sent it again on every read, and each revival
wiped the evidence from the dead-letter view the admin works from: the row flipped
between pending and failed and never settled. Here the worker really runs, against a fake
transport that answers as the partner would.
"""
import json
from datetime import timedelta

import pytest
from sqlalchemy import event

from app.models import PactOutboundEvent
from app.services import pact_holdings as H
from app.services import pact_outbound as O
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    NOW, FakeTransport, env, _attempts, _configure, _deliver,
)
from tests.test_pact_published_chain import _import, file_env  # noqa: F401
from tests.test_pact_published_event import _get, _list, _published, _supersede

EVIDENCE = ("status", "attempt_count", "next_attempt_at", "closed_at", "abandon_after",
            "last_attempt_at", "last_status_code", "last_error_class", "last_error")


def _held_notice(env):
    """The partner reads d0, then d0 is superseded by N: the partner's notice of N."""
    d0 = env["docs"][0]["id"]
    assert _get(env, env["creds"], d0).status_code == 200
    n = _supersede(env, d0)
    (row,) = _published(env)
    return d0, n, row


def _refused(env):
    """A notice of N, sent once and refused by the partner with a 400."""
    assert _configure(env).status_code == 200
    d0, n, row = _held_notice(env)
    t = FakeTransport(events=(400,))
    assert _deliver(env, t)["failed"] == 1
    return d0, n, row.id, t


def _state(env, row_id):
    env["db"].expire_all()
    row = env["db"].get(PactOutboundEvent, row_id)
    return {k: getattr(row, k) for k in EVIDENCE}


def _dead_letters(env):
    r = env["client"].get("/pact/outbox", headers=env["hdr"],
                          params={"status": "dead_letter"})
    assert r.status_code == 200, r.text
    return r.json()


# --- failed: the partner refused the event ---------------------------------------------------

def test_a_refused_notice_is_not_sent_again_because_its_partner_reads_again(env):
    d0, n, row_id, t = _refused(env)
    died = _state(env, row_id)
    assert (died["status"], died["last_status_code"], died["last_error"]) == (
        "failed", 400, "event endpoint answered 400")
    for _ in range(3):
        assert _get(env, env["creds"], d0).status_code == 200
    _list(env, env["creds"])
    assert _state(env, row_id) == died                          # untouched, evidence too
    _deliver(env, t, now=NOW + timedelta(hours=1))
    assert len(t.event_calls()) == 1                            # sent once, refused once
    assert [(a.attempt_no, a.status_code) for a in _attempts(env, row_id)] == [(1, 400)]
    page = _dead_letters(env)
    (item,) = page["items"]
    assert (item["id"], item["status"], item["last_status_code"]) == (row_id, "failed", 400)
    assert page["dead_letter_count"] == 1 and page["counts"]["pending"] == 0


def test_an_import_of_its_chain_does_not_revive_a_refused_notice_either(env):
    d0, n, row_id, t = _refused(env)
    died = _state(env, row_id)
    again = _import(env, n)                                     # identical: looks again
    assert again.status_code == 200 and again.json()["idempotent"] is True
    assert again.json()["published_events_queued"] == 0
    assert _state(env, row_id) == died


def test_a_newer_head_is_queued_to_a_partner_whose_older_notice_was_refused(env):
    d0, n, row_id, t = _refused(env)
    died = _state(env, row_id)
    m = _supersede(env, n["id"])                                # a different notice
    assert _get(env, env["creds"], d0).status_code == 200
    rows = {r.published_pf_id: r for r in _published(env)}
    assert set(rows) == {n["id"], m["id"]} and rows[m["id"]].status == "pending"
    assert _state(env, row_id) == died
    ok = FakeTransport()
    assert _deliver(env, ok, now=NOW + timedelta(minutes=1))["delivered"] == 1
    (call,) = ok.event_calls()
    assert json.loads(call["body"])["data"]["pfIds"] == [m["id"]]
    assert _state(env, row_id) == died


def test_an_admin_requeue_still_sends_a_refused_notice_again(env):
    d0, n, row_id, t = _refused(env)
    assert _get(env, env["creds"], d0).status_code == 200      # not revived by the read
    r = env["client"].post(f"/pact/outbox/{row_id}/requeue", headers=env["hdr"])
    assert r.status_code == 200 and r.json()["status"] == "pending", r.text
    requeued = _state(env, row_id)
    assert (requeued["attempt_count"], requeued["closed_at"]) == (0, None)
    assert requeued["last_status_code"] == 400                  # kept until the next attempt
    ok = FakeTransport()
    assert _deliver(env, ok, now=NOW + timedelta(minutes=1))["delivered"] == 1
    assert ok.event_calls()[0]["body"] == t.event_calls()[0]["body"]   # the same bytes
    assert [a.attempt_no for a in _attempts(env, row_id)] == [1, 2]
    assert env["client"].post(f"/pact/outbox/{row_id}/requeue",
                              headers=env["hdr"]).status_code == 409


# --- undeliverable: configuration ---------------------------------------------------------------

def test_an_undeliverable_notice_waits_for_its_endpoint_to_be_configured(env, monkeypatch):
    d0, n, row = _held_notice(env)                              # no endpoint configured
    t = FakeTransport()
    assert _deliver(env, t)["undeliverable"] == 1               # closed at NOW
    died = _state(env, row.id)
    assert died["last_error_class"] == "no_recipient_endpoint"
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died
    _deliver(env, t, now=NOW + timedelta(minutes=1))
    assert len(_attempts(env, row.id)) == 1                     # not tried again for nothing
    later = NOW + timedelta(minutes=5)
    monkeypatch.setattr(O, "utcnow", lambda: later)
    assert _configure(env).status_code == 200                   # the fix, after it closed
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id)["status"] == "pending"
    assert _deliver(env, t, now=later)["delivered"] == 1
    assert [(a.outcome, a.error_class) for a in _attempts(env, row.id)] == [
        ("configuration", "no_recipient_endpoint"), ("delivered", None)]


def test_rejected_credentials_wait_for_new_credentials(env, monkeypatch):
    assert _configure(env).status_code == 200                   # at ACCEPTED_AT, 11:59
    d0, n, row = _held_notice(env)
    assert _deliver(env, FakeTransport(token_status=401))["undeliverable"] == 1
    died = _state(env, row.id)
    assert died["last_error_class"] == "credentials_rejected"
    assert _get(env, env["creds"], d0).status_code == 200
    assert _state(env, row.id) == died                          # configured BEFORE it died
    later = NOW + timedelta(minutes=5)
    monkeypatch.setattr(O, "utcnow", lambda: later)
    assert _configure(env, recipient_client_secret="re-issued").status_code == 200
    assert _get(env, env["creds"], d0).status_code == 200
    assert _deliver(env, FakeTransport(), now=later)["delivered"] == 1


def test_a_pass_leaves_an_undeliverable_notice_that_died_again_after_it_looked(file_env):
    """The revival is a compare-and-set on the status AND `closed_at` it judged: the row
    closed before the endpoint changed, but between the look and the write it was requeued
    and died again — after the change, so on a configuration that has not changed since."""
    assert _configure(file_env).status_code == 200              # at ACCEPTED_AT, 11:59
    d0, n, row = _held_notice(file_env)
    s = file_env["Session"]()
    s.query(PactOutboundEvent).filter_by(id=row.id).update(
        {"status": "undeliverable", "next_attempt_at": None,
         "closed_at": "2027-03-01T11:00:00Z", "last_error_class": "credentials_rejected"})
    s.commit()
    s.close()
    again = {"status": "undeliverable", "closed_at": "2027-03-01T12:30:00Z",
             "last_error_class": "credentials_rejected", "attempt_count": 1}
    engine = file_env["Session"].kw["bind"]
    moved = []

    def died_again_first(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("UPDATE PACT_OUTBOUND_EVENTS") and not moved:
            moved.append(1)
            other = file_env["Session"]()
            other.query(PactOutboundEvent).filter_by(id=row.id).update(again)
            other.commit()
            other.close()
    event.listen(engine, "before_cursor_execute", died_again_first)
    s = file_env["Session"]()
    try:
        assert H._queue(s, row.organisation_id,
                        {row.pact_client_id: [row.published_pf_id]}, None) == 0
        s.commit()
    finally:
        s.close()
        event.remove(engine, "before_cursor_execute", died_again_first)
    assert moved
    (same,) = _published(file_env)
    assert {k: getattr(same, k) for k in again} == again


# --- dead: transient, revived ----------------------------------------------------------------

def test_an_abandoned_notice_is_revived_by_a_read_and_keeps_why_it_was_abandoned(
        env, monkeypatch):
    assert _configure(env).status_code == 200
    d0, n, row = _held_notice(env)
    late = NOW + timedelta(hours=73)                            # past the 72-hour window
    assert _deliver(env, FakeTransport(), now=late)["abandoned"] == 1
    died = _state(env, row.id)
    assert (died["status"], died["last_error_class"]) == ("dead", O.ABANDONED_ERROR_CLASS)
    assert _attempts(env, row.id) == []                         # abandonment writes no attempt
    assert _dead_letters(env)["items"][0]["abandoned"] is True
    monkeypatch.setattr(O, "utcnow", lambda: late)
    assert _get(env, env["creds"], d0).status_code == 200
    back = _state(env, row.id)
    assert (back["status"], back["closed_at"]) == ("pending", None)
    assert (back["last_error_class"], back["last_error"]) == (
        died["last_error_class"], died["last_error"])          # the only record of it
    (item,) = env["client"].get("/pact/outbox", headers=env["hdr"]).json()["items"]
    assert (item["status"], item["dead_letter"], item["abandoned"]) == (
        "pending", False, False)                                # pending again, not abandoned
    assert item["last_error"] == died["last_error"]
    assert _deliver(env, FakeTransport(), now=late)["delivered"] == 1


# --- one row per (partner, footprint) ----------------------------------------------------------

@pytest.mark.parametrize("status", ["failed", "undeliverable", "dead"])
def test_one_row_per_partner_and_footprint_however_often_it_is_wanted_again(env, status):
    d0, n, row = _held_notice(env)
    env["db"].query(PactOutboundEvent).filter_by(id=row.id).update(
        {"status": status, "next_attempt_at": None, "closed_at": O.iso(NOW)})
    env["db"].commit()
    for _ in range(2):
        assert _get(env, env["creds"], d0).status_code == 200
        _list(env, env["creds"])
        assert _import(env, n).status_code == 200
    (only,) = _published(env)
    assert only.id == row.id
    assert only.status == ("pending" if status == "dead" else status)
    s = env["Session"]()
    try:
        assert H._queue(s, row.organisation_id,
                        {row.pact_client_id: [row.published_pf_id]}, None) == 0
        s.commit()
    finally:
        s.close()
    assert len(_published(env)) == 1

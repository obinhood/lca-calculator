"""PACT supersession where it is easiest to lose: a received correction that re-keys its
company, two imports of one chain committing at once, and a notice that died.

  * A RECEIVED footprint is superseded on its id alone, as v3 matches it (section 7.2.1).
    Its `companyIds` are self-asserted and nothing here authenticates its issuer, so a
    mismatch is WARNED of — naming both footprints — and never a reason to leave the
    withdrawn figure Active and materialisable.
  * Two imports of one chain can each look before the other commits. Each import re-runs
    supersession, BOTH directions, after its own commit (pact_store._after_commit), so
    whichever commits second deprecates what the first could not see.
  * One outbox row per (partner, head) is the idempotency key, so a DEAD row told nobody
    and letting it stand would suppress the notice for good. A `dead` one (transient
    failures) is revived; an `undeliverable` one once its endpoint is configured; one the
    partner refused (`failed`) is not — test_pact_refused_notice.py.
The failed post-commit look (503) is in test_pact_published_chain.py.
"""
import json
import logging
from datetime import timedelta

import pytest
from sqlalchemy import event

from app.models import Organisation, PactClient, PactOutboundEvent, ProductFootprint
from app.services import pact_holdings as H
from app.services import pact_outbound as O
from app.services import pact_store as S
from tests.pact_outbound_util import (  # noqa: F401  (env is a fixture)
    ACCEPTED_AT, NOW, FakeTransport, env, _configure, _deliver,
)
from tests.test_pact_host import _doc
from tests.test_pact_published_chain import (  # noqa: F401  (file_env is a fixture)
    _import, _status, _told, file_env,
)
from tests.test_pact_published_event import _get, _partner, _published, _supersede

OTHER_CO = ["urn:pact:company:lei:5493001KJTIIGC8Y1R12"]


def _rid(env, pf_id):
    env["db"].expire_all()
    return env["db"].query(ProductFootprint).filter_by(pf_id=pf_id).one().id


def _can_materialise(env, pf_id):
    r = env["client"].get(f"/pact/footprints/{_rid(env, pf_id)}/materialisation",
                          headers=env["hdr"])
    assert r.status_code == 200, r.text
    return r.json()["can_materialise"]


def _company_warnings(body):
    return [w for w in body["warnings"] if w["field"] == "precedingPfIds"]


# --- a received correction ------------------------------------------------------------------

def test_a_received_correction_supersedes_on_its_id_though_its_company_ids_changed(env):
    old = _doc()
    assert _import(env, old, "received").status_code == 200
    fix = _doc(precedingPfIds=[old["id"]], companyIds=OTHER_CO)     # re-keyed to an LEI
    r = _import(env, fix, "received")
    assert r.status_code == 200 and r.json()["deprecated_superseded"] == [old["id"]]
    (w,) = _company_warnings(r.json())
    assert w["severity"] == "warning"
    assert old["id"] in w["message"] and fix["id"] in w["message"]
    assert _status(env, old["id"]) == "Deprecated"
    m = env["client"].post(f"/pact/footprints/{_rid(env, old['id'])}/materialise",
                           headers=env["hdr"])
    assert m.status_code == 422                       # the withdrawn figure prices nothing
    assert _can_materialise(env, fix["id"]) is True   # control: the correction can


def test_a_received_correction_arriving_first_supersedes_and_warns_too(env):
    old = _doc()
    fix = _doc(precedingPfIds=[old["id"]], companyIds=OTHER_CO)
    assert _import(env, fix, "received").status_code == 200
    r = _import(env, old, "received")
    assert r.status_code == 200 and r.json()["deprecated_on_arrival_by"] == [fix["id"]]
    (w,) = _company_warnings(r.json())
    assert old["id"] in w["message"] and fix["id"] in w["message"]
    assert _status(env, old["id"]) == "Deprecated"
    assert _can_materialise(env, old["id"]) is False


@pytest.mark.parametrize("direction, company_ids", [
    ("received", None),             # the same company: nothing to warn of
    ("published", OTHER_CO),        # the tenant's own: it needs no issuer check
])
def test_a_correction_with_nothing_to_question_carries_no_company_warning(
        env, direction, company_ids):
    old = _doc()
    assert _import(env, old, direction).status_code == 200
    over = {"companyIds": company_ids} if company_ids else {}
    r = _import(env, _doc(precedingPfIds=[old["id"]], **over), direction)
    assert r.json()["deprecated_superseded"] == [old["id"]]
    assert _company_warnings(r.json()) == []


# --- two imports of one chain, committing at once -------------------------------------------

def _owner(s):
    return s.query(Organisation).filter_by(name="Owner").one().id


def _commit_blind(fe, doc):
    """Commit `doc` as an import racing another would: stored and committed, but neither
    of its supersession passes saw the other import, which had not committed yet. It is
    imported into an empty organisation — where there is nothing to see — and then moved."""
    s = fe["Session"]()
    try:
        scratch = s.query(Organisation).filter_by(name="Scratch").one_or_none()
        if scratch is None:
            scratch = Organisation(name="Scratch", api_key_hash="-", api_key_revoked=False)
            s.add(scratch)
            s.commit()
        out = S.import_footprint(s, scratch.id, json.dumps(doc), direction="published")
        assert out["stored"], out
        s.query(ProductFootprint).filter_by(id=out["id"]).update(
            {"organisation_id": _owner(s)})
        s.commit()
    finally:
        s.close()


def _land_after_commit_of(fe, stored_pf_id, doc):
    """Once `stored_pf_id` has committed, and before its import looks again, commit
    `doc` blind. Hooked on the commit itself, so it holds whatever the import's
    internals are."""
    fired = []

    def once(session):
        if fired:
            return
        s = fe["Session"]()
        try:
            there = s.query(ProductFootprint.id).filter_by(pf_id=stored_pf_id).first()
        finally:
            s.close()
        if there:
            fired.append(1)
            _commit_blind(fe, doc)
    event.listen(fe["Session"], "after_commit", once)
    return fired, lambda: event.remove(fe["Session"], "after_commit", once)


def test_a_predecessor_committed_after_the_import_looked_is_deprecated_after_its_commit(
        file_env):
    """"Are any of my predecessors present NOW?" N2 names N1; N1 commits after N2 looked,
    having itself looked before N2 committed."""
    n1 = _doc()
    n2 = _doc(precedingPfIds=[n1["id"]])
    fired, unhook = _land_after_commit_of(file_env, n2["id"], n1)
    try:
        r = _import(file_env, n2)
    finally:
        unhook()
    assert fired and r.status_code == 200
    assert r.json()["deprecated_superseded"] == [n1["id"]]
    assert _status(file_env, n1["id"]) == "Deprecated"
    assert _status(file_env, n2["id"]) == "Active"
    assert _can_materialise(file_env, n1["id"]) is False


def test_an_import_named_by_a_footprint_committed_after_it_looked_is_deprecated(
        file_env):
    """"Does anything name ME now?" N2 names N1 and commits after N1 looked, having
    itself looked before N1 committed. A late reader of N1 is told N2."""
    y = _partner(file_env, "Late reader")
    n1 = _doc()
    n2 = _doc(precedingPfIds=[n1["id"]])
    fired, unhook = _land_after_commit_of(file_env, n1["id"], n2)
    try:
        r = _import(file_env, n1)
    finally:
        unhook()
    assert fired and r.status_code == 200
    assert r.json()["deprecated_on_arrival_by"] == [n2["id"]]
    assert _status(file_env, n1["id"]) == "Deprecated"
    got = _get(file_env, y, n1["id"])
    assert got.status_code == 200 and got.json()["data"]["status"] == "Deprecated"
    assert _told(file_env) == {y["client_id"]: [[n2["id"]]]}


@pytest.mark.parametrize("again", ["successor", "predecessor"])
def test_an_identical_re_import_repairs_a_chain_both_imports_missed(file_env, again):
    n1 = _doc()
    n2 = _doc(precedingPfIds=[n1["id"]])
    _commit_blind(file_env, n1)
    _commit_blind(file_env, n2)
    assert _status(file_env, n1["id"]) == "Active"           # the race, as it was left
    r = _import(file_env, n2 if again == "successor" else n1)
    assert r.status_code == 200 and r.json()["idempotent"] is True
    assert _status(file_env, n1["id"]) == "Deprecated"
    assert _status(file_env, n2["id"]) == "Active"
    key = "deprecated_superseded" if again == "successor" else "deprecated_on_arrival_by"
    assert r.json().get(key) == [n1["id"] if again == "successor" else n2["id"]]


# --- a notice that died -----------------------------------------------------------------------

def _notice(env):
    """The partner holds d0, and d0 is superseded by N: the partner's notice of N."""
    d0 = env["docs"][0]["id"]
    assert _get(env, env["creds"], d0).status_code == 200
    n = _supersede(env, d0)
    (row,) = _published(env)
    return d0, n, row


def _set(env, row_id, **values):
    s = env["Session"]()
    s.query(PactOutboundEvent).filter_by(id=row_id).update(values)
    s.commit()
    s.close()


DIED = dict(attempt_count=9, next_attempt_at=None, closed_at="2027-02-27T00:00:00Z",
            abandon_after="2027-02-27T00:00:00Z", last_error="partner answered 503",
            last_error_class="http_status", last_status_code=503)


@pytest.mark.parametrize("status, configure", [
    ("dead", False),                 # transient failures: the partner may answer now
    ("undeliverable", True),         # configuration, and the endpoint was set since
])
def test_a_dead_notice_is_revived_when_its_partner_is_handed_the_old_footprint_again(
        env, status, configure, caplog):
    d0, n, row = _notice(env)
    payload, row_id = row.payload, row.id
    _set(env, row_id, status=status, **DIED)
    if configure:                    # at ACCEPTED_AT, after DIED closed the row
        assert _configure(env).status_code == 200
    with caplog.at_level(logging.INFO, logger="app.services.pact_holdings"):
        assert _get(env, env["creds"], d0).status_code == 200
    (back,) = _published(env)
    assert back.id == row_id and back.payload == payload        # the same notice, revived
    assert (back.status, back.attempt_count) == ("pending", 0)
    assert back.next_attempt_at == O.iso(ACCEPTED_AT)
    assert back.abandon_after == O.abandon_after(ACCEPTED_AT)
    assert back.closed_at is None
    # Why it died is kept until its next attempt says otherwise, as a requeue keeps it.
    assert (back.last_error, back.last_error_class, back.last_status_code) == (
        DIED["last_error"], DIED["last_error_class"], DIED["last_status_code"])
    (rec,) = [r for r in caplog.records if r.getMessage() == "pact published event revived"]
    assert rec.fields["outbound_event_id"] == row_id and rec.fields["was"] == status


@pytest.mark.parametrize("status, configure", [
    ("failed", False),               # the partner refused this very event
    ("failed", True),                # ... and a new endpoint does not change that
    ("undeliverable", False),        # configuration, unchanged
])
def test_a_dead_notice_that_would_die_again_is_left_as_it_is_when_wanted_again(
        env, status, configure, caplog):
    d0, n, row = _notice(env)
    if configure:
        assert _configure(env).status_code == 200
    _set(env, row.id, status=status, **DIED)
    with caplog.at_level(logging.INFO, logger="app.services.pact_holdings"):
        assert _get(env, env["creds"], d0).status_code == 200
    (same,) = _published(env)
    assert same.id == row.id
    assert {k: getattr(same, k) for k in DIED} == DIED and same.status == status
    assert [r for r in caplog.records if r.getMessage() == "pact published event revived"] == []


def test_an_undeliverable_notice_is_not_revived_by_an_endpoint_configured_before_it_died(env):
    d0, n, row = _notice(env)
    assert _configure(env).status_code == 200                 # at ACCEPTED_AT, 11:59
    _set(env, row.id, status="undeliverable", **dict(DIED, closed_at=O.iso(NOW)))
    assert _get(env, env["creds"], d0).status_code == 200
    (same,) = _published(env)
    assert (same.status, same.closed_at, same.last_error) == (
        "undeliverable", O.iso(NOW), DIED["last_error"])


@pytest.mark.parametrize("status, lease", [
    ("pending", None), ("pending", "2027-03-01T12:04:00Z"), ("delivered", None),
])
def test_a_pending_in_flight_or_delivered_notice_counts_as_told(env, status, lease):
    d0, n, row = _notice(env)
    kept = dict(status=status, attempt_count=3, next_attempt_at=lease,
                abandon_after="2027-03-02T00:00:00Z", last_error="kept")
    _set(env, row.id, **kept)
    assert _get(env, env["creds"], d0).status_code == 200
    (same,) = _published(env)
    assert {k: getattr(same, k) for k in kept} == kept


def test_a_dead_notice_of_a_head_since_superseded_stays_dead_and_the_new_head_is_told(env):
    d0, n, row = _notice(env)
    _set(env, row.id, status="dead", **DIED)
    m = _supersede(env, n["id"])
    assert _get(env, env["creds"], d0).status_code == 200
    assert [(r.published_pf_id, r.status) for r in _published(env)] == [
        (n["id"], "dead"), (m["id"], "pending")]


def test_only_the_pairs_a_pass_wants_are_revived(env):
    """A pass that wants (X, other) and (Y, N) leaves X's dead notice of N alone: X was not
    asked about N this time — it may hold N by now."""
    d0, n, row = _notice(env)
    _set(env, row.id, status="dead", **DIED)
    y = _partner(env, "Y")
    ids = {c.client_id: c.id for c in env["db"].query(PactClient)}
    x_pk, y_pk, other = ids[env["creds"]["client_id"]], ids[y["client_id"]], _doc()["id"]
    s = env["Session"]()
    try:
        assert H._queue(s, row.organisation_id, {x_pk: [other], y_pk: [n["id"]]}, None) == 2
        s.commit()
    finally:
        s.close()
    assert {(r.pact_client_id, r.published_pf_id): r.status for r in _published(env)} == {
        (x_pk, n["id"]): "dead", (x_pk, other): "pending", (y_pk, n["id"]): "pending"}


def test_two_readers_revive_a_dead_notice_once(file_env):
    """The revival is a compare-and-set on the status it read: a row another reader (or
    the worker) moved between the read and the write is left as that one left it."""
    d0, n, row = _notice(file_env)
    _set(file_env, row.id, status="dead", **DIED)
    theirs = dict(status="pending", attempt_count=1, next_attempt_at="2027-03-01T12:30:00Z",
                  abandon_after="2027-03-04T11:00:00Z")
    engine = file_env["Session"].kw["bind"]
    moved = []

    def the_other_reader_first(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("UPDATE PACT_OUTBOUND_EVENTS") and not moved:
            moved.append(1)
            _set(file_env, row.id, **theirs)
    event.listen(engine, "before_cursor_execute", the_other_reader_first)
    s = file_env["Session"]()
    try:
        assert H._queue(s, row.organisation_id,
                        {row.pact_client_id: [row.published_pf_id]}, None) == 0
        s.commit()
    finally:
        s.close()
        event.remove(engine, "before_cursor_execute", the_other_reader_first)
    assert moved
    (same,) = _published(file_env)
    assert {k: getattr(same, k) for k in theirs} == theirs


def test_an_undeliverable_notice_is_delivered_once_an_endpoint_exists_and_it_reads_again(
        env, monkeypatch):
    d0, n, _ = _notice(env)
    t = FakeTransport()
    _deliver(env, t)                                       # filed undeliverable at NOW
    assert _published(env)[0].status == "undeliverable" and t.event_calls() == []
    later = NOW + timedelta(minutes=5)
    monkeypatch.setattr(O, "utcnow", lambda: later)        # the admin configures after
    assert _configure(env).status_code == 200
    assert _get(env, env["creds"], d0).status_code == 200
    _deliver(env, t, now=later)
    (done,) = _published(env)
    assert done.status == "delivered"
    (call,) = t.event_calls()
    assert json.loads(call["body"])["data"]["pfIds"] == [n["id"]]

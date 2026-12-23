"""An import whose pass after its commit failed reports no figure it did not determine.

The import commits, then looks again (pact_store._after_commit): supersession both ways,
which it commits; the release of activities bound to a withdrawn footprint, which it
commits; the look for partners to notify, which it commits. When a step failed, the
answer was built from an EMPTY failure dict: `deprecated_superseded: []` though the pass
had deprecated a footprint and committed that, `deprecated_on_arrival_by: []` from a
look that never completed, `published_events_queued: 0` while a partner holding the
replaced footprint was never told. A figure the pass did not determine now reads null,
with a note saying why and what is known; one it did determine is reported, failure or
not. The answer is a 503 either way: the document is stored, and an identical re-import
runs the pass again.

The failures are a real statement failing on a FILE database (tests/
test_pact_withdrawn_concurrency.py), the look for partners failing (as tests/
test_pact_published_chain.py fails it), or a step's own COMMIT failing, each paired with a
control that differs in the cause alone.
"""
from contextlib import contextmanager

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app.models import ProductFootprint
from app.services import pact_holdings as H
from tests.test_pact_host import _doc
from tests.test_pact_published_chain import (  # noqa: F401  (file_env is a fixture)
    _import, _status, _told, file_env,
)
from tests.test_pact_published_event import _get
from tests.test_pact_supersession_guards import _commit_blind
from tests.test_pact_withdrawn_concurrency import _injected, before_first

RELEASE = ("FROM ACTIVITIES", "PRODUCT_FOOTPRINTS")      # the release reads bound lines
REVERSE_LOOK = ("FROM PRODUCT_FOOTPRINTS", " LIKE ")      # "does anything name me now?"


def _engine(fe):
    return fe["Session"].kw["bind"]


@contextmanager
def _once_committed(fe, pf_id, action=lambda: None):
    """Run `action` once, at the first commit after which `pf_id` is held as another
    connection sees it: after the import's own commit, before its pass looks again.
    Yields a dict whose "done" turns True once `action` has returned."""
    state = {"started": False, "done": False}

    def once(session):
        if state["started"]:
            return
        s = fe["Session"]()
        try:
            there = s.query(ProductFootprint.id).filter_by(pf_id=pf_id).first()
        finally:
            s.close()
        if there:
            state["started"] = True
            action()
            state["done"] = True
    event.listen(fe["Session"], "after_commit", once)
    try:
        yield state
    finally:
        event.remove(fe["Session"], "after_commit", once)


def _notify_fails(monkeypatch, *, from_call=2, blind=False):
    """The look for partners to notify fails from its `from_call`-th call on: the first
    is the one in a storing import's own transaction. Before that it looks for real or,
    `blind`, finds nobody, as a look made before a hand-over committed does. Returns the
    calls."""
    real, calls = H.notify_lineage, []

    def notify(db, **kw):
        calls.append(kw["pf_id"])
        if len(calls) >= from_call:
            raise OperationalError("SELECT", {}, Exception("database is locked"))
        return 0 if blind else real(db, **kw)
    monkeypatch.setattr(H, "notify_lineage", notify)
    return calls


def _not_determined(body, key):
    return (body.get(f"{key}_note") or "").startswith("not determined")


# --- part of the pass committed, then it failed ---------------------------------------------

@pytest.mark.parametrize("step", ["release", "notify"])
def test_a_pass_that_deprecated_and_then_failed_reports_what_it_deprecated(
        file_env, monkeypatch, step):
    """N2 names N1, which commits after N2 looked, so only N2's pass after its commit sees
    N1, deprecates it and commits that. Then the pass fails, at the release or at the look
    for partners to notify. N1 is Deprecated; the answer said nothing was."""
    fe = file_env
    n1 = _doc()
    n2 = _doc(precedingPfIds=[n1["id"]])
    calls = _notify_fails(monkeypatch) if step == "notify" else None
    with _once_committed(fe, n2["id"], lambda: _commit_blind(fe, n1)) as landed, \
            before_first(_engine(fe), "SELECT", _injected, has=RELEASE,
                         when=lambda: step == "release" and landed["done"]) as fired:
        r = _import(fe, n2)
    assert landed["done"] and (fired if step == "release" else len(calls) == 2)
    assert r.status_code == 503 and r.json()["holder_check_completed"] is False, r.text
    body = r.json()
    assert _status(fe, n1["id"]) == "Deprecated" and _status(fe, n2["id"]) == "Active"
    assert body["deprecated_superseded"] == [n1["id"]], body
    assert body.get("deprecated_superseded_note") is None
    assert (body["deprecated_on_arrival_by"], body["deprecated_on_arrival_note"]) == ([], None)
    assert body["published_events_queued"] is None, body       # its look never completed
    assert _not_determined(body, "published_events_queued"), body
    assert "0 events were queued with the import itself" in body["published_events_queued_note"]
    assert body["bindings_released"] == (None if step == "release" else 0)


def test_a_holder_never_told_is_not_reported_as_no_notice_due(file_env, monkeypatch):
    """A partner holds d0. N names d0, its own look for partners misses the holding (a
    hand-over committing meanwhile) and the look after the commit fails: 0 said "no partner
    holds anything N replaces" while one did, and was never told. An identical re-import
    whose look fails again says so again; the one whose look completes tells the partner."""
    fe, p = file_env, file_env["creds"]
    d0 = fe["docs"][0]["id"]
    assert _get(fe, p, d0).status_code == 200
    _notify_fails(monkeypatch, blind=True)
    n = _doc(precedingPfIds=[d0])
    r = _import(fe, n)
    assert r.status_code == 503 and r.json()["stored"] is True, r.text
    assert r.json()["published_events_queued"] is None, r.json()
    assert _not_determined(r.json(), "published_events_queued")
    assert r.json()["deprecated_superseded"] == [d0]           # determined: its own look
    assert _told(fe) == {}
    _notify_fails(monkeypatch, from_call=1)
    retry = _import(fe, n)                                     # identical, and fails again
    assert retry.status_code == 503 and retry.json()["idempotent"] is True, retry.text
    assert retry.json()["published_events_queued"] is None, retry.json()
    assert _not_determined(retry.json(), "published_events_queued")
    monkeypatch.undo()
    again = _import(fe, n)
    assert again.status_code == 200 and again.json()["published_events_queued"] == 1
    assert again.json().get("published_events_queued_note") is None
    assert _told(fe) == {p["client_id"]: [[n["id"]]]}


# --- the pass failed before its supersession committed --------------------------------------

def test_a_pass_that_failed_as_it_looked_again_reports_neither_list(file_env):
    """N names d0; its own transaction deprecated d0, committed with it. The pass after the
    commit fails as it looks for a footprint committed meanwhile that names N. What N
    superseded and what supersedes N are not determined: [d0] and [] read as complete."""
    fe = file_env
    d0 = fe["docs"][0]["id"]
    n = _doc(precedingPfIds=[d0])
    with _once_committed(fe, n["id"]) as committed, \
            before_first(_engine(fe), "SELECT", _injected, has=REVERSE_LOOK,
                         when=lambda: committed["done"]) as fired:
        r = _import(fe, n)
    assert committed["done"] and fired
    assert r.status_code == 503, r.text
    body = r.json()
    assert _status(fe, d0) == "Deprecated"                     # with the import itself
    assert body["deprecated_superseded"] is None, body
    assert _not_determined(body, "deprecated_superseded"), body
    assert f"Deprecated with the import itself: {d0}." in body["deprecated_superseded_note"]
    assert body["deprecated_on_arrival_by"] is None, body
    assert _not_determined(body, "deprecated_on_arrival"), body
    assert body["published_events_queued"] is None and body["bindings_released"] is None


@pytest.mark.parametrize("replaces", [False, True])
def test_an_identical_re_import_whose_pass_failed_reports_neither_list(file_env, replaces):
    """The idempotent answer named a list only when it held something, so an absent list
    read as none, though the look never completed. The count is null only for a footprint
    whose partners there were to look for: one replacing nothing notifies nobody (the
    control)."""
    fe = file_env
    doc = _doc(precedingPfIds=[fe["docs"][0]["id"]]) if replaces else fe["docs"][1]
    if replaces:
        assert _import(fe, doc).status_code == 200
    with before_first(_engine(fe), "SELECT", _injected, has=REVERSE_LOOK) as fired:
        r = _import(fe, doc)
    assert fired
    assert r.status_code == 503 and r.json()["idempotent"] is True, r.text
    body = r.json()
    for key in ("deprecated_superseded", "deprecated_on_arrival_by"):
        assert body.get(key, "absent") is None, body
    assert _not_determined(body, "deprecated_superseded")
    assert _not_determined(body, "deprecated_on_arrival")
    assert body["published_events_queued"] == (None if replaces else 0), body
    assert _not_determined(body, "published_events_queued") is replaces


# --- a step looked and then its own commit failed ----------------------------------------------

@contextmanager
def _commit_fails(fe, when):
    """The first commit for which `when()` holds fails, as a lost connection fails it.
    Yields a dict whose "fired" turns True once it has."""
    state = {"fired": False}

    def fail(session):
        if not state["fired"] and when():
            state["fired"] = True
            raise OperationalError("COMMIT", {}, Exception("disk I/O error"))
    event.listen(fe["Session"], "before_commit", fail)
    try:
        yield state
    finally:
        event.remove(fe["Session"], "before_commit", fail)


def test_a_pass_whose_deprecation_did_not_commit_reports_neither_list(file_env):
    """As in the first test, N2's pass finds N1 committed meanwhile and deprecates it, but
    here that commit fails (the first test fails the step after it): N1 is still Active,
    so naming it as deprecated was false. The identical re-import deprecates it."""
    fe = file_env
    n1 = _doc()
    n2 = _doc(precedingPfIds=[n1["id"]])
    with _once_committed(fe, n2["id"], lambda: _commit_blind(fe, n1)) as landed, \
            _commit_fails(fe, lambda: landed["done"]) as failed:
        r = _import(fe, n2)
    assert landed["done"] and failed["fired"]
    assert r.status_code == 503 and r.json()["stored"] is True, r.text
    body = r.json()
    assert _status(fe, n1["id"]) == "Active"
    assert body["deprecated_superseded"] is None, body
    assert "Deprecated with the import itself: none." in body["deprecated_superseded_note"]
    assert body["deprecated_on_arrival_by"] is None and body["published_events_queued"] is None
    retry = _import(fe, n2)
    assert retry.status_code == 200 and retry.json()["deprecated_superseded"] == [n1["id"]]
    assert _status(fe, n1["id"]) == "Deprecated"


def test_a_pass_whose_notice_did_not_commit_reports_no_count(file_env, monkeypatch):
    """A partner holds d0, and N names d0. N's own look misses the holding (a hand-over
    committing meanwhile), the pass's look finds it and queues the notice, and that commit
    fails: nobody was told, so 1 was false. The identical re-import tells the partner."""
    fe, p = file_env, file_env["creds"]
    d0 = fe["docs"][0]["id"]
    assert _get(fe, p, d0).status_code == 200
    real, calls = H.notify_lineage, []

    def notify(db, **kw):                         # the import's own look blind, the pass's real
        calls.append(kw["pf_id"])
        return real(db, **kw) if len(calls) > 1 else 0
    monkeypatch.setattr(H, "notify_lineage", notify)
    n = _doc(precedingPfIds=[d0])
    with _commit_fails(fe, lambda: len(calls) == 2) as failed:
        r = _import(fe, n)
    assert failed["fired"] and len(calls) == 2
    assert r.status_code == 503 and r.json()["stored"] is True, r.text
    body = r.json()
    assert body["published_events_queued"] is None, body
    assert "0 events were queued with the import itself" in body["published_events_queued_note"]
    assert (body["deprecated_superseded"], body["bindings_released"]) == ([d0], 0)
    assert _told(fe) == {}
    monkeypatch.undo()
    again = _import(fe, n)
    assert again.status_code == 200 and again.json()["published_events_queued"] == 1
    assert _told(fe) == {p["client_id"]: [[n["id"]]]}


def test_a_count_not_determined_says_what_the_import_itself_queued(file_env, monkeypatch):
    """N's own look queues the notice to the partner holding d0, committed with N; the look
    after the commit fails. Not determined, the count is null, and the note says the one
    event that was queued, of which the partner is told once."""
    fe, p = file_env, file_env["creds"]
    d0 = fe["docs"][0]["id"]
    assert _get(fe, p, d0).status_code == 200
    calls = _notify_fails(monkeypatch)
    n = _doc(precedingPfIds=[d0])
    r = _import(fe, n)
    assert len(calls) == 2 and r.status_code == 503, r.text
    assert r.json()["published_events_queued"] is None, r.json()
    assert "1 event was queued with the import itself" in \
        r.json()["published_events_queued_note"]
    assert _told(fe) == {p["client_id"]: [[n["id"]]]}


# --- controls: the cause alone ----------------------------------------------------------------

@pytest.mark.parametrize("fails", [False, True])
def test_a_received_footprint_notifies_nobody_whether_its_pass_failed_or_not(file_env, fails):
    """A received footprint is never announced to partners: 0 is determined by what it is.
    Its release failing makes that count no less known."""
    fe = file_env
    d0 = _doc()
    assert _import(fe, d0, direction="received").status_code == 200
    n = _doc(precedingPfIds=[d0["id"]])
    with before_first(_engine(fe), "SELECT", _injected, has=RELEASE,
                      when=lambda: fails) as fired:
        r = _import(fe, n, direction="received")
    assert bool(fired) is fails
    assert r.status_code == (503 if fails else 200), r.text
    body = r.json()
    assert (body["published_events_queued"], body.get("published_events_queued_note")) == (0, None)
    assert body["deprecated_superseded"] == [d0["id"]]
    assert body["bindings_released"] == (None if fails else 0)


def test_a_pass_that_completed_reports_every_figure_and_no_note(file_env):
    fe, p = file_env, file_env["creds"]
    d0 = fe["docs"][0]["id"]
    assert _get(fe, p, d0).status_code == 200
    n = _doc(precedingPfIds=[d0])
    r = _import(fe, n)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["deprecated_superseded"], body.get("deprecated_superseded_note")) == ([d0], None)
    assert (body["deprecated_on_arrival_by"], body["deprecated_on_arrival_note"]) == ([], None)
    assert (body["published_events_queued"], body.get("published_events_queued_note")) == (1, None)
    again = _import(fe, n).json()
    assert again["idempotent"] is True and "holder_check_completed" not in again
    assert (again["published_events_queued"], again.get("published_events_queued_note")) \
        == (0, None)
    for key in ("deprecated_superseded", "deprecated_on_arrival_by",
                "deprecated_superseded_note", "deprecated_on_arrival_note"):
        assert key not in again, again                         # nothing more to say

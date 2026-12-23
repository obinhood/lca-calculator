"""Every writer of a line's mapping, against the automatic pass: each transition once.

tests/test_automap_transitions.py races the pass against the writers that land while it
proposes. These pin what the first round of that left open: what the upload says of the
rows its pass left alone; a binding the pass made, released by a supplier's withdrawal,
with nothing as good to bind it to; and a person whose request read the line before a pass
wrote it. Same harness: the real app, on a file database the migrations built, behind the
engine the app builds. Where a case has a control, it differs in the cause alone.
"""
import re
import sys
import threading

import pytest

from app import database
from app import main as main_mod
from app.models import MappingAuditEvent
from app.services import units
from tests.test_automap_transitions import (  # noqa: F401  (live, migrated: fixtures)
    X, Y, _add_factor, _correction, _id, _import, _materialised, _post, _queue, _row,
    _skip_notes, _upload, _upload_response, live, migrated, parked)


def _events(live, aid):
    """The journal of one activity, oldest first."""
    with live["Session"]() as db:
        return [(e.action, e.from_factor_id, e.from_status, e.to_factor_id, e.to_status)
                for e in db.query(MappingAuditEvent).filter(
                    MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id)]


def _a_chain(events):
    """Each transition starts where the one before it left the line: none is made twice."""
    return all(nxt[1:3] == (prev[3], prev[4]) for prev, nxt in zip(events, events[1:]))


# --- what the upload says of the rows it left alone ---------------------------------------

def _race(live, monkeypatch, kind):
    """Run one race that leaves rows to another writer. Returns (the upload's body, the
    ids of the rows its pass left alone)."""
    if kind == "another_upload":
        with parked(monkeypatch, "X two", lambda: _upload(live, "Y", *Y)):
            body = _upload(live, "X", *X)
        return body, sorted(_id(live, d) for d in ("X one", "X two"))
    if kind == "a_released_persons_binding":
        a, fa = _materialised(live, category="polymer")
        _upload(live, "R", "2027-03-01,polymer,,coarse PP purchase,100,kg,GB")
        aid = _id(live, "coarse PP purchase")

        def decided_then_withdrawn():
            assert _post(live, f"/mappings/{aid}/approve").status_code == 200
            assert _import(live, _correction(a))["bindings_released"] == 1
        with parked(monkeypatch, "coarse PP purchase", decided_then_withdrawn):
            body = _upload(live, "P", "2027-04-01,steel,,P purchase,5,kg,GB")
        return body, [aid]
    _upload(live, "S", "2025-01-01,steel,,old steel,5,kg,GB")
    _add_factor(live, "steel", "GB", "kg", 2.0)
    sid = _id(live, "old steel")
    with parked(monkeypatch, "old steel", lambda: live["client"].delete(
            f"/activities/{sid}", headers=live["hdr"], params={"mode": "hard"})):
        body = _upload(live, "X", X[0])
    return body, [sid]


@pytest.mark.parametrize("kind", ["another_upload", "a_released_persons_binding",
                                  "a_hard_delete"])
def test_the_upload_names_the_rows_its_pass_left_alone_and_claims_nothing_untrue(
        live, monkeypatch, kind):
    """The note promised that a row left alone is proposed again by the next upload's pass,
    and that whoever changed it journalled it. A person's binding the release put back in
    the queue waits for a person; a hard delete takes the row's journal with it. The note
    now names the rows, so each can be looked up, and says only what holds for every one."""
    body, ids = _race(live, monkeypatch, kind)
    notes = _skip_notes(body)
    assert len(notes) == 1, body
    note, n = notes[0], len(ids)
    assert note.startswith(f"{n} row{'s were' if n > 1 else ' was'} "), note
    named = re.search(r"\bactivit(?:y|ies) (\d+(?:, \d+)*)", note)
    assert named and [int(i) for i in named.group(1).split(", ")] == ids, (ids, note)
    for untrue in ("proposed again", "journalled it", "journaled it"):
        assert untrue not in note, note
    assert "  " not in note, note
    if n == 1:
        assert " each " not in note and " they " not in note.lower(), note


# --- a binding the pass made, released, with nothing as good to replace it ----------------

@pytest.mark.parametrize("meanwhile", ["nothing_matches", "an_industry_average_matches"])
def test_a_released_automatic_binding_waits_in_the_queue_until_one_as_good_is_found(
        live, meanwhile):
    """A's correction releases a line the pass bound to A's factor, and another file is
    uploaded before the correction is materialised. The pass may bind the line again, as
    it bound it before; with nothing to bind it to, it demoted the line to `unmapped`, out
    of the review queue, and an industry average replaced the reason it was queued with a
    suggestion. Until the pass can bind it, the line stays as released.
    tests/test_automap_transitions.py pins the binding once the correction is there."""
    a, fa = _materialised(live, category="polymer")
    _upload(live, "B", "2027-03-01,polymer,Acme Chemicals GmbH,the line,100,kg,DE")
    assert _row(live, "the line")["factor_id"] == fa
    assert _import(live, _correction(a))["bindings_released"] == 1
    if meanwhile == "an_industry_average_matches":
        _add_factor(live, "polymer", "DE", "kg", 1.5)
    aid, released = _id(live, "the line"), _row(live, "the line")
    assert released == {"factor_id": None, "status": "needs_review", "suggested": None,
                        "basis": "pact_footprint_withdrawn_auto", "confidence": None}
    journal = _events(live, aid)
    nxt = _upload(live, "U", "2027-04-01,steel,,unrelated purchase,5,kg,DE")
    assert _row(live, "the line") == released
    assert _events(live, aid) == journal
    assert aid in _queue(live)
    assert nxt["mapping"] == {"auto": 0, "needs_review": 1, "unmapped": 1}, nxt
    r = _post(live, f"/mappings/{aid}/approve")
    assert r.status_code == 400, r.text
    assert "withdrawn" in r.json()["detail"] and "no suggestion" in r.json()["detail"]


# --- a person deciding while a pass runs --------------------------------------------------

_ACTION = {"approve": "approved", "override": "overridden", "bind": "pact_bound"}


def _decide(live, how, aid, fa):
    return {"approve": lambda: _post(live, f"/mappings/{aid}/approve"),
            "override": lambda: _post(live, f"/mappings/{aid}/override", factor_id=fa),
            "bind": lambda: _post(live, f"/pact/factors/{fa}/bind", activity_ids=str(aid)),
            }[how]()


def _while_deciding(monkeypatch, how, action):
    """Run `action` once inside the person's request, after it has read the line and before
    it writes: where approve and override look at the footprint, where bind converts units."""
    fired = []

    def once(real):
        def hooked(*args, **kw):
            if not fired:
                fired.append(None)      # first: the upload `action` starts calls this too
                fired[0] = action()
            return real(*args, **kw)
        return hooked
    if how == "bind":
        monkeypatch.setattr(units, "convert", once(units.convert))
    else:
        monkeypatch.setattr(main_mod, "_refuse_a_withdrawn_footprint",
                            once(main_mod._refuse_a_withdrawn_footprint))
    return fired


def _upload_meanwhile(live, monkeypatch, line):
    """Upload `line` on another thread. Return once its first write is being waited for, or,
    if nothing holds it back, once the upload is done: {"took_its_first_write": bool,
    "join": () -> the upload's body}."""
    real, here, took, out = database.lock_organisation, threading.Event(), threading.Event(), []

    def lock(session, organisation_id):
        mine = sys._getframe(1).f_code.co_name == "upload_activities"   # not the person's
        if mine:
            here.set()
        real(session, organisation_id)
        if mine:
            took.set()
    monkeypatch.setattr(database, "lock_organisation", lock)
    worker = threading.Thread(target=lambda: out.append(_upload_response(live, "P", line)))
    worker.start()
    assert here.wait(30), "the upload never reached its first write"
    went = took.wait(1.0)       # one UPDATE: unless it is waiting for a lock, it is done
    if went:
        worker.join(30)         # nothing held it: let it map the line before the decision

    def join():
        worker.join(30)
        assert out and out[0].status_code == 200, out and out[0].text
        return out[0].json()
    return {"took_its_first_write": went, "join": join}


@pytest.mark.parametrize("how", ["approve", "override", "bind"])
@pytest.mark.parametrize("racing", [True, False], ids=["racing", "control_one_after_another"])
def test_a_persons_decision_reads_the_line_it_writes_over(live, monkeypatch, racing, how):
    """A person's approval, override or PACT bind read the line and then wrote it
    unconditionally. An upload whose pass bound the line in between was written over: the
    journal held two transitions out of one state, and an approval kept the pass's basis
    and confidence on the suggestion it bound. The decision now reads the line under the
    lock its write takes, so the upload waits for it, then finds the line decided.
    Control: the upload after the decision."""
    a, fa = _materialised(live, category="polymer")
    _upload(live, "R", "2027-03-01,polymer,,coarse PP purchase,100,kg,GB")
    aid, before = _id(live, "coarse PP purchase"), _row(live, "coarse PP purchase")
    assert (before["suggested"], before["status"]) == (fa, "needs_review")
    _add_factor(live, "polymer", "GB", "kg", 1.5)       # the next pass binds the line to this
    line, meanwhile = "2027-04-01,steel,,P purchase,5,kg,GB", []
    if racing:
        fired = _while_deciding(monkeypatch, how, lambda: meanwhile.append(
            _upload_meanwhile(live, monkeypatch, line)))
    r = _decide(live, how, aid, fa)
    assert r.status_code == 200, r.text
    if racing:
        assert fired, "the upload never started inside the decision"
        assert not meanwhile[0]["took_its_first_write"], "an upload wrote while a person decided"
        p = meanwhile[0]["join"]()
    else:
        p = _upload(live, "P", line)
    events = _events(live, aid)
    assert [e[0] for e in events] == ["suggested", _ACTION[how]], events
    assert _a_chain(events), events
    row = _row(live, "coarse PP purchase")
    assert (row["factor_id"], row["status"]) == (
        fa, "approved" if how == "approve" else "overridden"), row
    if how == "approve":                # the basis and confidence it was approved on
        assert (row["basis"], row["confidence"]) == (before["basis"], before["confidence"])
    assert p["mapping"] == {"auto": 0, "needs_review": 0, "unmapped": 1}, p

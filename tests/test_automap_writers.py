"""Every writer of a line's mapping, against the automatic pass: each transition once.

tests/test_automap_transitions.py races the pass against the writers that land while it
proposes. These pin what the first round of that left open: what the upload says of the
rows its pass left alone; and a binding the pass made, released by a supplier's withdrawal,
with nothing as good to bind it to. Same harness: the real app, on a file database the
migrations built, behind the engine the app builds. Where a case has a control, it differs
in the cause alone.
"""
import re

import pytest

from app.models import MappingAuditEvent
from tests.test_automap_transitions import (  # noqa: F401  (live, migrated: fixtures)
    X, Y, _add_factor, _correction, _id, _import, _materialised, _post, _queue, _row,
    _skip_notes, _upload, live, migrated, parked)


def _events(live, aid):
    """The journal of one activity, oldest first."""
    with live["Session"]() as db:
        return [(e.action, e.from_factor_id, e.from_status, e.to_factor_id, e.to_status)
                for e in db.query(MappingAuditEvent).filter(
                    MappingAuditEvent.activity_id == aid).order_by(MappingAuditEvent.id)]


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

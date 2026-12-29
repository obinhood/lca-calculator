"""The one mapping pass, the lock its write takes, and the one-row helper.

tests/test_automap_transitions.py races the pass against other writers; these pin what
those races rest on. On PostgreSQL the write share-locks the footprint it rests on; the
application maps rows through one pass; and `auto_map_activity`, the policy applied to one
row, maps the row as its caller holds it and journals only a change of binding or status.
"""
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

from app.models import ActivityRecord
from app.services.resolver import auto_map_activity
from tests.test_automap_transitions import (  # noqa: F401  (live, migrated: fixtures)
    NAMED, X, _add_factor, _id, _journal, _materialised, _row, _upload, live, migrated)
from tests.test_pact_withdrawn_footprint import _callers


def test_the_write_share_locks_the_footprint_on_postgresql(live):
    """SQLite admits one writer, so there the write's own look at the footprint is atomic.
    PostgreSQL locks rows: without FOR SHARE a correction could deprecate the footprint
    between the look and the commit. Control: the proposal's reads take no lock. And a
    refreshed suggestion is written, but it moves neither binding nor status: no event.
    The row names A's supplier, so once A is materialised its footprint is the suggestion,
    in place of the coarse industry average the row was first offered."""
    coarse = _add_factor(live, "polymer", "Global", "kg", 2.0, "virgin")
    _upload(live, "R", NAMED)
    assert _row(live, "named PP purchase")["suggested"] == coarse
    _, fa = _materialised(live, category="polymer")
    journal, seen = _journal(live)["named PP purchase"], []
    with live["Session"]() as db:
        a = db.get(ActivityRecord, _id(live, "named PP purchase"))
        event.listen(db, "do_orm_execute", lambda state: seen.append(
            str(state.statement.compile(dialect=postgresql.dialect()))))
        assert auto_map_activity(db, a) == "needs_review"
        assert (a.suggested_factor_id, a.factor_id) == (fa, None)
        db.commit()
    writes = [s for s in seen if s.startswith("UPDATE activities")]
    reads = [s for s in seen if s.startswith("SELECT") and "product_footprints" in s]
    assert writes and all("product_footprints" in s and "FOR SHARE" in s
                          for s in writes), writes
    assert reads and not any("FOR SHARE" in s for s in reads), reads
    assert _row(live, "named PP purchase")["suggested"] == fa
    assert _journal(live)["named PP purchase"] == journal
    assert [e[0] for e in journal] == ["suggested"], journal


def test_one_activity_is_mapped_as_its_caller_holds_it(live):
    """The application's sessions do not autoflush, so a caller's change not yet flushed
    (here, a binding cleared as tests/test_audit_phase0.py clears one) is the row the helper
    maps: compared against as stored, it would be a row that moved, and nothing mapped."""
    _upload(live, "X", X[0])
    gb = _row(live, "X one")["factor_id"]
    with live["Session"]() as db:
        a = db.get(ActivityRecord, _id(live, "X one"))
        a.factor_id, a.mapping_status = None, "unmapped"        # not flushed
        assert auto_map_activity(db, a) == "auto"
        db.commit()
    assert (_row(live, "X one")["factor_id"], _row(live, "X one")["status"]) == (gb, "auto")
    assert _journal(live)["X one"] == [("auto_mapped", "unmapped", gb)] * 2


def test_every_mapping_pass_is_the_one_pass():
    """The upload and the demo seed each read the rows to map and mapped them in a loop of
    their own: a copy that writes without the compare-and-set reintroduces the race. Both
    now call the one pass, and nothing else in the application maps a row."""
    passes = set(_callers("map_pending"))
    assert passes >= {"app/main.py::upload_activities",
                      "app/services/demo_seed.py::_load"}, passes
    proposers = set(_callers("proposed_state"))
    assert proposers == {"app/services/mapping_pass.py::map_pending",
                         "app/services/resolver.py::auto_map_activity",
                         # these two ask, to warn of a line, and write nothing
                         "app/services/mapping_decision.py::_not_bound_now",
                         "app/services/mapping_decision.py::_review_warning"}, proposers
    assert set(_callers("auto_map_activity")) == set(), _callers("auto_map_activity")

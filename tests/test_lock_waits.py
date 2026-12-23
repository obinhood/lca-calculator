"""A write that meets another's lock waits for it, then decides on what that one committed.

tests/test_crosswalk_input_validation.py and tests/test_pact_withdrawn_concurrency.py
force their races by running the competing request to its COMMIT inside the window,
which a plain re-read closes as well as a lock does: there, the lock is never met. These
hold the first request just after its write, so that the second meets the lock while it
is held. That is the case the PostgreSQL lock exists for: SQLite's one writer makes the
second wait whatever it runs, while PostgreSQL makes it wait only on a row lock its own
statement asks for.

Each runs on SQLite and on PostgreSQL (tests/postgres_util.py), through the API. On
PostgreSQL the server shows what waits (pg_stat_activity), and that is asserted; SQLite
cannot show it, so there only the outcome is. Each case has a control that differs in
the cause alone.
"""
import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.models import Crosswalk
from tests.postgres_util import AtStatement, InFlight, until_it_waits
from tests.test_crosswalk_input_validation import _rows, race  # noqa: F401  (race: fixture)
from tests.test_pact_withdrawn_concurrency import (  # noqa: F401  (live: fixture)
    FIRST_WRITE, _a_person_binds, _correction, _journal, _row, live)

HDR = {"X-API-Key": "key-a"}                        # the `race` fixture's organisation
# retire_own's conditional UPDATE, and add_own_mappings' (the one that sets no reason).
RETIREMENT = dict(starts="UPDATE CROSSWALKS SET RETIRED_AT=", has=("RETIREMENT_REASON",))
ROWS_GUARD = "UPDATE CROSSWALKS SET RETIRED_AT=CROSSWALKS.RETIRED_AT"
ROWS_INSERT = "INSERT INTO CROSSWALK_MAPPINGS"


def _client():
    return TestClient(main_mod.app, raise_server_exceptions=False)


def _rows_in_flight(xw):
    return InFlight(lambda: _client().post(f"/crosswalks/own/{xw}/mappings", headers=HDR,
                                           json=[{"from_code": "6100", "to_code": "U1"}]))


def _retirement_in_flight(xw, reason="loaded from the wrong ledger extract"):
    return InFlight(lambda: _client().post(f"/crosswalks/own/{xw}/retire", headers=HDR,
                                           json={"reason": reason}))


def _reasons(Session, ids):
    s = Session()
    try:
        return {v: s.get(Crosswalk, i).retirement_reason for v, i in sorted(ids.items())}
    finally:
        s.close()


def _on_postgresql(engine):
    return engine.dialect.name == "postgresql"


# --- an organisation's crosswalk table, retired while rows are being added ----------------

@pytest.mark.parametrize("retired", ["fy27", "fy26"], ids=["same table", "control"])
def test_rows_sent_while_their_table_s_retirement_commits_wait_and_are_refused(race,
                                                                              retired):
    """The retirement has written and not committed when the rows' request takes its
    lock. That lock is a conditional UPDATE (`retired_at IS NULL`): on PostgreSQL it waits
    for the retirement's row lock and is evaluated again against what the retirement
    committed, so nothing is added and the answer is the 409 the table's retirement earns.
    A plain re-read there saw the table still live, the retirement not yet committed, and
    the rows went into a retired table under a 200. Control: the retirement is of the
    other version, so the rows go in, and on PostgreSQL without waiting at all."""
    Session, ids = race
    engine = Session.kw["bind"]
    with AtStatement(engine, **RETIREMENT, hold=True) as retirement, \
            AtStatement(engine, (ROWS_GUARD, ROWS_INSERT)) as rows_write:
        retiring = _retirement_in_flight(ids[retired])
        assert retirement.reached.wait(30), f"the retirement never wrote: {retiring!r}"
        adding = _rows_in_flight(ids["fy27"])
        waited = until_it_waits(engine, rows_write, lambda: not adding.is_alive())
        retirement.release()
        added, done = adding.answered(), retiring.answered()
    assert done.status_code == 200 and done.json().get("retired") is True, done.text
    if retired == "fy26":
        assert added.status_code == 200 and added.json().get("added") == 1, added.text
        assert _rows(Session, ids["fy27"]) == [("6100", "U1")]
        if _on_postgresql(engine):
            assert waited == [], f"a lock on another table's row held the rows: {waited}"
        return
    assert added.status_code == 409, added.text
    assert "nothing was added" in added.json()["detail"]
    assert _rows(Session, ids["fy27"]) == []
    if _on_postgresql(engine):
        assert waited and all(q.startswith(ROWS_GUARD) for q in waited), waited


@pytest.mark.parametrize("retired", ["fy27", "fy26"], ids=["same table", "control"])
def test_a_retirement_sent_while_rows_are_going_in_waits_for_them(race, retired):
    """The rows' request has taken its lock and not yet inserted when the retirement
    arrives. The retirement waits for those rows to commit, then retires the table with
    them in it: the rows went in while the table was live. Without the lock the
    retirement committed first and the rows landed after it, in a retired table; the
    stored state is the same either way, so what is pinned is the wait, which only
    PostgreSQL shows. Control: the retirement is of the other version and waits for
    nothing there."""
    Session, ids = race
    engine = Session.kw["bind"]
    with AtStatement(engine, ROWS_INSERT, hold=True, after=False) as inserting, \
            AtStatement(engine, **RETIREMENT) as retirement:
        adding = _rows_in_flight(ids["fy27"])
        assert inserting.reached.wait(30), f"the rows never reached their insert: {adding!r}"
        retiring = _retirement_in_flight(ids[retired])
        waited = until_it_waits(engine, retirement, lambda: not retiring.is_alive())
        inserting.release()
        added, done = adding.answered(), retiring.answered()
    assert added.status_code == 200 and added.json().get("added") == 1, added.text
    assert done.status_code == 200 and done.json().get("retired") is True, done.text
    assert _rows(Session, ids["fy27"]) == [("6100", "U1")]
    if not _on_postgresql(engine):
        return
    if retired == "fy26":
        assert waited == [], f"a lock on another table's row held the retirement: {waited}"
    else:
        assert waited and all(q.startswith(RETIREMENT["starts"]) for q in waited), (
            f"the retirement did not wait for the rows going in: {waited}")


@pytest.mark.parametrize("second", ["fy27", "fy26"], ids=["same table", "control"])
def test_a_second_retirement_sent_while_the_first_commits_waits_and_keeps_it(race, second):
    """Two retirements of one table: the first has written and not committed when the
    second sends its own. That is a conditional UPDATE (`retired_at IS NULL`) too: on
    PostgreSQL it waits for the first's row lock and is evaluated again against what the
    first committed, so it matches nothing, and the first's when, who and why stand,
    answered as idempotent. Unconditional, the second overwrote them under a 200 saying it
    retired the table. Control: the second retires the other version, which waits for
    nothing on PostgreSQL."""
    Session, ids = race
    engine = Session.kw["bind"]
    with AtStatement(engine, **RETIREMENT, hold=True) as first_wrote, \
            AtStatement(engine, **RETIREMENT, skip=1) as second_writes:
        first = _retirement_in_flight(ids["fy27"], "the first reason")
        assert first_wrote.reached.wait(30), f"the first retirement never wrote: {first!r}"
        again = _retirement_in_flight(ids[second], "a second reason")
        waited = until_it_waits(engine, second_writes, lambda: not again.is_alive())
        first_wrote.release()
        done, twice = first.answered(), again.answered()
    assert done.status_code == 200 and done.json().get("retired") is True, done.text
    assert twice.status_code == 200, twice.text
    if second == "fy26":
        assert twice.json().get("retired") is True, twice.text
        assert _reasons(Session, ids) == {"fy26": "a second reason", "fy27": "the first reason"}
        if _on_postgresql(engine):
            assert waited == [], f"a lock on another table's row held the retirement: {waited}"
        return
    assert (twice.json().get("retired"), twice.json().get("idempotent")) == (False, True), (
        twice.text)
    assert twice.json()["crosswalk"]["retirement_reason"] == "the first reason"
    assert _reasons(Session, ids) == {"fy26": None, "fy27": "the first reason"}
    if _on_postgresql(engine):
        assert waited and all(q.startswith(RETIREMENT["starts"]) for q in waited), waited


# --- a PACT figure, withdrawn while a person's binding to it commits -----------------------

DEPRECATE = "UPDATE PRODUCT_FOOTPRINTS"


@pytest.mark.parametrize("superseded", [True, False], ids=["superseded", "control"])
@pytest.mark.parametrize("path", ["bind", "override", "approve"])
def test_a_correction_sent_while_a_binding_commits_waits_and_then_releases_it(
        live, path, superseded):
    """The person's binding is written, and looked at again under that write: the
    footprint is Active. Before it commits, the supplier's correction arrives. On
    PostgreSQL that look share-locked the footprint (FOR SHARE), so the correction's
    UPDATE deprecating it waits for the binding to commit, and the correction's own
    release then sees the binding and unbinds it. Without the share lock the correction
    committed first, its release looked before the binding was committed and found
    nothing, and the binding committed after it, resting on the withdrawn figure with
    nothing left to release it. Control: the correction supersedes a footprint this
    tenant never held, so nothing waits and the binding stands."""
    a, fa, aid, call, action = _a_person_binds(live, path)
    engine = live["engine"]
    with AtStatement(engine, FIRST_WRITE) as wrote, \
            AtStatement(engine, "SELECT", has=("FROM PRODUCT_FOOTPRINTS",), hold=True,
                        when=wrote.sent.is_set) as looked, \
            AtStatement(engine, ("INSERT INTO PRODUCT_FOOTPRINTS", DEPRECATE)) as fixing:
        binding = InFlight(call)
        assert looked.reached.wait(30), f"the binding was never looked at: {binding!r}"
        correction = InFlight(lambda: _client().post(
            "/pact/footprints/import", headers=live["hdr"], json=_correction(a, superseded)))
        waited = until_it_waits(engine, fixing, lambda: not correction.is_alive())
        looked.release()
        bound, fixed = binding.answered(), correction.answered()
    assert bound.status_code == 200, bound.text
    assert fixed.status_code == 200, fixed.text
    if not superseded:
        assert fixed.json()["bindings_released"] == 0, fixed.json()
        assert _row(live, aid)[0] == fa
        if _on_postgresql(engine):
            assert waited == [], f"a correction of another footprint waited: {waited}"
        return
    assert fixed.json()["bindings_released"] == 1, fixed.json()
    assert _row(live, aid) == (None, "needs_review", "pact_footprint_withdrawn")
    assert [e[0] for e in _journal(live, aid)][-2:] == [action, "unmapped"], _journal(live, aid)
    if _on_postgresql(engine):
        assert waited and all(q.startswith(DEPRECATE) for q in waited), waited

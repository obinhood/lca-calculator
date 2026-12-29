"""A void that meets another request in flight: each is decided on what the other committed.

A void answers that no run counts the row from then on. A run that had read the row and
not yet committed made that false: it committed the row's 16,997.20 kg after the void had
answered 200. The run now looks again as it commits (pact_withdrawal.compute_current,
activity_void.voided_meanwhile) and is computed again without the row. A run that has
already written its line on the row is waited for, and named by the void.

The rest are one row's writers: a second void, an erasure, a reviewer's decision, a
supplier factor's binding and the automatic mapping pass. Each case runs on SQLite and on
PostgreSQL, one request held at a statement while the other arrives
(tests/postgres_util.py), so no outcome depends on how fast anything runs; on PostgreSQL
the server shows what waits. The controls differ in the cause alone.
"""
import shutil

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import SessionLocal, _make_engine
from tests.postgres_util import BACKENDS, AtStatement, InFlight, until_it_waits
from tests.report_gates_util import ADMIN, ELEC_KG_PER_KWH, Api, seeded  # noqa: F401
from tests.test_activity_void import OTHER, WHY, WRONG, pack, rows_of, said, total, uploaded
from tests.test_automap_transitions import _skip_notes, parked
from tests.test_pact import _doc
from tests.test_pact_withdrawn_concurrency import before_first

RUN_INSERT = "INSERT INTO CALCULATION_RUNS"
LINES_INSERT = "INSERT INTO EMISSION_LINE_ITEMS"
VOID = dict(starts="UPDATE ACTIVITIES SET", has=("VOIDED_AT=", "VOID_REASON="))
LOCKS = ("UPDATE ORGANISATIONS SET NAME", "UPDATE ACTIVITIES SET", "SELECT ACTIVITIES")
BOTH = pytest.approx(102000 * ELEC_KG_PER_KWH)            # 17,337.144 kg
WITHOUT = pytest.approx(2000 * ELEC_KG_PER_KWH)           # 339.944 kg


@pytest.fixture(params=BACKENDS)
def live(request, tmp_path, seeded, monkeypatch):  # noqa: F811
    """The seeded app on either database, every request on a connection of its own."""
    if request.param == "postgresql":
        engine = request.getfixturevalue("seeded_postgres_engine")
    else:
        shutil.copyfile(seeded, tmp_path / "app.db")
        engine = _make_engine(f"sqlite:///{tmp_path / 'app.db'}",
                              connect_args={"check_same_thread": False, "timeout": 60})
    Session = sessionmaker(**{**SessionLocal.kw, "bind": engine})
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN)
    monkeypatch.delenv("REGISTRATION_TOKEN", raising=False)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    try:
        out = Api(_client(), Session)
        out.engine = engine
        yield out
    finally:
        main_mod.app.dependency_overrides.clear()
        engine.dispose()


def _client():
    return TestClient(main_mod.app, raise_server_exceptions=False)


def _voiding(o, aid, reason=WHY):
    return _client().post(f"/activities/{aid}/void", headers=o.h, json={"reason": reason})


def _running(o):
    return _client().post("/calculate/run", headers=o.h)


def _runs(live):
    from app.models import CalculationRun
    with live.Session() as db:
        return [i for (i,) in db.query(CalculationRun.id).order_by(CalculationRun.id)]


def _on_postgresql(live):
    return live.engine.dialect.name == "postgresql"


# --- a run in flight ------------------------------------------------------------------------

@pytest.mark.parametrize("which", ["counted", "control"])
def test_a_run_that_read_a_row_voided_since_is_computed_again_without_it(live, which):
    """The void commits after the run read its activities and before it wrote anything. The
    control voids nothing: the same run, held at the same point, keeps both rows."""
    o = live.org("Reading")
    wrong, _ = uploaded(o, WRONG, OTHER)
    with before_first(live.engine, RUN_INSERT, lambda: (
            _voiding(o, wrong) if which == "counted" else True)) as fired:
        run = o.run()
    assert _runs(live) == [run]                              # the first attempt left nothing
    if which == "control":
        assert fired == [True] and total(o, run) == BOTH
        return
    assert fired[0].status_code == 200 and fired[0].json()["runs_that_froze_it"] == []
    assert total(o, run) == WITHOUT
    assert o.ok(o.get("/results/summary", run_id=run))["coverage"]["stale"] is False


def test_a_void_waits_for_a_run_writing_its_line_and_names_it(live):
    """The run has written its lines and not committed. The void waits for it, so the
    answer names the run that froze the row, and the run reads as stale from then on."""
    o = live.org("Writing")
    wrong, _ = uploaded(o, WRONG, OTHER)
    with AtStatement(live.engine, LINES_INSERT, hold=True) as writing, \
            AtStatement(live.engine, LOCKS, when=lambda: writing.reached.is_set()) as voids:
        running = InFlight(lambda: _running(o))
        assert writing.reached.wait(30), f"the run never wrote its lines: {running!r}"
        voiding = InFlight(lambda: _voiding(o, wrong))
        waited = until_it_waits(live.engine, voids, lambda: not voiding.is_alive())
        writing.release()
        ran, done = running.answered(), voiding.answered()
    assert waited, "the void did not wait for the run"
    assert ran.status_code == 200, ran.text[:300]
    run = ran.json()["run"]["id"]
    assert done.status_code == 200 and done.json()["runs_that_froze_it"] == [run], done.text
    assert total(o, run) == BOTH
    now = pack(o, run)
    assert now["sections"]["7_completeness_controls"]["stale"] is True
    assert [v["activity_id"] for v in now["current_state"]["activities_voided_since"]] == [wrong]


def test_a_run_whose_every_attempt_meets_a_void_writes_nothing_and_says_so(live):
    """Three attempts, a row voided inside each: 503 naming the last, and no run. Sent
    again with nothing voided meanwhile, it counts what is left."""
    from sqlalchemy import event
    o = live.org("Attempts")
    ids = uploaded(o, *[("2025-02-15", "electricity", "", f"typo {n}", 1000 * n, "kWh", "GB")
                        for n in (1, 2, 3)], OTHER)
    left, busy = ids[:3], []

    def hook(conn, cursor, statement, *_):
        if " ".join(statement.split()).upper().startswith(RUN_INSERT) and left and not busy:
            busy.append(1)
            assert _voiding(o, left.pop(0)).status_code == 200
            busy.clear()
    event.listen(live.engine, "before_cursor_execute", hook)
    try:
        r = _running(o)
    finally:
        event.remove(live.engine, "before_cursor_execute", hook)
    assert r.status_code == 503 and left == [], r.text[:500]
    assert f"activity {ids[2]} was voided while this run was computing" in said(r), r.text
    assert r.json()["error"]["context"]["voided"] == [ids[2]]
    assert _runs(live) == []
    assert total(o, o.run()) == WITHOUT


def test_a_void_outside_the_runs_period_does_not_send_it_round_again(live):
    o = live.org("Elsewhere")
    p = o.period("Q1", "2025-01-01", "2025-03-31")
    later, _ = uploaded(o, ("2025-09-15", "electricity", "", "Q3", 500, "kWh", "GB"), OTHER)
    with before_first(live.engine, RUN_INSERT, lambda: _voiding(o, later)) as fired, \
            AtStatement(live.engine, RUN_INSERT, skip=1) as again:
        run = o.run(p)
    assert fired[0].status_code == 200 and not again.sent.is_set()
    assert total(o, run) == WITHOUT


# --- the row's other writers ------------------------------------------------------------------

def test_two_voids_at_once_leave_one_and_the_other_is_told(live):
    o = live.org("Twice")
    (wrong,) = uploaded(o, WRONG)
    with AtStatement(live.engine, **VOID, hold=True) as first, \
            AtStatement(live.engine, LOCKS, when=lambda: first.reached.is_set()) as second:
        one = InFlight(lambda: _voiding(o, wrong, "the first"))
        assert first.reached.wait(30), f"the first void never wrote: {one!r}"
        two = InFlight(lambda: _voiding(o, wrong, "the second"))
        waited = until_it_waits(live.engine, second, lambda: not two.is_alive())
        first.release()
        done, refused = one.answered(), two.answered()
    assert waited and done.status_code == 200, done.text[:300]
    assert refused.status_code == 409 and "final" in said(refused), refused.text[:300]
    assert rows_of(o)[wrong]["void_reason"] == "the first"


def test_a_void_that_waited_for_the_rows_erasure_finds_nothing(live):
    o = live.org("Gone")
    wrong, other = uploaded(o, WRONG, OTHER)
    with AtStatement(live.engine, "DELETE FROM ACTIVITIES", hold=True) as erasure, \
            AtStatement(live.engine, LOCKS, when=lambda: erasure.reached.is_set()) as voids:
        erasing = InFlight(lambda: _client().delete(f"/activities/{wrong}", headers=o.h))
        assert erasure.reached.wait(30), f"the erasure never wrote: {erasing!r}"
        voiding = InFlight(lambda: _voiding(o, wrong))
        waited = until_it_waits(live.engine, voids, lambda: not voiding.is_alive())
        erasure.release()
        assert erasing.answered().status_code == 200
        r = voiding.answered()
    assert waited and r.status_code == 404, r.text[:300]
    assert set(rows_of(o)) == {other}


def test_a_void_waits_for_the_screen_being_written_and_settles_what_it_found(live):
    """The screen has read two copies of a bill and is writing its finding when the second
    copy is voided. A void that did not wait settled nothing, and the finding then opened
    said a bill counted once was counted twice, until somebody screened again. The finding
    references the first copy, so on PostgreSQL only the organisation's lock holds this."""
    o = live.org("Screening")
    _, wrong = uploaded(o, OTHER, OTHER)
    with AtStatement(live.engine, "INSERT INTO ACTIVITY_FINDINGS", hold=True) as finding, \
            AtStatement(live.engine, LOCKS, when=lambda: finding.reached.is_set()) as voids:
        screening = InFlight(lambda: _client().post("/activities/screen", headers=o.h))
        assert finding.reached.wait(30), f"the screen found nothing: {screening!r}"
        voiding = InFlight(lambda: _voiding(o, wrong))
        waited = until_it_waits(live.engine, voids, lambda: not voiding.is_alive())
        finding.release()
        assert screening.answered().status_code == 200
        r = voiding.answered()
    assert waited and r.status_code == 200, r.text[:300]
    (f,) = [f for f in o.ok(o.get("/activities/findings"))["findings"]
            if f["check_code"] == "duplicate_row"]
    assert (r.json()["findings_superseded"], f["status"]) == ([f["id"]], "superseded")


def test_a_suppliers_correction_does_not_release_a_line_voided_as_it_looked(live):
    """The release has read the line and is about to write it when the void commits: the
    voided line keeps its binding, unjournalled."""
    o = live.org("Releasing")
    held = o.ok(o.post("/pact/footprints/import", _doc()))
    fid = o.ok(o.post(f"/pact/footprints/{held['id']}/materialise"))["factor_id"]
    (aid,) = uploaded(o, ("2026-06-15", "resin", "", "PP one", 100, "kg", "DE"))
    o.ok(o.post(f"/pact/factors/{fid}/bind", activity_ids=str(aid)))
    with before_first(live.engine, "UPDATE ACTIVITIES SET", lambda: _voiding(o, aid),
                      has=("FACTOR_ID=",), lacks=("VOIDED_AT=",)) as fired:
        out = o.ok(o.post("/pact/footprints/import", _doc(
            id="3893bb5d-da16-4dc1-9185-11d97476c255", precedingPfIds=[held["pf_id"]],
            pcf={"pcfExcludingBiogenicUptake": "38.0", "fossilGhgEmissions": "37.2"})))
    assert fired and fired[0].status_code == 200, fired
    assert out["bindings_released"] == 0, out
    assert rows_of(o)[aid]["factor_id"] == fid


def _in_review(live, o):
    """A row in FR proposed a GB-only factor: (its id, that factor's id)."""
    live.load_factors("category,subcategory,unit,value,geography,year,gwp_set\n"
                      "castings,,kg,2.0,GB,2024,AR6\n")
    (aid,) = uploaded(o, ("2025-02-15", "castings", "", "Paris", 100, "kg", "FR"))
    (q,) = o.ok(o.get("/mappings/review"))["activities"]
    return aid, q["suggested_factor"]["id"]


@pytest.mark.parametrize("decision", ["approve", "override"])
def test_a_decision_that_waited_for_the_void_is_refused(live, decision):
    o = live.org("Decided")
    aid, factor = _in_review(live, o)
    before = rows_of(o)[aid]
    query = {"factor_id": factor} if decision == "override" else None
    with AtStatement(live.engine, **VOID, hold=True) as voids, \
            AtStatement(live.engine, LOCKS, when=lambda: voids.reached.is_set()) as deciding:
        voiding = InFlight(lambda: _voiding(o, aid))
        assert voids.reached.wait(30), f"the void never wrote: {voiding!r}"
        decided = InFlight(lambda: _client().post(f"/mappings/{aid}/{decision}",
                                                  headers=o.h, params=query))
        waited = until_it_waits(live.engine, deciding, lambda: not decided.is_alive())
        voids.release()
        assert voiding.answered().status_code == 200
        r = decided.answered()
    assert waited and r.status_code == 409 and "voided activity" in said(r), r.text[:300]
    after = rows_of(o)[aid]
    assert (after["factor_id"], after["mapping_status"]) == (
        before["factor_id"], before["mapping_status"]) and after["voided_at"]
    actions = [e["action"] for e in o.ok(o.get("/mappings/audit", activity_id=aid))["events"]]
    assert "approved" not in actions and "overridden" not in actions, actions


def test_a_void_waits_for_the_decision_being_written(live):
    """The other order: the decision stands, journalled, and then the row is voided."""
    o = live.org("Deciding")
    aid, factor = _in_review(live, o)
    with AtStatement(live.engine, "UPDATE ACTIVITIES SET", has=("MAPPING_STATUS=",),
                     hold=True) as decision, \
            AtStatement(live.engine, LOCKS, when=lambda: decision.reached.is_set()) as voids:
        deciding = InFlight(lambda: _client().post(f"/mappings/{aid}/approve", headers=o.h))
        assert decision.reached.wait(30), f"the decision never wrote: {deciding!r}"
        voiding = InFlight(lambda: _voiding(o, aid))
        waited = until_it_waits(live.engine, voids, lambda: not voiding.is_alive())
        decision.release()
        assert deciding.answered().status_code == 200
        r = voiding.answered()
    assert waited and r.status_code == 200, r.text[:300]
    row = rows_of(o)[aid]
    assert (row["factor_id"], row["mapping_status"]) == (factor, "approved") and row["voided_at"]


def test_the_automatic_pass_does_not_map_a_row_voided_while_it_proposed(live, monkeypatch):
    """A pass reads its rows, proposes for each, and writes. The void changes no mapping
    column, so the pass's compare-and-set found the row as it had read it and bound it."""
    o = live.org("Passing")
    voided, kept = uploaded(o, ("2025-02-15", "unobtainium", "", "castings", 500, "kg", "GB"),
                            ("2025-03-15", "unobtainium", "", "forgings", 70, "kg", "GB"))
    before = rows_of(o)[voided]
    live.load_factors("category,subcategory,unit,value,geography,year,gwp_set\n"
                      "unobtainium,,kg,2.0,GB,2024,AR6\n")
    with parked(monkeypatch, "castings", lambda: _voiding(o, voided)) as fired:
        body = o.upload([OTHER], name="later.csv")
    assert fired[0].status_code == 200, fired[0].text[:300]
    after = rows_of(o)
    assert (after[voided]["factor_id"], after[voided]["mapping_status"]) == (
        None, before["mapping_status"])
    assert after[kept]["factor_id"] is not None
    (note,) = _skip_notes(body)
    assert f"activity {voided}." in note and "a void, or an erasure" in note, note
    events = o.ok(o.get("/mappings/audit", activity_id=voided))["events"]
    assert all(e["to_factor_id"] is None for e in events), events


def test_a_supplier_factor_is_not_bound_to_a_row_voided_after_its_id_was_checked(live,
                                                                                 monkeypatch):
    from app.services import pact_factor
    o = live.org("Binding")
    held = o.ok(o.post("/pact/footprints/import", _doc()))
    fid = o.ok(o.post(f"/pact/footprints/{held['id']}/materialise"))["factor_id"]
    voided, kept = uploaded(o, ("2026-06-15", "resin", "", "PP one", 100, "kg", "DE"),
                            ("2026-07-15", "resin", "", "PP two", 200, "kg", "DE"))
    real, answers = pact_factor.bind_activities, []

    def after_the_check(*args, **kw):
        answers.append(_voiding(o, voided))
        return real(*args, **kw)
    monkeypatch.setattr(pact_factor, "bind_activities", after_the_check)
    r = o.post(f"/pact/factors/{fid}/bind", activity_ids=f"{voided},{kept}")
    assert answers[0].status_code == 200, answers[0].text[:300]
    assert r.status_code == 409 and f"voided activity: [{voided}]" in said(r), r.text[:300]
    assert {a["factor_id"] for a in rows_of(o).values()} == {None}       # nothing bound

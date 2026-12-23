"""A correction, a retirement or a withdrawal is written only to the meter it read.

Reproduced on main (06516aa) through the API, on the app's own SQLite engine (a file, a
connection per session): each of these read the meter, checked the change against it,
and wrote it unconditionally. Another request that committed between the read and the
write was not seen:
  * a correction of a meter withdrawn meanwhile: 200, the withdrawn row corrected, and a
    `corrected` revision after the `withdrawn` one (withdrawal is documented as final);
  * two withdrawals: 200 and 200, the second reason over the first;
  * two corrections of one point: 200 and 200, the second recording a `before` the field
    no longer held ("007", when it held "7");
  * a retirement of a meter withdrawn meanwhile: 200;
  * a retirement racing a correction of active_from: an unhandled IntegrityError (a 500)
    from the window CHECK, ck_hourly_meter_window;
  * a correction of active_from racing a retirement: 409 "meter 'W' is already
    registered", false: the database had refused the inverted window.
A session that loaded the meter before another request withdrew it was not refused either.

The other request runs as the race tests run theirs (test_hourly_meter_register_race):
in its OWN session, through the service function the endpoint calls, right after this
request's check that the meter is not withdrawn. Every test asserts a status code and
the rows, so on main it FAILS rather than errors; each race has its control, the same
request with no other request in between, which is accepted.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import app.services.hourly_meter_corrections as corrections
import app.services.hourly_meter_register as reg
from app import main as main_mod
from app.models import HourlyMeter
from tests.meter_register_util import api, register
from tests.test_hourly_meter_register_race import _app_engine_api

OTHER = dict(actor="user:other@x.test", actor_user_id=None, now="2027-03-01T00:00:00+00:00")
MEANWHILE = "changed by another request meanwhile"


def _service(name):
    """The service function an endpoint calls. retire is now with the other changes to a
    registration (hourly_meter_corrections); on main it is in the register."""
    return getattr(corrections, name, None) or getattr(reg, name)


@pytest.fixture
def files(tmp_path):
    """The API on a SQLite file behind the app's own engine, answering a server error
    with a 500 instead of raising it into the test."""
    try:
        _, hdr, engine = _app_engine_api(tmp_path)
        yield TestClient(main_mod.app, raise_server_exceptions=False), hdr, engine
        engine.dispose()
    finally:
        main_mod.app.dependency_overrides.clear()


def _interleave(monkeypatch, engine, other):
    """Run `other(session, organisation_id, meter_id)` in its own session, committed, the
    first time this request has checked that the meter is not withdrawn: between this
    request's read of the meter and its write."""
    Session2, fired = sessionmaker(bind=engine), []
    for module in (reg, corrections):
        def hook(m, real=module.refuse_if_withdrawn):
            real(m)
            if not fired:
                fired.append(1)
                with Session2() as s2:
                    other(s2, m.organisation_id, m.id)
        monkeypatch.setattr(module, "refuse_if_withdrawn", hook)
    return fired


def _withdraw(why):
    return lambda s, org, mid: corrections.withdraw(s, org, mid, reason=why, **OTHER)


def _correct(**fields):
    return lambda s, org, mid: corrections.correct(
        s, org, mid, fields=fields, reason="the other request's correction", **OTHER)


def _retire(day):
    return lambda s, org, mid: _service("retire")(s, org, mid, active_to=day, **OTHER)


def _race(files, monkeypatch, raced, other, method, body, **registration):
    """Register a meter, then send `method` (correct, withdraw or retire) with `body`;
    when `raced`, `other` commits between its read and its write."""
    client, hdr, engine = files
    m = client.post("/hourly/meters", headers=hdr,
                    params={"metering_point": "W", **registration}).json()
    fired = _interleave(monkeypatch, engine, other) if raced else [1]
    r = client.post(f"/hourly/meters/{m['id']}/{method}", headers=hdr,
                    **({"params": body} if method == "retire" else {"json": body}))
    assert fired, "the other request never ran"
    with engine.connect() as c:
        row = c.execute(text("SELECT metering_point, active_from, active_to, withdrawn_at, "
                             "withdrawal_reason FROM hourly_meters WHERE id = :i"),
                        {"i": m["id"]}).mappings().one()
        acts = [a for (a,) in c.execute(text(
            "SELECT action FROM hourly_meter_revisions WHERE hourly_meter_id = :i "
            "ORDER BY id"), {"i": m["id"]})]
    return r, dict(row), acts


RACED = pytest.mark.parametrize("raced", [True, False], ids=["raced", "control_alone"])


@RACED
def test_a_correction_of_a_meter_withdrawn_meanwhile_is_refused(files, monkeypatch, raced):
    r, row, acts = _race(files, monkeypatch, raced, _withdraw("never this organisation's"),
                         "correct", {"metering_point": "7", "reason": "typo"})
    if not raced:
        assert (r.status_code, row["metering_point"], acts) == (
            200, "7", ["registered", "corrected"]), r.text
        return
    assert r.status_code == 409, r.text
    assert MEANWHILE in r.json()["detail"] and "withdrawn" in r.json()["detail"]
    assert row["metering_point"] == "W" and row["withdrawn_at"] is not None
    assert acts == ["registered", "withdrawn"]


@RACED
def test_a_second_withdrawal_racing_the_first_is_refused(files, monkeypatch, raced):
    r, row, acts = _race(files, monkeypatch, raced, _withdraw("first: a duplicate of HQ"),
                         "withdraw", {"reason": "second: the neighbour's meter"})
    if not raced:
        assert (r.status_code, row["withdrawal_reason"]) == (
            200, "second: the neighbour's meter"), r.text
        return
    assert r.status_code == 409, r.text
    assert MEANWHILE in r.json()["detail"]
    assert row["withdrawal_reason"] == "first: a duplicate of HQ"
    assert acts == ["registered", "withdrawn"]


@RACED
def test_a_correction_racing_another_correction_is_refused(files, monkeypatch, raced):
    """The loser would have recorded `before: "W"` over a field that held "7"."""
    r, row, acts = _race(files, monkeypatch, raced, _correct(metering_point="7"),
                         "correct", {"metering_point": "07", "reason": "load says 07"})
    if not raced:
        assert (r.status_code, row["metering_point"]) == (200, "07"), r.text
        return
    assert r.status_code == 409, r.text
    assert MEANWHILE in r.json()["detail"] and "metering_point" in r.json()["detail"]
    assert row["metering_point"] == "7" and acts == ["registered", "corrected"]


@RACED
def test_a_retirement_of_a_meter_withdrawn_meanwhile_is_refused(files, monkeypatch, raced):
    r, row, acts = _race(files, monkeypatch, raced, _withdraw("registered in error"),
                         "retire", {"active_to": "2027-01-31"})
    if not raced:
        assert (r.status_code, row["active_to"]) == (200, "2027-01-31"), r.text
        return
    assert r.status_code == 409, r.text
    assert MEANWHILE in r.json()["detail"] and "withdrawn" in r.json()["detail"]
    assert row["active_to"] is None and row["withdrawn_at"] is not None
    assert acts == ["registered", "withdrawn"]


# --- two changes to the active days, each valid against what it read ----------------------

@RACED
def test_a_retirement_racing_a_later_first_day_is_a_409_not_a_500(files, monkeypatch, raced):
    """Each was valid against the meter it read; together, active_to 2027-01-10 is before
    active_from 2027-02-01. On main the database's CHECK refused it: a 500."""
    r, row, acts = _race(files, monkeypatch, raced, _correct(active_from="2027-02-01"),
                         "retire", {"active_to": "2027-01-10"}, active_from="2027-01-01")
    if not raced:
        assert (r.status_code, row["active_to"]) == (200, "2027-01-10"), r.text
        return
    assert r.status_code == 409, r.text
    assert MEANWHILE in r.json()["detail"] and "active_from" in r.json()["detail"]
    assert (row["active_from"], row["active_to"]) == ("2027-02-01", None)
    assert acts == ["registered", "corrected"]


@RACED
def test_a_later_first_day_racing_a_retirement_is_not_called_a_duplicate(
        files, monkeypatch, raced):
    """On main: 409 "meter 'W' is already registered", which no registration was."""
    r, row, acts = _race(files, monkeypatch, raced, _retire("2027-01-10"), "correct",
                         {"active_from": "2027-02-01", "reason": "commissioned in February"},
                         active_from="2027-01-01")
    if not raced:
        assert (r.status_code, row["active_from"]) == (200, "2027-02-01"), r.text
        return
    assert r.status_code == 409, r.text
    assert "already registered" not in r.json()["detail"]
    assert MEANWHILE in r.json()["detail"] and "active_to" in r.json()["detail"]
    assert (row["active_from"], row["active_to"]) == ("2027-01-01", "2027-01-10")
    assert acts == ["registered", "retired"]


# --- the database's own refusal, answered with its true reason ------------------------------

def test_a_window_only_the_database_refuses_is_a_409_saying_so(files, monkeypatch):
    """The check before the write is what keeps the window CHECK from firing; take it away
    and the database refuses. On main that refusal read "is already registered"."""
    monkeypatch.setattr(corrections, "valid_window", lambda start, stop: None)
    r, row, acts = _race(files, monkeypatch, False, None, "correct",
                         {"active_from": "2027-02-01", "reason": "commissioned in February"},
                         active_from="2027-01-01", active_to="2027-01-10")
    assert r.status_code == 409, r.text
    assert "already registered" not in r.json()["detail"]
    assert "active_to would be before active_from" in r.json()["detail"]
    assert (row["active_from"], row["active_to"]) == ("2027-01-01", "2027-01-10")
    assert acts == ["registered"]


def test_a_retirement_the_database_refuses_is_a_409_not_a_500(files, monkeypatch):
    """The same race as above with retire's write made unconditional again, so it reaches
    the CHECK: retire answers the database's refusal, it does not raise it."""
    def unconditional(db, m, read, values):
        db.query(HourlyMeter).filter(HourlyMeter.id == m.id).update(
            {getattr(HourlyMeter, k): v for k, v in values.items()},
            synchronize_session=False)
    monkeypatch.setattr(corrections, "write_as_read", unconditional, raising=False)
    r, row, acts = _race(files, monkeypatch, True, _correct(active_from="2027-02-01"),
                         "retire", {"active_to": "2027-01-10"}, active_from="2027-01-01")
    assert r.status_code == 409, r.text
    assert "active_to would be before active_from" in r.json()["detail"]
    assert (row["active_from"], row["active_to"]) == ("2027-02-01", None)
    assert acts == ["registered", "corrected"]


# --- a session that read the meter before it was withdrawn ---------------------------------

@pytest.fixture
def env():
    yield from api()


@pytest.mark.parametrize("second", ["withdraw", "correct", "retire"])
def test_a_session_that_read_the_meter_before_its_withdrawal_changes_nothing(env, second):
    m = register(env, "007")
    stale = env["Session"]()
    held = stale.get(HourlyMeter, m["id"])          # loaded before, and kept loaded
    assert held.withdrawn_at is None
    r = env["client"].post(f"/hourly/meters/{m['id']}/withdraw", headers=env["hdr"],
                           json={"reason": "first"})
    assert r.status_code == 200, r.text
    args = dict(actor="org_key", actor_user_id=None, now="2099-01-01T00:00:00+00:00")
    call = {"withdraw": lambda: corrections.withdraw(
                stale, env["org_id"], m["id"], reason="second", **args),
            "correct": lambda: corrections.correct(
                stale, env["org_id"], m["id"], fields={"metering_point": "7"},
                reason="typo", **args),
            "retire": lambda: _service("retire")(
                stale, env["org_id"], m["id"], active_to="2027-01-31", **args)}[second]
    try:
        call()
        got = None
    except reg.RegisterRefused as exc:
        got = (exc.status, exc.detail)
    finally:
        stale.close()
    assert got is not None and got[0] == 409, got
    assert MEANWHILE in got[1] and "withdrawn" in got[1]
    with env["Session"]() as s:
        assert [tuple(x) for x in s.execute(text(
            "SELECT action, reason FROM hourly_meter_revisions WHERE hourly_meter_id = :i "
            "ORDER BY id"), {"i": m["id"]})] == [("registered", None), ("withdrawn", "first")]
        assert s.get(HourlyMeter, m["id"]).metering_point == "007"

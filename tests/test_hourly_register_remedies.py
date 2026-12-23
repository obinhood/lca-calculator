"""Each meter outside the register for a period is offered the remedy that applies to it.

A meter with load in a period is outside the register for it in one of two ways:
`not_registered` (no registration has its metering point and entity) or
`registered_for_other_dates` (it is registered, with active days that exclude the period).
The hourly report offered both the same remedy, "Register each (POST /hourly/meters)",
and for the second the API refuses it: the meter is registered, so a second live
registration is a 409 "already registered". The block note offered the same, and so did
the sentence for a meter whose only rows here cannot be read.

Now a meter registered for other dates is named with its registration and the call for
the end of its active days the period falls past: before its first day, correct that day;
after its last, move it (retire) or clear it (correct, active_to: null). A meter that is
not registered is still told to register. Each test follows the remedy the report printed
and reads the period verified afterwards.
"""
import pytest

from app.models import HourlyLoad
from tests.meter_register_util import (
    D2, api, csv_upload, register, report, retire, rows_for,
)

VERIFIED, INCOMPLETE = "verified_against_register", "register_incomplete"


@pytest.fixture
def env():
    yield from api()


def _said(env, period="d2"):
    cov = report(env, env[period])["hour_coverage"]
    return cov, (cov["warning"], cov["meter_register"]["note"])


def _register_refused(env, point):
    r = env["client"].post("/hourly/meters", headers=env["hdr"],
                           params={"metering_point": point})
    assert r.status_code == 409 and "already registered" in r.json()["detail"], r.text


def test_a_meter_retired_before_the_period_is_told_to_move_its_last_day(env):
    register(env, "A")
    c = register(env, "C", active_to="2027-01-01")
    csv_upload(env, rows_for("A", D2, 10) + rows_for("C", D2, 10))
    cov, said = _said(env)
    assert cov["meter_set"] == INCOMPLETE
    for text in said:
        assert "egister each" not in text, text           # "Register each", "register each"
        assert f"POST /hourly/meters/{c['id']}/retire" in text, text
        assert f"POST /hourly/meters/{c['id']}/correct, active_to: null" in text, text
        assert f"POST /hourly/meters/{c['id']}/correct, active_from" not in text, text
    _register_refused(env, "C")                            # the remedy main offered
    retire(env, c["id"], "2027-01-02")                     # the remedy offered now
    assert report(env, env["d2"])["hour_coverage"]["meter_set"] == VERIFIED


def test_a_meter_still_in_service_is_told_it_may_clear_its_last_day(env):
    """The other call it is offered, clearing the last day, is accepted too."""
    register(env, "A")
    c = register(env, "C", active_to="2027-01-01")
    csv_upload(env, rows_for("A", D2, 10) + rows_for("C", D2, 10))
    for text in _said(env)[1]:
        assert f"POST /hourly/meters/{c['id']}/correct, active_to: null" in text, text
    r = env["client"].post(f"/hourly/meters/{c['id']}/correct", headers=env["hdr"],
                           json={"active_to": None, "reason": "still in service"})
    assert r.status_code == 200, r.text
    assert report(env, env["d2"])["hour_coverage"]["meter_set"] == VERIFIED


def test_a_meter_registered_from_a_later_day_is_told_to_correct_its_first_day(env):
    register(env, "A")
    c = register(env, "C", active_from="2027-01-03")
    csv_upload(env, rows_for("A", D2, 10) + rows_for("C", D2, 10))
    _cov, said = _said(env)
    for text in said:
        assert "egister each" not in text, text
        assert f"POST /hourly/meters/{c['id']}/correct, active_from" in text, text
        assert f"POST /hourly/meters/{c['id']}/retire" not in text, text
    _register_refused(env, "C")
    r = env["client"].post(f"/hourly/meters/{c['id']}/correct", headers=env["hdr"],
                           json={"active_from": "2027-01-02", "reason": "in service then"})
    assert r.status_code == 200, r.text
    assert report(env, env["d2"])["hour_coverage"]["meter_set"] == VERIFIED


def test_beside_an_unregistered_meter_each_is_given_its_own(env):
    """The control: in the same period a meter that is not registered is still told to
    register, and following both remedies verifies the period."""
    register(env, "A")
    c = register(env, "C", active_to="2027-01-01")
    csv_upload(env, rows_for("A", D2, 10) + rows_for("B", D2, 10) + rows_for("C", D2, 10))
    _cov, said = _said(env)
    for text in said:
        assert "(POST /hourly/meters)" in text, text            # for B
        assert f"POST /hourly/meters/{c['id']}/retire" in text, text   # for C
    register(env, "B")
    retire(env, c["id"], "2027-01-02")
    assert report(env, env["d2"])["hour_coverage"]["meter_set"] == VERIFIED


def test_a_registered_meter_whose_only_rows_cannot_be_read_is_not_told_to_register(env):
    """Its only rows here have an hour that cannot be read, so they are this period's or
    not; registering the meter is refused, and correcting or deleting the rows is not."""
    csv_upload(env, rows_for("A", D2, 10))
    register(env, "A")
    r = register(env, "R", active_to="2026-12-31")
    with env["Session"]() as s:
        bad = HourlyLoad(organisation_id=env["org_id"], metering_point="R", kwh=5.0,
                         grid_region="GB", hour_start="2027-01-02T03:00:00+02:00:00")
        s.add(bad)
        s.commit()
        bad_id = bad.id
    cov, said = _said(env)
    (u,) = cov["meter_register"]["unreadable_load_not_in_register"]
    assert (u["register"], u["registered_as"]["id"]) == ("registered_for_other_dates", r["id"])
    for text in said:
        assert "egister each" not in text and "register any such meter" not in text, text
        assert "orrect or delete" in text, text
    _register_refused(env, "R")
    gone = env["client"].delete(f"/hourly/loads/{bad_id}", headers=env["hdr"])
    assert gone.status_code == 200, gone.text
    assert report(env, env["d2"])["hour_coverage"]["meter_set"] == VERIFIED


def test_the_count_of_meters_registered_for_other_dates_agrees_with_its_verb(env):
    register(env, "A")
    register(env, "C", active_to="2027-01-01")
    csv_upload(env, rows_for("A", D2, 10) + rows_for("C", D2, 10))
    warning = _said(env)[1][0]
    assert "1 meter(s) with load" in warning and "1 of them is registered" in warning, warning
    register(env, "E", active_to="2027-01-01")
    csv_upload(env, rows_for("E", D2, 10))
    warning = _said(env)[1][0]
    assert "2 of them are registered already" in warning, warning

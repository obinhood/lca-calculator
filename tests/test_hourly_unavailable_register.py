"""An hourly report that is not available still says which meters the register expected.

Reproduced on main (d0682bd) through the API: an organisation registered meters A, B and
C and uploaded no load. GET /reports/hourly_scope2 answered `available: false`, "no hourly
load data for this period; ...", with no `meter_set` and none of A, B or C anywhere in the
payload: the three meters it said it has, each silent, were not named.

Now, whenever the period has usable dates, the register is checked for it even with no
load scored: the reason names each registered meter expected in the period, and the
payload carries `meter_set` and `hour_coverage.meter_register` as an available one does
(`not_verified` with no register). A period that cannot be scoped (not found, no dates)
has no hours, so which meters were expected cannot be determined: `meter_set` is null,
never verified.

Names that may not exist on main are read with .get(), so on main these tests FAIL.
"""
import csv
import io
import json

import pytest

from app.models import HourlyLoad, ReportingPeriod
from tests.meter_register_util import api, register, report, retire
from tests.test_hourly_unavailable_controls import AMBIGUOUS_REASON

NO_LOAD = ("no hourly load data for this period; an hourly Scope 2 figure cannot be "
           "derived from annual consumption.")
VERIFIED, INCOMPLETE, NOT_VERIFIED = (
    "verified_against_register", "register_incomplete", "not_verified")
NO_METER = "no_registered_meter_in_period"
H = [f"2027-01-01T{h:02d}:00:00" for h in range(24)]


@pytest.fixture
def env():
    yield from api()


def _plant(env, *rows):
    with env["Session"]() as s:
        s.add_all(HourlyLoad(organisation_id=env["org_id"], metering_point=p,
                             hour_start=h, kwh=1.0, grid_region="GB") for p, h in rows)
        s.commit()


def _undated(env):
    with env["Session"]() as s:
        p = ReportingPeriod(organisation_id=env["org_id"], label="undated")
        s.add(p); s.commit()
        return p.id


def _three(env):
    """A and B (labelled) active on 2027-01-01; C retired before it."""
    a = register(env, "A")
    b = register(env, "B", label="Warehouse 3")
    register(env, "C", active_to="2026-12-31")
    return a, b


def _coverage(body):
    return body.get("hour_coverage") or {}


def test_a_period_with_no_load_names_every_registered_meter_it_expected(env):
    a, b = _three(env)
    body = report(env, env["d1"])
    assert body["available"] is False
    # The meter register's own wording follows (what to do about a silent meter).
    assert body["reason"].startswith(
        f"{NO_LOAD} 2 of the 2 registered meter(s) active during the period have no load "
        f"data in it at all: meter 'A' (register id {a['id']}, active from no recorded "
        f"start to no end); meter 'B' (register id {b['id']}, 'Warehouse 3', active from "
        f"no recorded start to no end); see hour_coverage.meter_register. A registered "
        f"meter is expected in every hour of a period it was active in.")
    assert "'C'" not in body["reason"]
    # The meter set is labelled as an available report labels it, in both places.
    assert body.get("meter_set") == _coverage(body).get("meter_set") == VERIFIED
    assert body["meter_set_note"].startswith("checked against the meter register")
    reg = _coverage(body)["meter_register"]
    assert (reg["status"], reg["registered_meters"], reg["expected_in_period"],
            reg["expected_without_load_data_count"]) == (VERIFIED, 3, 2, 2)
    assert [m["metering_point"] for m in reg["expected_without_load_data"]] == ["A", "B"]
    assert reg.get("register_read_as") == "as_it_stands_now"
    assert reg.get("register_last_changed_at") is not None
    assert _coverage(body)["warning"].startswith("2 of the 2 registered meter(s)")
    # The certificates block is still there, unchanged in kind.
    assert "cannot_match" in body["certificates"]


def test_a_withdrawn_meter_is_not_expected_in_a_period_with_no_load(env):
    a, b = _three(env)
    r = env["client"].post(f"/hourly/meters/{b['id']}/withdraw", headers=env["hdr"],
                           json={"reason": "never this organisation's meter"})
    assert r.status_code == 200, r.text
    body = report(env, env["d1"])
    assert body["reason"].startswith(
        f"{NO_LOAD} 1 of the 1 registered meter(s) active during the period have no load "
        f"data in it at all: meter 'A' (register id {a['id']}")
    assert "'B'" not in body["reason"]
    reg = _coverage(body).get("meter_register") or {}
    assert (reg.get("registered_meters"), reg.get("expected_in_period")) == (2, 1)


@pytest.mark.parametrize("how", ["starts_after_the_period", "retired_before_the_period"])
def test_a_register_with_no_meter_active_in_the_period_is_not_read_as_verified(env, how):
    """The register holds meter A, but A starts after D1 or was retired before it, and D1
    has no load: nothing was expected and nothing sent load, so nothing was checked. On
    main both read verified_against_register, "every registered meter active in the period
    is counted", over zero meters. Nor is it not_verified, which says there is no register
    at all: the register is there and holds no meter for the period ([] is not NULL)."""
    if how == "starts_after_the_period":
        a = register(env, "A", active_from="2027-01-02")
    else:
        a = register(env, "A")
        retire(env, a["id"], "2026-12-31")
    body = report(env, env["d1"])
    reg = _coverage(body)["meter_register"]
    assert body["available"] is False and body["reason"] == NO_LOAD
    assert (reg["registered_meters"], reg["expected_in_period"],
            reg["with_load_not_in_register_count"],
            reg["unreadable_load_not_in_register_count"]) == (1, 0, 0, 0)
    for where in (body, _coverage(body)):
        assert where.get("meter_set") not in (VERIFIED, NOT_VERIFIED, None)
        assert where["meter_set"] == reg["status"] == NO_METER
        assert where["meter_set_note"].startswith(
            "not verified: the meter register has no meter active in this period")
    assert reg["note"].startswith("No registered meter was active during any part of this "
                                  "period, and no meter has load in it")
    # The control varies the cause, not a label: once A is withdrawn there is no
    # register at all, and the same period reads not_verified.
    r = env["client"].post(f"/hourly/meters/{a['id']}/withdraw", headers=env["hdr"],
                           json={"reason": "never this organisation's meter"})
    assert r.status_code == 200, r.text
    body = report(env, env["d1"])
    assert body["meter_set"] == _coverage(body)["meter_set"] == NOT_VERIFIED
    assert _coverage(body)["meter_register"]["registered_meters"] == 0


def test_with_no_register_the_no_load_report_says_not_verified_and_its_reason_is_unchanged(env):
    body = report(env, env["d1"])
    assert body["reason"] == NO_LOAD
    assert body.get("meter_set") == NOT_VERIFIED
    assert body["meter_set_note"].startswith("not verified: this organisation has no meter "
                                             "register")
    reg = _coverage(body).get("meter_register") or {}
    assert (reg.get("status"), reg.get("registered_meters")) == (NOT_VERIFIED, 0)
    assert _coverage(body)["warning"] is None


@pytest.mark.parametrize("load", ["unreadable", "ambiguous"])
def test_withheld_load_is_judged_against_the_register_too(env, load):
    """Load rows exist but none can be scored. Expected meter A sent nothing and is named
    either way. Meter m holds the rows, and unregistered it is flagged either way: an
    ambiguous hour is m's own; an unreadable row's hour is unknown, so it may be this
    period's (it was once left unjudged, and the register read verified)."""
    a = register(env, "A")
    if load == "unreadable":
        _plant(env, ("m", "not-a-date"))
    else:
        _plant(env, ("m", H[3]), ("m", H[3] + "Z"))
    body = report(env, env["d1"])
    assert f"meter 'A' (register id {a['id']}" in body["reason"]
    if load == "ambiguous":
        assert body["reason"].startswith(AMBIGUOUS_REASON + " 1 of the 1 registered")
        assert body.get("meter_set") == INCOMPLETE
        reg = _coverage(body)["meter_register"]
        assert [(u["metering_point"], u["register"])
                for u in reg["with_load_not_in_register"]] == [("m", "not_registered")]
        assert "meter 'm' (not_registered)" in _coverage(body)["warning"]
    else:
        assert body["reason"].startswith("no readable hourly load data for this period; 1 "
                                         "stored load row(s)")
        assert body.get("meter_set") == INCOMPLETE
        reg = _coverage(body)["meter_register"]
        assert reg["with_load_not_in_register"] == []
        assert reg["unreadable_load_not_in_register"] == [
            {"metering_point": "m", "entity_id": None, "register": "not_registered"}]
        assert "hold stored load rows whose hour cannot be read: meter 'm' " \
               "(not_registered)" in _coverage(body)["warning"]


@pytest.mark.parametrize("why", ["not_found", "no_dates"])
def test_a_period_that_cannot_be_scoped_says_the_meter_set_cannot_be_judged(env, why):
    _three(env)
    asked = 999999 if why == "not_found" else _undated(env)
    body = report(env, asked)
    assert body["available"] is False
    assert "meter_set" in body and body["meter_set"] is None
    note = body.get("meter_set_note") or ""
    assert note.startswith("cannot be judged: ")
    assert "nothing here is checked against the meter register" in note
    # No register block, and nothing outside the certificates says verified.
    assert "hour_coverage" not in body
    shown = json.dumps({k: v for k, v in body.items() if k != "certificates"})
    assert "verified" not in shown and "'A'" not in shown


def test_another_organisations_register_is_never_read(env):
    other = {"X-API-Key": env["client"].post(
        "/organisations", params={"name": "Other"}).json()["api_key"]}
    for p in ("A", "B"):
        register(env, p, hdr=other)
    body = report(env, env["d1"])
    assert body["reason"] == NO_LOAD
    assert body.get("meter_set") == NOT_VERIFIED
    assert (_coverage(body).get("meter_register") or {}).get("registered_meters") == 0


def test_every_read_of_the_register_goes_through_registered_rows(env, monkeypatch):
    """Replace the one reader: the report no longer sees the register at all."""
    import app.services.hourly_meter_register as reg_mod
    _three(env)
    assert report(env, env["d1"]).get("meter_set") == VERIFIED
    monkeypatch.setattr(reg_mod, "registered_rows", lambda db, organisation_id: [])
    body = report(env, env["d1"])
    assert (body.get("meter_set"), body["reason"]) == (NOT_VERIFIED, NO_LOAD)


def test_every_renderer_handles_the_new_unavailable_shapes(env):
    from pypdf import PdfReader

    from app.reports.export import to_csv, to_pdf
    from app.reports.framework_guidance import with_guidance
    _three(env)
    for asked, shown in ((env["d1"], [
            ["meter_set", "meter_set", VERIFIED],
            ["hour_coverage", "meter_register.expected_without_load_data[0].metering_point",
             "A"]]), (999999, [["meter_set", "meter_set", ""]])):
        body = report(env, asked)
        rows = list(csv.reader(io.StringIO(to_csv(body))))
        assert all(row in rows for row in shown), asked
        pdf = to_pdf(body, framework_label="Hourly Scope 2", organisation="Meters",
                     generated_at="2027-02-01T00:00:00")
        assert "Hourly Scope 2" in "".join(
            pg.extract_text() for pg in PdfReader(io.BytesIO(pdf)).pages)
        assert with_guidance(dict(body))["available"] is False

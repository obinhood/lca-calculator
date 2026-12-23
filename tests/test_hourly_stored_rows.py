"""Stored hourly rows the matcher cannot place in one hour: refused, disclosed, correctable.

  * An instant outside what Python's datetime can hold — "0001-01-01T00:00:00+01:00" is
    an hour before year 1 — raised OverflowError out of the CSV upload, both POSTs, the
    migration, and (once stored) every report that read it: one global intensity row
    took down the hourly report of every tenant.
  * A load row whose hour cannot be read ("…+02:00:00", "…+garbage", "…+02:00Z", which
    the upload stored and counted before offsets were parsed) left its kWh in no hour
    while the report still read complete.
  * A meter-hour held twice under ONE spelling slipped past the guard that refuses a
    write into a meter-hour held twice: a re-upload updated one row and left the other.
  * None of these could be corrected: no writer may overwrite them, and nothing deleted
    an hourly row.

Expected figures are worked by hand beside each test; every value is read back from the
database or the report, never from the request.
"""
import importlib.util
import pathlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import (
    GranularCertificate, HourlyGridIntensity, HourlyLoad, Organisation, ReportingPeriod,
)
from app.services.hourly_scope2 import _parse_hour, hour_start_key, match
from tests.green_button_util import api_env

H00 = "2027-01-01T00:00:00"
LOW, HIGH = "0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-01:00"


@pytest.fixture
def env():
    yield from api_env()


def _session():
    from app import main as main_mod
    return next(main_mod.app.dependency_overrides[main_mod.get_db]())


def _plant_load(*rows_):
    """Write HourlyLoad rows as a writer before these fixes stored them; returns ids."""
    s = _session()
    org = s.query(Organisation).first().id
    made = [HourlyLoad(organisation_id=org, metering_point=p, hour_start=h, kwh=k,
                       grid_region="CAISO", source_format="csv") for p, h, k in rows_]
    s.add_all(made); s.commit()
    ids = [m.id for m in made]
    s.close()
    return ids


def _csv(client, hdr, body):
    return client.post("/hourly/loads", headers=hdr,
                       files={"file": ("l.csv", body, "text/csv")})


def _report(client, hdr, period):
    return client.get("/reports/hourly_scope2", headers=hdr, params={
        "reporting_period_id": period, "include_hours": True})


# --- out of datetime's range ----------------------------------------------------------

@pytest.mark.parametrize("value", [LOW, HIGH, "9999-12-31T23:00:00", "0001-01-01T00:00:00Z"])
def test_an_instant_at_the_edge_of_datetime_is_unparseable(value):
    """The first two overflowed when their offset was applied. The last two are within a
    day of the edge, where the matcher's next hour or next day cannot be computed."""
    assert _parse_hour(value) is None
    assert hour_start_key(value)[1]["reason"] == "unparseable hour_start"


def test_an_instant_a_day_inside_the_edge_still_parses():
    assert _parse_hour("0001-01-02T00:00:00").year == 1
    assert hour_start_key("9999-12-30T23:00:00") == ("9999-12-30T23:00:00", None)


def test_every_writer_refuses_an_out_of_range_instant(env, monkeypatch):
    """Each of these returned 500. The upload stores the good row (1 accepted) and
    rejects the two as it rejects any unparseable row; the POSTs answer 400."""
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")
    client, hdr, _, rows = env
    body = _csv(client, hdr, f"hour_start,kwh,grid_region\n{LOW},1,GB\n{H00},1,GB\n"
                             f"{HIGH},1,GB\n").json()
    assert (body["accepted"], body["rejected"]) == (1, 2)
    assert {r["reason"] for r in body["rejections"]} == {"unparseable hour_start"}
    assert list(rows()) == [("default", H00)]
    r = client.post("/reference/hourly_grid_intensity",
                    headers={**hdr, "X-Admin-Key": "test-admin"}, params={
                        "grid_region": "GB", "hour_start": LOW, "source": "s",
                        "kg_co2e_per_kwh_average": 0.1})
    assert r.status_code == 400
    r = client.post("/hourly/certificates", headers=hdr, params={
        "issuer": "i", "certificate_ref": "c", "production_start": LOW,
        "production_end": "0001-01-01T02:00:00+01:00", "kwh": 5, "grid_region": "GB"})
    assert r.status_code == 400


def test_a_stored_out_of_range_row_is_excluded_and_disclosed(env):
    """Rows main stored (it dropped the offset), planted directly. A global intensity row
    in CAISO, this tenant's load row, and a certificate ending in year 9999. The report
    answers 200: the load row is named and coverage is incomplete; hour 00 (2 kWh) is
    still scored; the intensity row and the certificate are excluded and counted. The
    next upload to the same meter is stored. A period ending 9999-12-31 (its window
    would end past datetime's range) is reported as having no usable end date."""
    client, hdr, period, _ = env
    s = _session()
    org = s.query(Organisation).one().id
    s.add(HourlyGridIntensity(grid_region="CAISO", hour_start=LOW, source="legacy",
                              kg_co2e_per_kwh_average=0.1, kg_co2e_per_kwh_residual=0.2))
    s.add(GranularCertificate(organisation_id=org, issuer="i", certificate_ref="edge",
                              production_start="9999-12-31T22:00:00",
                              production_end="9999-12-31T23:30:00", kwh=5.0,
                              grid_region="CAISO", kg_co2e_per_kwh=0.0))
    s.add(ReportingPeriod(organisation_id=org, label="edge", start_date="9999-12-31",
                          end_date="9999-12-31"))
    s.commit()
    edge = s.query(ReportingPeriod).filter(ReportingPeriod.label == "edge").one().id
    s.close()
    [legacy] = _plant_load(("default", LOW, 4.0))
    _plant_load(("default", H00, 2.0))
    r = _report(client, hdr, period)
    assert r.status_code == 200
    body = r.json()
    cov = body["hour_coverage"]
    assert body["cfe"]["total_load_kwh"] == 2.0
    assert cov["complete"] is False and cov["malformed_load"] == [
        {"id": legacy, "metering_point": "default", "stored_as": LOW, "kwh": 4.0}]
    assert body["emissions"]["intensity_rows_unparseable"] == [
        {"grid_region": "CAISO", "stored_as": LOW}]
    assert body["certificates"]["excluded"]["unparseable_window"] == 1
    assert _csv(client, hdr, "hour_start,kwh,grid_region\n2027-01-01T05:00:00,1,CAISO\n"
                ).json()["accepted"] == 1
    r = _report(client, hdr, edge)
    assert r.status_code == 200 and "no usable start/end date" in r.json()["reason"]


def _migration():
    path = next(pathlib.Path("migrations/versions").glob("431092e0db2e_*.py"))
    spec = importlib.util.spec_from_file_location("m431092e0db2e", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_leaves_an_out_of_range_row_in_place():
    """It raised OverflowError and aborted the upgrade (on Postgres, the deploy). Now the
    row is left as stored, and the lone "Z" beside it is still re-spelled."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        o = Organisation(name="legacy")
        db.add(o); db.commit()
        db.add_all([HourlyLoad(organisation_id=o.id, metering_point="m", hour_start=h,
                               kwh=k, grid_region="GB")
                    for h, k in ((LOW, 1.0), (HIGH, 2.0), ("2027-01-01T00:00:00Z", 3.0))])
        db.commit()
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            _migration().upgrade()
    with Session() as db:
        assert sorted((r.hour_start, r.kwh) for r in db.query(HourlyLoad)) == [
            (LOW, 1.0), (H00, 3.0), (HIGH, 2.0)]


# --- a load row whose hour cannot be read ---------------------------------------------

@pytest.mark.parametrize("legacy", [
    "2027-01-01T05:00:00+02:00:00", "2027-01-01T05:00:00+garbage",
    "2027-01-01T05:00:00+02:00Z"])
def test_an_unreadable_load_row_makes_coverage_incomplete_and_is_named(db, legacy):
    """Meters A and B, 1 kWh in each of 24 hours, except that B's 05:00 is 10 kWh stored
    under a spelling main's CSV upload accepted and counted. Every hour still has load
    (A's), so the scored total is A 24 + B 23 = 47 kWh — and B's 10 kWh is in no hour.
    It used to read complete=True with no warning."""
    o = Organisation(name="o")
    db.add(o); db.commit()
    p = ReportingPeriod(organisation_id=o.id, label="D1", start_date="2027-01-01",
                        end_date="2027-01-01")
    db.add(p)
    for h in range(24):
        hh = f"2027-01-01T{h:02d}:00:00"
        db.add(HourlyLoad(organisation_id=o.id, metering_point="A", hour_start=hh,
                          kwh=1.0, grid_region="GB"))
        db.add(HourlyLoad(organisation_id=o.id, metering_point="B",
                          hour_start=legacy if h == 5 else hh,
                          kwh=10.0 if h == 5 else 1.0, grid_region="GB"))
    db.commit()
    bad = db.query(HourlyLoad).filter(HourlyLoad.hour_start == legacy).one().id
    r = match(db, o.id, p.id)
    cov = r["hour_coverage"]
    assert r["cfe"]["total_load_kwh"] == 47.0 and cov["hours_with_load_data"] == 24
    assert cov["complete"] is False and cov["malformed_load_rows"] == 1
    assert cov["malformed_load"] == [
        {"id": bad, "metering_point": "B", "stored_as": legacy, "kwh": 10.0}]
    assert f"meter 'B' at {legacy!r} (10.0 kWh)" in cov["warning"]


def test_a_period_with_only_unreadable_load_says_so(db):
    o = Organisation(name="o")
    db.add(o); db.commit()
    p = ReportingPeriod(organisation_id=o.id, label="D1", start_date="2027-01-01",
                        end_date="2027-01-01")
    db.add_all([p, HourlyLoad(organisation_id=o.id, metering_point="B", kwh=10.0,
                              hour_start="2027-01-01T05:00:00+garbage", grid_region="GB")])
    db.commit()
    r = match(db, o.id, p.id)
    assert r["available"] is False and "cannot be read" in r["reason"]
    assert [m["stored_as"] for m in r["malformed_load"]] == ["2027-01-01T05:00:00+garbage"]


# --- a meter-hour stored twice ---------------------------------------------------------

def test_a_meter_hour_held_twice_refuses_a_write(env):
    """Two 3 kWh rows at 00:00 on meter A, one of them under "…Z" (what writers stored
    before every one stored the canonical key). Twice under ONE spelling (what main
    stored, without a flush between, for a file naming the hour twice) the database now
    refuses, and its migration resolved any stored (test_hourly_load_uniqueness). A
    re-upload used to answer accepted 1, replaced 1 while updating ONE row: the hour
    stayed withheld. Now it is refused, the rows are untouched, and the report says
    "more than once"."""
    client, hdr, period, _ = env
    _plant_load(("A", H00, 3.0), ("A", H00 + "Z", 3.0), ("A", "2027-01-01T01:00:00", 1.0))
    body = _csv(client, hdr,
                f"hour_start,kwh,grid_region,metering_point\n{H00},4,CAISO,A\n").json()
    assert (body["accepted"], body["replaced"], body["rejected"]) == (0, 0, 1)
    assert "already stored 2 times" in body["rejections"][0]["reason"]
    s = _session()
    assert sorted(r.kwh for r in s.query(HourlyLoad)) == [1.0, 3.0, 3.0]
    s.close()
    [amb] = _report(client, hdr, period).json()["hour_coverage"]["ambiguous_load"]
    assert "more than once" in amb["reason"]
    assert amb["stored_as"] == [H00, H00 + "Z"]


# --- the correction path ---------------------------------------------------------------

def test_deleting_the_wrong_row_restores_the_hour(env):
    """Meter m holds 00:00 as 3 kWh and as "…Z" 5 kWh, and B's 05:00 is unreadable. The
    report names both by id; deleting the "Z" row scores 00:00 at 3 kWh, and deleting the
    unreadable row leaves coverage incomplete only for the 22 unmetered hours."""
    client, hdr, period, _ = env
    keep, wrong, unreadable = _plant_load(("m", H00, 3.0), ("m", "2027-01-01T00:00:00Z", 5.0),
                                          ("B", "2027-01-01T05:00:00+garbage", 10.0))
    _plant_load(("m", "2027-01-01T01:00:00", 1.0))
    cov = _report(client, hdr, period).json()["hour_coverage"]
    assert cov["ambiguous_load"][0]["ids"] == [keep, wrong]
    assert [m["id"] for m in cov["malformed_load"]] == [unreadable]
    for rid in (wrong, unreadable):
        r = client.delete(f"/hourly/loads/{rid}", headers=hdr,
                          params={"reason": "correction"})
        assert r.status_code == 200 and r.json()["action"] == "deleted"
    body = _report(client, hdr, period).json()
    assert [(h["hour"][11:13], h["load_kwh"]) for h in body["hours"]] == [
        ("00", 3.0), ("01", 1.0)]
    assert body["hour_coverage"]["ambiguous_hours"] == 0
    assert body["hour_coverage"]["malformed_load_rows"] == 0
    warning = body["hour_coverage"]["warning"]
    assert "covers 2 of 24 hours" in warning and "cannot be read" not in warning


def test_deleting_an_hourly_row_is_tenant_scoped_and_write_gated(env):
    """Another organisation's key gets 404 for this row; a read-only token of this
    organisation gets 403; an unknown reason is 400. The row survives all three."""
    client, hdr, _, _ = env
    [rid] = _plant_load(("m", H00, 3.0))
    other = {"X-API-Key": client.post("/organisations", params={"name": "x"}).json()["api_key"]}
    assert client.delete(f"/hourly/loads/{rid}", headers=other).status_code == 404
    ro = client.post("/tokens", headers=hdr, params={"scopes": "read"}, json={"label": "ro"})
    ro_hdr = {"X-API-Key": ro.json()["api_key"]}
    assert client.delete(f"/hourly/loads/{rid}", headers=ro_hdr).status_code == 403
    assert client.delete(f"/hourly/loads/{rid}", headers=hdr,
                         params={"reason": "tidy"}).status_code == 400
    s = _session()
    assert [r.id for r in s.query(HourlyLoad)] == [rid]
    s.close()

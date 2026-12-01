"""POST /hourly/loads/green_button: from a utility's file to stored hours and the report.

Expected kWh are worked by hand from the fixture files' literal values (see the comment
at the top of each fixture). Rows are read back from the database, not from the
response, so a response that disagrees with what was stored cannot pass.
"""
import re

import pytest

from app.models import HourlyLoad
from tests.green_button_util import feed, hourly, reading, usage_point

URL = "/hourly/loads/green_button"
RESIDENTIAL = "tests/fixtures/green_button/hourly_residential_solar.xml"
COMMERCIAL = "tests/fixtures/green_button/fifteen_minute_commercial.xml"


@pytest.fixture
def env(monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app import main as main_mod
    from app.database import Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override_get_db
    client = TestClient(main_mod.app)
    hdr = {"X-API-Key": client.post("/organisations", params={"name": "GB"}).json()["api_key"]}
    period = client.post("/reporting_periods", headers=hdr, params={
        "label": "D1", "start_date": "2027-01-01", "end_date": "2027-01-01"}).json()["id"]

    def rows():
        with Session() as s:
            return {(r.metering_point, r.hour_start): r for r in s.query(HourlyLoad).all()}

    yield client, hdr, period, rows
    main_mod.app.dependency_overrides.clear()


def _post(client, hdr, raw, name="usage.xml", **params):
    params.setdefault("grid_region", "CAISO")
    return client.post(URL, headers=hdr, params=params,
                       files={"file": (name, raw, "application/atom+xml")})


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def test_hourly_solar_export_stores_consumption_and_never_nets_the_export(env):
    """Delivered 1250, 980 (estimated), 1012, 1475 Wh; exported 0, 0, 300, 450 Wh.
    Stored: 1.25, 0.98, 1.012, 1.475 kWh = 4.717 kWh. Netted would have been 3.967."""
    client, hdr, _, rows = env
    r = _post(client, hdr, _read(RESIDENTIAL), name="pge_2027-01-01.xml")
    assert r.status_code == 200, r.text
    body = r.json()
    stored = rows()
    assert {h: row.kwh for (_, h), row in stored.items()} == {
        "2027-01-01T00:00:00": 1.25, "2027-01-01T01:00:00": 0.98,
        "2027-01-01T02:00:00": 1.012, "2027-01-01T03:00:00": 1.475}
    assert {p for p, _ in stored} == {"5446AF3F"}
    assert {row.grid_region for row in stored.values()} == {"CAISO"}
    assert {row.source_format for row in stored.values()} == {"green_button_espi"}
    assert {row.source_file for row in stored.values()} == {"pge_2027-01-01.xml"}
    assert {h: row.estimated_kwh for (_, h), row in stored.items()} == {
        "2027-01-01T00:00:00": 0.0, "2027-01-01T01:00:00": 0.98,
        "2027-01-01T02:00:00": 0.0, "2027-01-01T03:00:00": 0.0}
    assert (body["accepted"], body["rejected"]) == (4, 0)
    assert body["kwh_imported"] == 4.717
    assert body["estimated_kwh_imported"] == 0.98
    assert sorted(x["status"] for x in body["readings"]) == ["imported", "not_consumption"]
    assert body["quality"] == {"estimated_reference_day": 1, "not_reported": 2,
                               "validated": 1}


def test_fifteen_minute_export_stores_complete_hours_and_leaves_the_partial_one_absent(env):
    """mWh (multiplier -3). 10:00: 312504+287496+301250+298751 = 1,200,001 mWh = 1.200001
    kWh. 11:00: 410000+405500+399999+402001 = 1,617,500 mWh = 1.6175 kWh, of which the
    405,500 quarter (quality 9) is 0.4055 kWh estimated. 12:00 has three quarters."""
    client, hdr, _, rows = env
    r = _post(client, hdr, _read(COMMERCIAL))
    assert r.status_code == 200, r.text
    stored = rows()
    assert {h: (row.kwh, row.estimated_kwh) for (_, h), row in stored.items()} == {
        "2027-01-01T10:00:00": (1.200001, 0.0),
        "2027-01-01T11:00:00": (1.6175, 0.4055)}
    assert ("7C2E91D4", "2027-01-01T12:00:00") not in stored       # absent, not zero
    [rej] = r.json()["rejections"]
    assert (rej["hour_start"], rej["seconds_covered"]) == ("2027-01-01T12:00:00", 2700)


def test_the_matching_report_states_the_estimated_and_unknown_share_of_load(env):
    client, hdr, period, _ = env
    _post(client, hdr, _read(RESIDENTIAL))
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "l.csv", "hour_start,kwh,grid_region\n2027-01-01T05:00:00,2.5,CAISO\n", "text/csv")})
    cov = client.get("/reports/hourly_scope2", headers=hdr,
                     params={"reporting_period_id": period}).json()["hour_coverage"]
    assert cov["load_quality"]["estimated_kwh"] == 0.98
    assert cov["load_quality"]["estimation_unknown_kwh"] == 2.5     # the CSV hour


def test_a_reverse_only_file_is_refused_and_stores_nothing(env):
    client, hdr, _, rows = env
    raw = feed(usage_point("UP1", [reading("02", hourly([300, 450]), flowDirection=19)]))
    r = _post(client, hdr, raw)
    assert r.status_code == 422
    assert "only reverse-flow (19)" in r.json()["detail"]
    assert r.json()["error"]["context"]["accepted"] == 0
    assert rows() == {}


def test_a_billion_laughs_upload_is_refused(env):
    client, hdr, _, rows = env
    r = _post(client, hdr, _read("tests/fixtures/green_button/billion_laughs.xml"))
    assert r.status_code == 400
    assert "declares a DTD" in r.json()["detail"]
    assert rows() == {}


@pytest.mark.parametrize("region", [None, "", "   "])
def test_grid_region_is_required_because_espi_does_not_carry_it(env, region):
    client, hdr, _, rows = env
    params = {} if region is None else {"grid_region": region}
    r = client.post(URL, headers=hdr, params=params,
                    files={"file": ("u.xml", _read(RESIDENTIAL), "application/xml")})
    assert r.status_code == 400
    assert "grid_region is required" in r.json()["detail"]
    assert rows() == {}


def test_an_oversized_file_is_refused_unparsed(env, monkeypatch):
    from app.services import green_button
    client, hdr, _, rows = env
    monkeypatch.setattr(green_button, "MAX_BYTES", 1024)
    r = _post(client, hdr, _read(RESIDENTIAL))
    assert r.status_code == 413
    assert rows() == {}


def test_metering_point_can_be_named_by_the_caller(env):
    client, hdr, _, rows = env
    assert _post(client, hdr, _read(RESIDENTIAL), metering_point="HQ-main").status_code == 200
    assert {p for p, _ in rows()} == {"HQ-main"}


def test_one_metering_point_name_for_two_usage_points_is_a_400(env):
    client, hdr, _, rows = env
    raw = feed(usage_point("UPA", [reading("01", hourly([1000]))]),
               usage_point("UPB", [reading("01", hourly([3000]))]))
    r = _post(client, hdr, raw, metering_point="site-1")
    assert r.status_code == 400
    assert rows() == {}


def test_uploading_the_same_file_twice_does_not_double_count(env):
    client, hdr, _, rows = env
    _post(client, hdr, _read(RESIDENTIAL))
    _post(client, hdr, _read(RESIDENTIAL))
    stored = rows()
    assert len(stored) == 4
    assert sum(r.kwh for r in stored.values()) == pytest.approx(4.717, abs=1e-12)


def test_an_hour_already_stored_under_another_spelling_is_not_stored_twice(env):
    """A CSV row "2027-01-01T00:00:00Z" and the canonical "2027-01-01T00:00:00" are two
    rows to the upsert and ONE hour to the matcher, which would sum them."""
    client, hdr, _, rows = env
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "l.csv", "hour_start,kwh,grid_region,metering_point\n"
                 "2027-01-01T00:00:00Z,9.0,CAISO,5446AF3F\n", "text/csv")})
    body = _post(client, hdr, _read(RESIDENTIAL)).json()
    assert body["accepted"] == 3
    assert "double count" in body["rejections"][0]["reason"]
    hour00 = [r for (_, h), r in rows().items() if h.startswith("2027-01-01T00:00:00")]
    assert [r.kwh for r in hour00] == [9.0]


def test_a_value_beyond_float_range_is_rejected_by_the_shared_row_rule(env):
    """10^300 kWh x 10^9 overflows a float to inf. The CSV path's finite check is the one
    that refuses it here: there is one row rule, not a copy per format."""
    client, hdr, _, rows = env
    raw = feed(usage_point("UP1", [reading("01", hourly(["1" + "0" * 300]),
                                           powerOfTenMultiplier=12)]))
    r = _post(client, hdr, raw)
    assert r.status_code == 422
    assert r.json()["error"]["context"]["rejections"][0]["reason"] == \
        "kwh must be finite and >= 0"
    assert rows() == {}


def test_a_csv_overwrite_of_an_imported_hour_rewrites_its_provenance(env):
    """Otherwise the hour would keep claiming the utility estimated a figure it no
    longer holds, from a file it no longer came from."""
    client, hdr, _, rows = env
    _post(client, hdr, _read(RESIDENTIAL))
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "fix.csv", "hour_start,kwh,grid_region,metering_point\n"
                   "2027-01-01T01:00:00,1.1,CAISO,5446AF3F\n", "text/csv")})
    row = rows()[("5446AF3F", "2027-01-01T01:00:00")]
    assert (row.kwh, row.source_format, row.estimated_kwh, row.source_file) == (
        1.1, "csv", None, "fix.csv")


def test_no_ingestion_path_constructs_a_load_row_outside_the_shared_rule():
    """One gated rule, N partial copies: a second writer of HourlyLoad would carry its
    own copy of the row checks. Only the shared store (and the demo seed, which writes
    fixed literals) may construct one."""
    import pathlib
    writers = sorted(
        str(p) for p in pathlib.Path("app").rglob("*.py")
        if re.search(r"(?<!class )\bHourlyLoad\(", p.read_text(encoding="utf-8")))
    assert writers == ["app/services/demo_seed.py", "app/services/hourly_load_store.py"]

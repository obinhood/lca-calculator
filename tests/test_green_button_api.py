"""POST /hourly/loads/green_button: from a utility's file to stored hours and the report.

Expected kWh are worked by hand from the fixture files' literal values (see the comment
at the top of each fixture). Rows are read back from the database, not from the
response, so a response that disagrees with what was stored cannot pass.
"""
import re

import pytest

from tests.green_button_util import (
    COMMERCIAL, COMMERCIAL_METER, RESIDENTIAL, RESIDENTIAL_METER, URL, api_env, feed,
    hourly, post as _post, read_fixture as _read, reading, usage_point,
)


@pytest.fixture
def env():
    yield from api_env()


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
    assert {p for p, _ in stored} == {RESIDENTIAL_METER}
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
    assert {p for p, _ in stored} == {COMMERCIAL_METER}
    assert (COMMERCIAL_METER, "2027-01-01T12:00:00") not in stored  # absent, not zero
    [rej] = r.json()["rejections"]
    assert (rej["hour_start"], rej["seconds_covered"]) == ("2027-01-01T12:00:00", 2700)


def test_the_matching_report_states_the_estimated_and_unknown_share_of_load(env):
    """Green Button 4.717 kWh, of which 0.98 flagged estimated; CSV 2.5 kWh that cannot
    say. 4.717 + 2.5 = 7.217 = the load. flag_capable separates "none flagged" (here
    3.737 kWh) from "nobody could have flagged it"."""
    client, hdr, period, _ = env
    _post(client, hdr, _read(RESIDENTIAL))
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "l.csv", "hour_start,kwh,grid_region\n2027-01-01T05:00:00,2.5,CAISO\n", "text/csv")})
    body = client.get("/reports/hourly_scope2", headers=hdr,
                      params={"reporting_period_id": period}).json()
    lq = body["hour_coverage"]["load_quality"]
    assert (lq["estimated_kwh"], lq["flag_capable_kwh"], lq["estimation_unknown_kwh"]) == (
        0.98, 4.717, 2.5)
    assert body["cfe"]["total_load_kwh"] == 7.217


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
    rows to the upsert and ONE hour to the matcher, which would sum them. The meter is
    named, so the CSV row may be replaced — but not by a second spelling of its hour.

    The CSV upload now stores every row under the canonical key, so it can no longer
    write this spelling; the row is planted exactly as the upload stored it before."""
    from app import main as main_mod
    from app.models import HourlyLoad, Organisation
    client, hdr, _, rows = env
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    s.add(HourlyLoad(organisation_id=s.query(Organisation).one().id,
                     metering_point=RESIDENTIAL_METER, hour_start="2027-01-01T00:00:00Z",
                     kwh=9.0, grid_region="CAISO", source_file="l.csv",
                     source_format="csv"))
    s.commit()
    s.close()
    body = _post(client, hdr, _read(RESIDENTIAL), metering_point=RESIDENTIAL_METER).json()
    assert body["accepted"] == 3
    assert "double count" in body["rejections"][0]["reason"]
    hour00 = [r for (_, h), r in rows().items() if h.startswith("2027-01-01T00:00:00")]
    assert [r.kwh for r in hour00] == [9.0]


def test_the_import_stores_through_the_shared_row_rule(db):
    """The endpoint refuses a blank grid_region before parsing, so the service is
    called directly: the CSV path's own "missing grid_region" check is the one that
    rejects every hour here. One row rule, not a copy per format."""
    from app.models import HourlyLoad, Organisation
    from app.services.green_button_import import import_green_button
    org = Organisation(name="shared-rule")
    db.add(org); db.commit()
    report = import_green_button(db, org.id, _read(RESIDENTIAL), filename="u.xml",
                                 grid_region="")
    assert report["accepted"] == 0
    assert {r["reason"] for r in report["rejections"]} == {"missing grid_region"}
    assert db.query(HourlyLoad).count() == 0


def test_a_csv_overwrite_of_an_imported_hour_rewrites_its_provenance(env):
    """Otherwise the hour would keep claiming the utility estimated a figure it no
    longer holds, from a file and a usage point it no longer came from."""
    client, hdr, _, rows = env
    _post(client, hdr, _read(RESIDENTIAL))
    client.post("/hourly/loads", headers=hdr, files={"file": (
        "fix.csv", "hour_start,kwh,grid_region,metering_point\n"
                   f"2027-01-01T01:00:00,1.1,CAISO,{RESIDENTIAL_METER}\n", "text/csv")})
    row = rows()[(RESIDENTIAL_METER, "2027-01-01T01:00:00")]
    assert (row.kwh, row.source_format, row.estimated_kwh, row.source_file,
            row.source_ref) == (1.1, "csv", None, "fix.csv", None)


def test_no_ingestion_path_constructs_a_load_row_outside_the_shared_rule():
    """One gated rule, N partial copies: a second writer of HourlyLoad would carry its
    own copy of the row checks. Only the shared store (and the demo seed, which writes
    fixed literals) may construct one. The store inserts new hours with one Core
    statement (insert_new_rows), so a Core insert of the table counts as constructing
    one, a dialect's insert under any name included: a guard blind to that form passes
    over any writer that uses it."""
    import pathlib
    writes = re.compile(r"(?<!class )\bHourlyLoad\(|\bHourlyLoad\.__table__\.insert\b"
                        r"|\b\w*insert\(\s*(?:HourlyLoad\b|[\"']?hourly_loads\b)")
    for form in ("HourlyLoad(kwh=1)", "HourlyLoad.__table__.insert()",
                 "insert(HourlyLoad)", "pg_insert(HourlyLoad.__table__)",
                 "sqlite.insert( HourlyLoad.__table__)", "insert('hourly_loads')"):
        assert writes.search(form), form
    writers = sorted(
        str(p) for p in pathlib.Path("app").rglob("*.py")
        if writes.search(p.read_text(encoding="utf-8")))
    assert writers == ["app/services/demo_seed.py", "app/services/hourly_load_store.py"]

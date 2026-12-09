"""Hourly Scope 2 must put every kWh in the hour it happened, once.

The matcher scores load against certificates and grid intensity hour by hour, so an
hour that is shifted, split or doubled is a wrong number:
  * an explicit UTC offset used to be dropped ("13:00+02:00" stored as 13:00 UTC, two
    hours late) or refused ("-05:00");
  * the CSV upload stored one hour under each spelling it arrived in, and stored
    "00:15" as a row of its own; the matcher summed them all into the hour;
  * the CSV upload had no size or row cap;
  * a half-hourly intensity row replaced the hour's rate, and a certificate window
    off the hour was split equally per hour TOUCHED rather than per time covered.

Every expected hour and kWh below is worked by hand in the docstring or comment beside
it; rows are read back from the database or the report, never from the request.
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
from tests.green_button_util import (
    RESIDENTIAL, RESIDENTIAL_METER, api_env, post as gb_post, read_fixture,
)

H00 = "2027-01-01T00:00:00"


# --- the parser --------------------------------------------------------------

@pytest.mark.parametrize("value,utc", [
    ("2027-01-01T13:00:00+02:00", "2027-01-01T11:00:00"),
    ("2027-01-01T13:00:00-05:00", "2027-01-01T18:00:00"),
    ("2027-01-01T13:00:00+0200", "2027-01-01T11:00:00"),
    ("2027-01-01T13:00+05:30", "2027-01-01T07:30:00"),
    ("2027-01-02T01:00:00+02:00", "2027-01-01T23:00:00"),    # crosses midnight
    ("2027-01-01T13:00:00Z", "2027-01-01T13:00:00"),
    ("2027-01-01T13:00:00", "2027-01-01T13:00:00"),          # no offset: UTC
    ("2027-01-01", "2027-01-01T00:00:00"),                    # period dates still parse
])
def test_an_explicit_offset_is_converted_to_utc(value, utc):
    assert _parse_hour(value).strftime("%Y-%m-%dT%H:%M:%S") == utc


@pytest.mark.parametrize("value", [
    "2027-01-01T13:00:00+garbage", "2027-01-01T13:00:00+25:00", "2027-01-01T13:00:00+02:61",
])
def test_an_offset_that_is_not_one_makes_the_value_unparseable(value):
    """It used to be cut off and ignored: "+garbage" parsed as 13:00."""
    assert _parse_hour(value) is None


def test_every_spelling_of_one_hour_has_one_key():
    spellings = [H00, "2027-01-01T00:00:00Z", "2027-01-01T00:00Z",
                 "2027-01-01T00:00:00+00:00", "2027-01-01 00:00", "2027-01-01T02:00:00+02:00"]
    assert {hour_start_key(s) for s in spellings} == {(H00, None)}


@pytest.mark.parametrize("value,reason", [
    ("2027-01-01T00:15:00", "hour_start is not the start of a UTC hour"),
    ("2027-01-01T13:00:00+05:30", "hour_start is not the start of a UTC hour"),
    ("2027-01-01", "hour_start has no time of day"),
    ("nonsense", "unparseable hour_start"),
])
def test_a_value_that_is_not_an_hour_start_has_no_key(value, reason):
    key, why = hour_start_key(value)
    assert key is None and why["reason"] == reason


# --- the CSV upload ----------------------------------------------------------

@pytest.fixture
def env():
    yield from api_env()


def _csv(client, hdr, body):
    return client.post("/hourly/loads", headers=hdr,
                       files={"file": ("l.csv", body, "text/csv")})


def _report(client, hdr, period):
    return client.get("/reports/hourly_scope2", headers=hdr, params={
        "reporting_period_id": period, "include_hours": True}).json()


def _plant(rows_):
    """Write HourlyLoad rows directly, as a writer before this fix stored them."""
    from app import main as main_mod
    s = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    org = s.query(Organisation).one().id
    for point, hour, kwh in rows_:
        s.add(HourlyLoad(organisation_id=org, metering_point=point, hour_start=hour,
                         kwh=kwh, grid_region="CAISO", source_format="csv"))
    s.commit()
    s.close()


def test_one_hour_uploaded_under_four_spellings_is_one_row(env):
    """Four uploads of 2 kWh at 00:00 UTC, each spelled differently. Before: four rows,
    total 8.0. Now: one row under the canonical key, each later upload replacing it."""
    client, hdr, period, rows = env
    replaced = []
    for spelling in (H00, "2027-01-01T00:00:00Z", "2027-01-01T00:00Z",
                     "2027-01-01T00:00:00+00:00"):
        replaced.append(_csv(client, hdr,
                             f"hour_start,kwh,grid_region\n{spelling},2,GB\n").json()["replaced"])
    assert replaced == [0, 1, 1, 1]
    assert list(rows()) == [("default", H00)]
    assert _report(client, hdr, period)["cfe"]["total_load_kwh"] == 2.0


def test_one_hour_named_twice_in_one_file_stores_neither(env):
    """Rows 0 and 2 are 00:00 UTC (3 and 5 kWh); row 1 is 01:00 (4 kWh). Which of 3 and
    5 is right is unknown, so only row 1 is stored."""
    client, hdr, _, rows = env
    body = _csv(client, hdr, "hour_start,kwh,grid_region\n"
                             "2027-01-01T00:00:00Z,3,GB\n2027-01-01T01:00:00,4,GB\n"
                             "2027-01-01T00:00:00,5,GB\n").json()
    assert (body["accepted"], body["rejected"]) == (1, 2)
    assert [(r["row"], r["rows"]) for r in body["rejections"]] == [(0, [0, 2]), (2, [0, 2])]
    assert {h: r.kwh for (_, h), r in rows().items()} == {"2027-01-01T01:00:00": 4.0}


def test_the_same_hour_on_two_meters_is_two_rows_not_a_duplicate(env):
    client, hdr, period, _ = env
    body = _csv(client, hdr, "hour_start,kwh,grid_region,metering_point\n"
                             f"{H00},3,GB,a\n{H00}Z,4,GB,b\n").json()
    assert (body["accepted"], body["rejected"]) == (2, 0)
    assert _report(client, hdr, period)["cfe"]["total_load_kwh"] == 7.0


def test_a_quarter_hour_is_refused_not_presented_as_the_hour(env):
    """00:00 and 00:15, 1 kWh each. Before: hour 00 read 2.0 kWh and complete. Now the
    00:15 row is refused and hour 00 holds only the row that names it: 1.0."""
    client, hdr, period, rows = env
    body = _csv(client, hdr, "hour_start,kwh,grid_region\n"
                             f"{H00},1,GB\n2027-01-01T00:15:00,1,GB\n").json()
    assert body["rejections"] == [{"row": 1, "reason": "hour_start is not the start of a "
                                   "UTC hour", "value": "2027-01-01T00:15:00",
                                   "utc": "2027-01-01T00:15:00"}]
    assert list(rows()) == [("default", H00)]
    assert [h["load_kwh"] for h in _report(client, hdr, period)["hours"]] == [1.0]


def test_offsets_store_the_utc_hour_and_naive_rows_are_counted(env):
    """13:00+02:00 is 11:00 UTC; 13:00-05:00 is 18:00 UTC; 20:00 has no offset (UTC);
    13:00+05:30 is 07:30 UTC, off the hour, refused."""
    client, hdr, period, rows = env
    body = _csv(client, hdr, "hour_start,kwh,grid_region\n"
                             "2027-01-01T13:00:00+02:00,5,GB\n2027-01-01T13:00:00-05:00,7,GB\n"
                             "2027-01-01T20:00:00,2,GB\n2027-01-01T13:00:00+05:30,9,GB\n").json()
    assert (body["accepted"], body["rejected"], body["read_as_utc"]) == (3, 1, 1)
    assert body["rejections"][0]["utc"] == "2027-01-01T07:30:00"
    assert {h: r.kwh for (_, h), r in rows().items()} == {
        "2027-01-01T11:00:00": 5.0, "2027-01-01T18:00:00": 7.0, "2027-01-01T20:00:00": 2.0}
    assert [(h["hour"][11:13], h["load_kwh"]) for h in _report(client, hdr, period)["hours"]] \
        == [("11", 5.0), ("18", 7.0), ("20", 2.0)]


def test_a_csv_z_row_after_a_green_button_import_replaces_the_hour_it_names(env):
    """Green Button stores 1.25 + 0.98 + 1.012 + 1.475 = 4.717 kWh, hour 00 = 1.25. A CSV
    row "…T00:00:00Z" for the same meter used to land as a SECOND row: hour 00 = 3.25,
    total 6.717. It is now the canonical hour and, the meter being named, replaces it:
    hour 00 = 2.0, total 4.717 - 1.25 + 2.0 = 5.467."""
    client, hdr, period, rows = env
    assert gb_post(client, hdr, read_fixture(RESIDENTIAL)).status_code == 200
    body = _csv(client, hdr, "hour_start,kwh,grid_region,metering_point\n"
                             f"2027-01-01T00:00:00Z,2.0,CAISO,{RESIDENTIAL_METER}\n").json()
    assert (body["accepted"], body["replaced"]) == (1, 1)
    hour00 = {h: r for h, r in rows().items() if h[1].startswith("2027-01-01T00")}
    assert list(hour00) == [(RESIDENTIAL_METER, H00)]
    assert (hour00[(RESIDENTIAL_METER, H00)].kwh,
            hour00[(RESIDENTIAL_METER, H00)].source_format) == (2.0, "csv")
    assert _report(client, hdr, period)["cfe"]["total_load_kwh"] == 5.467


def test_a_canonical_row_is_not_added_beside_a_legacy_spelling(env):
    """A row stored as "…T00:00:00Z" before this fix is not found by the upsert, so a
    new canonical row would sit beside it and be summed. The write is refused."""
    client, hdr, _, rows = env
    _plant([("default", "2027-01-01T00:00:00Z", 9.0)])
    body = _csv(client, hdr, f"hour_start,kwh,grid_region\n{H00},2,CAISO\n").json()
    assert (body["accepted"], body["rejected"]) == (0, 1)
    assert "double count" in body["rejections"][0]["reason"]
    assert {h: r.kwh for (_, h), r in rows().items()} == {"2027-01-01T00:00:00Z": 9.0}


def test_the_csv_upload_is_capped_like_the_activity_upload(env, monkeypatch):
    from app import main as main_mod
    client, hdr, _, rows = env
    big = "hour_start,kwh,grid_region\n" + "x" * main_mod.MAX_UPLOAD_BYTES
    assert _csv(client, hdr, big).status_code == 413
    monkeypatch.setattr(main_mod, "MAX_UPLOAD_ROWS", 2)
    r = _csv(client, hdr, "hour_start,kwh,grid_region\n" + "".join(
        f"2027-01-01T0{h}:00:00,1,GB\n" for h in range(3)))
    assert r.status_code == 413 and "rows" in r.json()["detail"]
    assert rows() == {}
    assert _csv(client, hdr, "hour_start,kwh,grid_region\n" + "".join(
        f"2027-01-01T0{h}:00:00,1,GB\n" for h in range(2))).json()["accepted"] == 2


# --- the matcher over rows stored before the fix ------------------------------

def _org_period(db):
    o = Organisation(name="legacy")
    db.add(o); db.commit()
    p = ReportingPeriod(organisation_id=o.id, label="D1", start_date="2027-01-01",
                        end_date="2027-01-01")
    db.add(p); db.commit()
    return o, p


def _rows(db, org, *rows_):
    for point, hour, kwh in rows_:
        db.add(HourlyLoad(organisation_id=org.id, metering_point=point, hour_start=hour,
                          kwh=kwh, grid_region="GB"))
    db.commit()


def test_a_lone_legacy_spelling_is_its_hour(db):
    org, p = _org_period(db)
    _rows(db, org, ("m", "2027-01-01T03:00:00+02:00", 4.0))   # 01:00 UTC
    r = match(db, org.id, p.id)
    assert [(h["hour"], h["load_kwh"]) for h in r["hours"]] == [("2027-01-01T01:00:00", 4.0)]
    assert r["hour_coverage"]["ambiguous_hours"] == 0


@pytest.mark.parametrize("stored", [
    [("m", H00, 2.0), ("m", "2027-01-01T00:00:00Z", 2.0)],           # two spellings
    [("m", "2027-01-01T02:00:00+02:00", 5.0), ("m", H00, 3.0)],       # +02:00 is 00:00Z
    [("m", H00, 1.0), ("m", "2027-01-01T00:15:00", 1.0)],             # a quarter
    [("m", "2027-01-01T00:30:00", 1.0)],                              # off the hour alone
])
def test_an_ambiguous_meter_hour_is_withheld_not_summed(db, stored):
    """Hour 00 is ambiguous; hour 01 (meter m, 3 kWh) and hour 00 on meter n (6 kWh)
    are not. The WHOLE of hour 00 is withheld — scoring n's 6 kWh alone would present
    a partial hour as the hour — so the scored load is hour 01's 3.0, and coverage is
    incomplete."""
    org, p = _org_period(db)
    _rows(db, org, *stored, ("m", "2027-01-01T01:00:00", 3.0), ("n", H00, 6.0))
    r = match(db, org.id, p.id)
    cov = r["hour_coverage"]
    assert r["cfe"]["total_load_kwh"] == 3.0
    assert cov["ambiguous_hours"] == 1 and cov["complete"] is False
    [amb] = cov["ambiguous_load"]
    assert (amb["hour"], amb["metering_point"]) == (H00, "m")
    assert sorted(zip(amb["stored_as"], amb["kwh"])) == sorted((h, k) for _, h, k in stored)
    assert "withheld as ambiguous" in cov["warning"]


def test_two_meters_in_one_hour_are_summed_not_withheld(db):
    org, p = _org_period(db)
    _rows(db, org, ("a", H00, 2.0), ("b", "2027-01-01T00:00:00Z", 5.0))
    r = match(db, org.id, p.id)
    assert (r["cfe"]["total_load_kwh"], r["hour_coverage"]["ambiguous_hours"]) == (7.0, 0)


def test_a_period_with_only_ambiguous_hours_says_so(db):
    org, p = _org_period(db)
    _rows(db, org, ("m", H00, 2.0), ("m", "2027-01-01T00:00:00Z", 2.0))
    r = match(db, org.id, p.id)
    assert r["available"] is False and "ambiguous" in r["reason"]
    assert r["ambiguous_hours"] == 1


# --- certificates and grid intensity -----------------------------------------

def _certs(client, hdr, *windows):
    out = []
    for i, (s, e, kwh) in enumerate(windows):
        out.append(client.post("/hourly/certificates", headers=hdr, params={
            "issuer": "E", "certificate_ref": f"C{i}", "production_start": s,
            "production_end": e, "kwh": kwh, "grid_region": "CAISO"}))
    return out


def test_certificate_windows_are_placed_in_utc_and_apportioned_by_time(env):
    """Load 100 kWh every hour. Certificates:
      13:00+02:00 to 14:00+02:00, 10 kWh   -> 11:00 UTC: 10 (was 13:00)
      03:45 to 05:15, 90 kWh (90 minutes)  -> 03:00 15/90*90 = 15, 04:00 60, 05:00 15
                                              (was 30 / 30 / 30)
      08:00+02:00 to 07:00Z, 10 kWh        -> 06:00-07:00 UTC: 10 (was refused: the
                                              dropped offset made the end precede the start)
    """
    client, hdr, period, _ = env
    _csv(client, hdr, "hour_start,kwh,grid_region\n" + "".join(
        f"2027-01-01T{h:02d}:00:00,100,CAISO\n" for h in range(24)))
    made = _certs(client, hdr,
                  ("2027-01-01T13:00:00+02:00", "2027-01-01T14:00:00+02:00", 10),
                  ("2027-01-01T03:45:00", "2027-01-01T05:15:00", 90),
                  ("2027-01-01T08:00:00+02:00", "2027-01-01T07:00:00Z", 10))
    assert [m.status_code for m in made] == [200, 200, 200]
    assert [(m.json()["production_start"], m.json()["production_end"]) for m in made] == [
        ("2027-01-01T11:00:00", "2027-01-01T12:00:00"),
        ("2027-01-01T03:45:00", "2027-01-01T05:15:00"),
        ("2027-01-01T06:00:00", "2027-01-01T07:00:00")]
    matched = {h["hour"][11:13]: h["matched_kwh"] for h in _report(client, hdr, period)["hours"]
               if h["matched_kwh"]}
    assert matched == pytest.approx({"03": 15.0, "04": 60.0, "05": 15.0, "06": 10.0,
                                     "11": 10.0})


def test_an_hour_aligned_multi_hour_certificate_still_splits_equally(db):
    """00:00-03:00, 30 kWh: 10 per hour, exactly as before."""
    org, p = _org_period(db)
    _rows(db, org, *(("m", f"2027-01-01T0{h}:00:00", 100.0) for h in range(3)))
    db.add(GranularCertificate(organisation_id=org.id, issuer="E", certificate_ref="X",
                               production_start=H00, production_end="2027-01-01T03:00:00",
                               kwh=30.0, grid_region="GB", kg_co2e_per_kwh=0.0))
    db.commit()
    assert [h["matched_kwh"] for h in match(db, org.id, p.id)["hours"]] == [10.0, 10.0, 10.0]


def _intensity(client, hdr, hour, residual, source="T"):
    return client.post("/reference/hourly_grid_intensity", headers=hdr, params={
        "grid_region": "CAISO", "hour_start": hour, "kg_co2e_per_kwh_average": 0.4,
        "kg_co2e_per_kwh_residual": residual, "source": source})


def test_grid_intensity_is_stored_per_utc_hour(env, monkeypatch):
    """100 kWh at 00:00, no certificates, residual 0.5 -> 50 kg. A half-hour value is
    refused (it used to replace the hour's rate: 0.9 -> 90 kg); the same hour spelled
    "Z" is the same key and is refused (it used to replace the rate: 0.7 -> 70 kg)."""
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")
    client, hdr, period, _ = env
    ah = {**hdr, "X-Admin-Key": "test-admin"}
    _csv(client, hdr, f"hour_start,kwh,grid_region\n{H00},100,CAISO\n")
    assert _intensity(client, ah, "2027-01-01T02:00:00+02:00", 0.5).json()["hour_start"] == H00
    half = _intensity(client, ah, "2027-01-01T00:30:00", 0.9)
    assert half.status_code == 400 and "not the start of a UTC hour" in half.json()["detail"]
    assert _intensity(client, ah, "2027-01-01T00:00:00Z", 0.7).status_code == 409
    assert _intensity(client, ah, "2027-01-01", 0.7).status_code == 400
    body = _report(client, hdr, period)
    # One metered hour of a day, so this is that hour's contribution; the period's total
    # is withheld for coverage.
    assert body["emissions"]["hours_with_load_data"]["unmatched_at_residual_kg_co2e"] == 50.0


def test_an_hour_whose_intensity_was_stored_in_halves_is_unpriced(db):
    """Written before the endpoint refused it: 00:00 at 0.5 and 00:30 at 0.9. Neither is
    the hour's rate. Main priced 100 kWh at the 00:30 row's 0.9 (90 kg); skipping 00:30
    priced it at the first half-hour's 0.5 (50 kg); the mean 0.7 (70 kg) assumes a flat
    load. So the hour is unpriced and named, and the total is withheld. Hour 01 (10 kWh
    at its own 0.6 = 6 kg) is still priced."""
    org, p = _org_period(db)
    _rows(db, org, ("m", H00, 100.0), ("m", "2027-01-01T01:00:00", 10.0))
    for hour, residual in ((H00, 0.5), ("2027-01-01T00:30:00", 0.9),
                           ("2027-01-01T01:00:00", 0.6)):
        db.add(HourlyGridIntensity(grid_region="GB", hour_start=hour, source="T",
                                   kg_co2e_per_kwh_average=0.4,
                                   kg_co2e_per_kwh_residual=residual))
    db.commit()
    e = match(db, org.id, p.id)["emissions"]
    assert e["hourly_market_based_kg_co2e"] is None and e["priced_completely"] is False
    assert (e["unpriced_kwh"], e["unpriced_hours"],
            e["hours_with_load_data"]["unmatched_at_residual_kg_co2e"]) == (100.0, 1, 6.0)
    assert e["intensity_stored_in_pieces"] == [
        {"hour": H00, "grid_region": "GB", "stored_as": [H00, "2027-01-01T00:30:00"]}]
    assert e["intensity_rows_not_on_an_hour"] == 1


# --- the migration that re-spells stored rows ----------------------------------

def _migration():
    path = next(pathlib.Path("migrations/versions").glob("431092e0db2e_*.py"))
    spec = importlib.util.spec_from_file_location("m431092e0db2e", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_respells_only_rows_that_cannot_merge():
    """Meter a: a lone "Z" (-> 00:00), a lone "+02:00" at 03:00 (-> 01:00 UTC), and a
    canonical 02:00 (untouched). Meter b: two spellings of 00:00 (left). Meter c: a
    quarter-hour (left) and garbage (left; the matcher counts it as malformed). Then
    the matcher withholds 00:00 (b is ambiguous there, so a's 1 kWh is not scored as
    the hour) and 05:00 (c's quarter), and scores 01:00 = 2 and 02:00 = 3."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        org, p = _org_period(db)
        _rows(db, org, ("a", "2027-01-01T00:00:00Z", 1.0),
              ("a", "2027-01-01T03:00:00+02:00", 2.0), ("a", "2027-01-01T02:00:00", 3.0),
              ("b", H00, 4.0), ("b", "2027-01-01T00:00Z", 5.0),
              ("c", "2027-01-01T05:15:00", 6.0), ("c", "garbage", 7.0))
        org_id, period_id = org.id, p.id
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            _migration().upgrade()
    with Session() as db:
        stored = {(r.metering_point, r.hour_start): r.kwh for r in db.query(HourlyLoad)}
        assert stored == {
            ("a", H00): 1.0, ("a", "2027-01-01T01:00:00"): 2.0,
            ("a", "2027-01-01T02:00:00"): 3.0,
            ("b", H00): 4.0, ("b", "2027-01-01T00:00Z"): 5.0,
            ("c", "2027-01-01T05:15:00"): 6.0, ("c", "garbage"): 7.0}
        r = match(db, org_id, period_id)
        assert [(h["hour"][11:13], h["load_kwh"]) for h in r["hours"]] == [
            ("01", 2.0), ("02", 3.0)]
        assert sorted(a["hour"][11:13] for a in r["hour_coverage"]["ambiguous_load"]) == [
            "00", "05"]
        assert r["hour_coverage"]["malformed_load_rows"] == 1

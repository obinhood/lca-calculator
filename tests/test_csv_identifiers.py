"""An identifier in an uploaded CSV is stored as the text in the file.

Both CSV uploads let pandas infer a type for every column, which rewrote identifiers:
  * hourly load: meter "1001" was stored as "1001.0" when the file had one blank meter
    cell, so one meter's day re-sent with a blank sub-meter row summed to 48.5 kWh,
    complete, where 24.5 kWh was used; "007" became "7"; a meter named "NA" fell to the
    default meter and overwrote its hour; a numeric grid region beside a blank became
    "10.0", and region "NA" was refused as missing;
  * activities: geography "NA" (Namibia) was read as missing and stored as GB — bound
    to GB's factor; a NAICS code beside a blank cell became "111110.0" and SIC "01"
    became "1", so neither matched its factor.

Expected figures are worked by hand beside each test; stored values are read back from
the database or the report, never from the request.
"""
import io

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import ActivityRecord, EmissionFactor
from app.services.csv_identifiers import (
    PANDAS_DEFAULT_NA, could_be_misread, misreadings_among,
)
from tests.green_button_util import api_env

T = "2027-01-01T{:02d}:00:00"
H = "hour_start,kwh,grid_region,metering_point\n"


@pytest.fixture
def env():
    yield from api_env()


def _csv(client, hdr, body):
    return client.post("/hourly/loads", headers=hdr,
                       files={"file": ("l.csv", body, "text/csv")})


def _report(client, hdr, period):
    return client.get("/reports/hourly_scope2", headers=hdr, params={
        "reporting_period_id": period, "include_hours": True}).json()


def _stored(rows):
    return sorted((p, h[11:13], r.kwh, r.grid_region) for (p, h), r in rows().items())


# --- hourly load: the meter column -----------------------------------------------------

def test_a_meter_re_sent_beside_a_blank_cell_is_still_one_meter(env):
    """Meter 1001 uses 1 kWh in each of 24 hours; an unnamed sub-meter 0.5 kWh at 00:00.
    The day is sent, then sent again in a file that also carries the sub-meter row with a
    blank meter cell. True load: 24 x 1 + 0.5 = 24.5 kWh. It used to store the re-sent
    day as meter "1001.0" beside "1001" and report 48.5, complete, no ambiguity."""
    client, hdr, period, rows = env
    day = "".join(f"{T.format(h)},1,GB,1001\n" for h in range(24))
    assert _csv(client, hdr, H + day).json()["accepted"] == 24
    second = _csv(client, hdr, H + day + f"{T.format(0)},0.5,GB,\n").json()
    assert (second["accepted"], second["replaced"]) == (25, 24)
    assert sorted({p for p, _ in rows()}) == ["1001", "default"]
    cov = _report(client, hdr, period)
    assert cov["cfe"]["total_load_kwh"] == 24.5
    assert cov["hour_coverage"]["complete"] is True
    assert cov["hour_coverage"]["metering_points"] == ["1001", "default"]


@pytest.mark.parametrize("given", [
    "007", "+7", "1001", "1e3", "NA", "N/A", "None", "null", "nan", "NaT", "none",
    "871687120000000001"])
def test_a_meter_id_is_stored_as_the_text_in_the_file(env, given):
    """Each beside a blank meter cell (which made pandas read the column as floats) and a
    second row: the id comes back exactly as written; the blank row is the default."""
    client, hdr, _, rows = env
    body = H + f"{T.format(0)},1,GB,{given}\n{T.format(1)},2,GB,\n"
    assert _csv(client, hdr, body).json()["accepted"] == 2
    assert _stored(rows) == sorted([(given, "00", 1.0, "GB"), ("default", "01", 2.0, "GB")])


def test_two_eans_that_differ_in_their_last_digit_stay_two_meters(env):
    """Beside a blank cell both used to be stored as "8.7168712e+17": one meter."""
    client, hdr, _, rows = env
    body = (H + f"{T.format(6)},1,GB,871687120000000001\n"
            f"{T.format(6)},2,GB,871687120000000002\n{T.format(8)},3,GB,\n")
    assert _csv(client, hdr, body).json()["accepted"] == 3
    assert _stored(rows) == [("871687120000000001", "06", 1.0, "GB"),
                             ("871687120000000002", "06", 2.0, "GB"),
                             ("default", "08", 3.0, "GB")]


def test_a_meter_named_na_does_not_replace_the_unnamed_meters_hour(env):
    """The unnamed meter holds 00:00 at 2 kWh; meter "NA" then sends 5 kWh for 00:00.
    It used to land on "default" and replace the 2 (replaced 1): load 5 where 7 was used."""
    client, hdr, period, rows = env
    _csv(client, hdr, H + f"{T.format(0)},2,GB,\n")
    body = _csv(client, hdr, H + f"{T.format(0)},5,GB,NA\n").json()
    assert (body["accepted"], body["replaced"]) == (1, 0)
    assert _stored(rows) == [("NA", "00", 5.0, "GB"), ("default", "00", 2.0, "GB")]
    assert _report(client, hdr, period)["cfe"]["total_load_kwh"] == 7.0


@pytest.mark.parametrize("cell", ["", "   "])
def test_a_blank_meter_cell_is_still_the_default_meter(env, cell):
    client, hdr, _, rows = env
    _csv(client, hdr, H + f"{T.format(0)},1,GB,{cell}\n{T.format(1)},1,GB,MTR\n")
    assert sorted(p for p, _ in rows()) == ["MTR", "default"]


def test_a_short_row_or_no_meter_column_is_the_default_meter(env):
    """A row that stops before the meter column, and a file without the column."""
    client, hdr, _, rows = env
    _csv(client, hdr, H + f"{T.format(0)},1,GB\n{T.format(1)},1,GB,MTR\n")
    _csv(client, hdr, f"hour_start,kwh,grid_region\n{T.format(2)},1,GB\n")
    assert sorted((p, h[11:13]) for p, h in rows()) == [
        ("MTR", "01"), ("default", "00"), ("default", "02")]


def test_a_clean_numeric_meter_column_round_trips(env):
    client, hdr, _, rows = env
    _csv(client, hdr, H + f"{T.format(0)},1,GB,1001\n{T.format(0)},2,GB,1002\n")
    assert sorted(p for p, _ in rows()) == ["1001", "1002"]


# --- hourly load: the other columns ----------------------------------------------------

def test_a_grid_region_is_stored_as_the_text_in_the_file(env):
    """Region "10" beside a row with a blank region (refused, as before) used to be
    stored as "10.0" — matching no certificate or intensity in region "10" — and region
    "NA" was refused as missing."""
    client, hdr, _, rows = env
    body = _csv(client, hdr, H + f"{T.format(3)},1,10,m\n{T.format(4)},1,,m\n"
                                 f"{T.format(5)},1,NA,n\n").json()
    assert (body["accepted"], body["rejected"]) == (2, 1)
    assert [r["reason"] for r in body["rejections"]] == ["missing grid_region"]
    assert _stored(rows) == [("m", "03", 1.0, "10"), ("n", "05", 1.0, "NA")]


def test_kwh_is_still_read_as_a_number(env):
    """Only the identifier columns are text. A blank or "NA" kWh is still missing and
    refused with the reason it always had; "abc" is non-numeric; 1.5 is 1.5."""
    client, hdr, _, rows = env
    body = _csv(client, hdr, H + f"{T.format(0)},,GB,a\n{T.format(1)},NA,GB,a\n"
                                 f"{T.format(2)},abc,GB,a\n{T.format(3)},1.5,GB,a\n").json()
    assert [r["reason"] for r in body["rejections"]] == [
        "kwh must be finite and >= 0", "kwh must be finite and >= 0", "non-numeric kwh"]
    assert _stored(rows) == [("a", "03", 1.5, "GB")]


# --- activities -----------------------------------------------------------------------

@pytest.fixture
def acts():
    """(upload(body) -> response, stored()) with factors: electricity GB 0.17 and NA
    (Namibia) 0.55 per kWh; spend NAICS 111110 (US, USD) and SIC 01 (GB, GBP)."""
    from app import main as main_mod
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
    with Session() as s:
        s.add_all([
            EmissionFactor(source="T", version="1", geography="GB", year=2024,
                           category="electricity", subcategory="", unit="kWh",
                           gwp_set="AR6", value=0.17),
            EmissionFactor(source="T", version="1", geography="NA", year=2024,
                           category="electricity", subcategory="", unit="kWh",
                           gwp_set="AR6", value=0.55),
            EmissionFactor(source="USEEIO", version="1", geography="US", year=2022,
                           category="spend", subcategory="111110", unit="USD",
                           gwp_set="AR6", value=0.9, method_type="spend_based"),
            EmissionFactor(source="SIC", version="1", geography="GB", year=2022,
                           category="spend", subcategory="01", unit="GBP",
                           gwp_set="AR6", value=0.8, method_type="spend_based")])
        s.commit()
    hdr = {"X-API-Key": client.post("/organisations", params={"name": "A"}).json()["api_key"]}

    def upload(body):
        return client.post("/activities/upload_csv", headers=hdr, files={
            "file": ("a.csv", io.BytesIO(body.encode()), "text/csv")})

    def stored():
        with Session() as s:
            out = []
            for a in s.query(ActivityRecord).order_by(ActivityRecord.id):
                f = s.get(EmissionFactor, a.factor_id) if a.factor_id else None
                out.append((a.category, a.subcategory, a.geo, a.description,
                            f.value if f else None))
            return out

    yield upload, stored
    main_mod.app.dependency_overrides.clear()


A = "date,category,subcategory,description,quantity,unit,{geo}\n"


@pytest.mark.parametrize("header", ["geo", "Country", " region "])
def test_namibia_is_namibia_not_gb(acts, header):
    """1000 kWh in Windhoek. It was stored as GB and auto-bound to GB's 0.17: 170 kg
    where Namibia's factor gives 550."""
    upload, stored = acts
    r = upload(A.format(geo=header) + "2025-01-15,electricity,,Windhoek,1000,kWh,NA\n")
    assert r.json()["mapping"]["auto"] == 1
    assert stored() == [("electricity", "", "NA", "Windhoek", 0.55)]


def test_a_blank_geography_is_still_gb(acts):
    upload, stored = acts
    upload(A.format(geo="geo") + "2025-01-15,electricity,,HQ,10,kWh,\n")
    assert stored() == [("electricity", "", "GB", "HQ", 0.17)]


def test_a_subcategory_code_is_the_code_in_the_file(acts):
    """NAICS 111110 beside a blank subcategory was stored "111110.0", and SIC "01" in a
    column of codes was stored "1": neither bound its factor (both went to review)."""
    upload, stored = acts
    upload(A.format(geo="geo") + "2025-01-15,spend,111110,Grain,100,USD,US\n"
                                 "2025-01-16,spend,,Misc,50,USD,US\n")
    upload(A.format(geo="geo") + "2025-02-15,spend,01,Crops,100,GBP,GB\n"
                                 "2025-02-16,spend,02,Forestry,50,GBP,GB\n")
    assert stored() == [("spend", "111110", "US", "Grain", 0.9),
                        ("spend", "", "US", "Misc", None),
                        ("spend", "01", "GB", "Crops", 0.8),
                        ("spend", "02", "GB", "Forestry", None)]


def test_description_and_quantity_keep_their_missing_values(acts):
    """Not identifiers: a description "NA" is still blank, and a blank quantity is still
    missing (reported, never zero)."""
    upload, stored = acts
    r = upload(A.format(geo="geo") + "2025-01-15,electricity,,NA,,kWh,GB\n")
    assert any("Missing quantities" in i for i in r.json()["issues"])
    assert stored() == [("electricity", "", "GB", "", 0.17)]


# --- what an earlier upload stored ------------------------------------------------------

def test_the_missing_value_spellings_are_pandas_own():
    from pandas._libs.parsers import STR_NA_VALUES
    assert PANDAS_DEFAULT_NA == frozenset(STR_NA_VALUES)


def _as_main_stored(column_cells):
    """Each cell's metering point as the upload stored it before ids were read as text:
    pandas' default read, then main._csv_str(...) or "default"."""
    from app.main import _csv_str
    body = H + "".join(f"{T.format(0)},1,GB,{c}\n" for c in column_cells)
    df = pd.read_csv(io.BytesIO(body.encode()))
    return [_csv_str(row.get("metering_point")) or "default" for _, row in df.iterrows()]


GIVEN = ["1001", "007", "+7", "-007", "0", "871687120000000001", "996286279483422392",
         "1e3", "7.50", "NA", "N/A", "None", "none", "null", "nan", "NaT", "#N/A"]


@pytest.mark.parametrize("neighbours", [[], [""], ["", "0.5"]],
                         ids=["alone", "beside_a_blank", "beside_a_blank_and_a_decimal"])
@pytest.mark.parametrize("given", GIVEN)
def test_every_rewrite_pandas_made_is_recognised(given, neighbours):
    """Run the old read for real. Alone an integer is read as one ("007" -> "7"); beside
    a blank as a float ("1001.0"); beside a decimal through pandas' own float parser,
    which put "996286279483422392" two units in the last place from Python's float()."""
    stored = _as_main_stored([given] + neighbours)[0]
    assert stored == given or could_be_misread(stored, given)


@pytest.mark.parametrize("stored,given", [
    ("007", "7"),            # pandas adds no leading zero
    ("0007", "007"),
    ("7.50", "7.5"),         # not how a float prints: text as written
    ("1002.0", "1001"),
    ("871687120000000002", "871687120000000001"),   # both exact integers
    ("NA", "default"),       # a blank is never read as "NA"
    ("default", "MTR-1"),
    ("MTR-1", "MTR-1.0"),
    ("7", "7"),
])
def test_what_pandas_never_did_is_not_suspected(stored, given):
    assert not could_be_misread(stored, given)


def test_misreadings_among_finds_each_pair_once_and_only_those():
    ids = {"1001", "1001.0", "007", "7", "7.0", "0007", "default", "NA", "None", "MTR-1",
           "8.7168712e+17", "871687120000000001", "871687120000000002"}
    assert misreadings_among(ids) == {
        ("1001.0", "1001"), ("7", "007"), ("7", "0007"), ("7.0", "7"), ("7.0", "007"),
        ("7.0", "0007"), ("default", "NA"), ("default", "None"),
        ("8.7168712e+17", "871687120000000001"), ("8.7168712e+17", "871687120000000002")}


def test_misreadings_among_looks_across_a_power_of_two():
    """2**53 prints as "9007199254740992.0" and is within 2 units in the last place of
    2**53 - 4, but 2**53 - 1 lies between them and 3 away from 2**53 - 4 — more than
    2 units below 2**53. The comparison window must not close there."""
    ids = {"9007199254740988", "9007199254740991", "9007199254740992.0"}
    assert ("9007199254740992.0", "9007199254740988") in misreadings_among(ids)

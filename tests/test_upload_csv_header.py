"""An uploaded CSV is refused before a row of it is read when the reader would misread it
(BND-04, BND-10): a NUL byte, a column named twice, or a header without the required
columns. Both CSV upload routes read their file through one helper,
csv_identifiers.read_upload_csv, so each refusal is pinned on both.

pandas' C parser ends a field at a NUL byte: the quantity '1<NUL>000' was stored as 1.0
with no issue, and the meter 'M1<NUL>-spare' was read as 'M1' and replaced M1's stored
hour. A column named twice kept the first figure ('quantity' 123 and 999 stored 123.0),
and a semicolon- or tab-delimited activity file read as one column and stored a blank
activity per row.
"""
import shutil

import pytest

from tests.test_demo_seed import _api_over, _sql, migrated_db  # noqa: F401  (fixture)

ACTS = "date,category,subcategory,description,quantity,unit,geo\n"
HOURLY = "hour_start,kwh,grid_region,metering_point\n"
HOUR = "2025-02-01T00:00:00"   # the hour as stored: "...T00:00:00Z" is the same UTC hour


@pytest.fixture
def api(migrated_db, tmp_path):  # noqa: F811
    path = tmp_path / "app.db"
    shutil.copy(migrated_db, path)
    with _api_over(path) as client:
        made = client.post("/organisations", params={"name": "Uploads"})
        assert made.status_code == 200, made.text
        yield client, {"X-API-Key": made.json()["api_key"]}, path


def _acts(client, hdr, body: bytes, name="a.csv"):
    return client.post("/activities/upload_csv", headers=hdr,
                       files={"file": (name, body, "text/csv")})


def _hourly(client, hdr, body: bytes, name="h.csv"):
    return client.post("/hourly/loads", headers=hdr,
                       files={"file": (name, body, "text/csv")})


def _stored_activities(path):
    return _sql(path, "SELECT category, quantity, unit FROM activities ORDER BY id")


def _stored_hours(path):
    return _sql(path, "SELECT metering_point, hour_start, kwh FROM hourly_loads "
                      "ORDER BY metering_point, hour_start")


def _context(r):
    return r.json()["error"].get("context") or {}


# --- BND-04: a NUL byte ------------------------------------------------------------------

@pytest.mark.parametrize("cell_row", [
    "2025-05-02,diesel,,Generator,1\x00000,L,GB\n",        # quantity: read as 1.0
    "2025-05-02,diesel\x00-not,,Generator,1000,L,GB\n",    # category: read as 'diesel'
    "2025-05-02,diesel,,Generator,1000,L\x00bs,GB\n",      # unit: read as 'L'
])
def test_an_activity_file_holding_a_nul_byte_is_refused_naming_its_row(api, cell_row):
    client, hdr, path = api
    body = (ACTS + "2025-05-01,diesel,,Generator,5,L,GB\n" + cell_row).encode()
    r = _acts(client, hdr, body)
    assert r.status_code == 400, r.text
    assert "NUL" in r.json()["detail"] and "row 1" in r.json()["detail"], r.json()
    assert _context(r)["row"] == 1 and _context(r)["line"] == 3, _context(r)
    assert _stored_activities(path) == [], "a refused file stored rows"


def test_the_same_file_without_the_nul_byte_is_stored_as_written(api):
    """Control: the cell the NUL split, written whole."""
    client, hdr, path = api
    r = _acts(client, hdr, (ACTS + "2025-05-01,diesel,,Generator,1000,L,GB\n").encode())
    assert r.status_code == 200, r.text
    assert _stored_activities(path) == [("diesel", 1000.0, "L")]


def test_an_hourly_file_holding_a_nul_byte_never_replaces_another_meters_hour(api):
    client, hdr, path = api
    first = _hourly(client, hdr, (HOURLY + "2025-02-01T00:00:00Z,5,GB,M1\n").encode())
    assert first.status_code == 200 and first.json()["accepted"] == 1, first.text
    r = _hourly(client, hdr, (HOURLY + "2025-02-01T00:00:00Z,7,GB,M1\x00-spare\n").encode(),
                name="second.csv")
    assert r.status_code == 400, r.text
    assert "NUL" in r.json()["detail"] and "row 0" in r.json()["detail"], r.json()
    assert (_context(r).get("row"), _context(r).get("line")) == (0, 2), r.json()
    assert _stored_hours(path) == [("M1", HOUR, 5.0)]
    # Control: the meter written without the NUL is its own meter, and M1 keeps its hour.
    ok = _hourly(client, hdr, (HOURLY + "2025-02-01T00:00:00Z,7,GB,M1-spare\n").encode(),
                 name="third.csv")
    assert ok.status_code == 200 and ok.json()["replaced"] == 0, ok.text
    assert _stored_hours(path) == [("M1", HOUR, 5.0), ("M1-spare", HOUR, 7.0)]


def test_an_hourly_kwh_cell_holding_a_nul_byte_is_refused(api):
    client, hdr, path = api
    r = _hourly(client, hdr, (HOURLY + "2025-02-01T00:00:00Z,1\x00000,GB,M2\n").encode())
    assert r.status_code == 400 and "row 0" in r.json()["detail"], r.text
    assert _stored_hours(path) == []


def test_a_nul_byte_in_the_header_or_a_utf16_file_is_refused_naming_the_header(api):
    client, hdr, path = api
    r = _acts(client, hdr, b"date,cate\x00gory,quantity,unit\n2025-05-01,diesel,5,L\n")
    assert r.status_code == 400 and "the header" in r.json()["detail"], r.text
    utf16 = (ACTS + "2025-05-01,diesel,,Generator,5,L,GB\n").encode("utf-16")
    r = _acts(client, hdr, utf16, name="excel.csv")
    assert r.status_code == 400, r.text
    assert "UTF-16" in r.json()["detail"] and "UTF-8" in r.json()["detail"], r.json()
    assert _stored_activities(path) == []


# --- BND-10: the header is read once, and validated ---------------------------------------

@pytest.mark.parametrize("header,row,named", [
    ("date,category,quantity,unit,quantity\n", "2025-05-01,diesel,123,L,999\n", "quantity"),
    ("date,category,Quantity,unit,quantity\n", "2025-05-01,diesel,123,L,999\n", "quantity"),
    ("date,category,quantity,unit,amount\n", "2025-05-01,diesel,123,L,999\n", "quantity"),
    ("date,category,quantity,unit,geo,country\n", "2025-05-01,diesel,5,L,GB,FR\n", "geo"),
])
def test_an_activity_file_naming_a_column_twice_is_refused(api, header, row, named):
    client, hdr, path = api
    r = _acts(client, hdr, (header + row).encode())
    assert r.status_code == 400, r.text
    assert "more than once" in r.json()["detail"] and repr(named) in r.json()["detail"], \
        r.json()
    assert named in _context(r)["duplicated"], _context(r)
    assert _stored_activities(path) == []


@pytest.mark.parametrize("header", [
    "hour_start,kwh,grid_region,metering_point,kwh\n",
    "hour_start,kwh,grid_region,metering_point,KWH\n",
])
def test_an_hourly_file_naming_a_column_twice_is_refused(api, header):
    client, hdr, path = api
    r = _hourly(client, hdr, (header + "2025-02-01T00:00:00Z,5,GB,M1,7\n").encode())
    assert r.status_code == 400, r.text
    assert "more than once" in r.json()["detail"] and "'kwh'" in r.json()["detail"], r.json()
    assert _stored_hours(path) == []


@pytest.mark.parametrize("sep,named", [(";", "semicolon"), ("\t", "tab")])
def test_a_semicolon_or_tab_delimited_activity_file_is_refused(api, sep, named):
    client, hdr, path = api
    body = sep.join(["date", "category", "quantity", "unit"]) + "\n" + sep.join(
        ["2025-05-01", "diesel", "5", "L"]) + "\n"
    r = _acts(client, hdr, body.encode())
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert "missing required column" in detail and named in detail, detail
    assert _context(r)["missing"] == ["category", "date", "quantity", "unit"], _context(r)
    assert _stored_activities(path) == [], "a misread file stored blank activities"


def test_an_activity_file_without_the_required_columns_is_refused(api):
    client, hdr, path = api
    r = _acts(client, hdr, b"date,category,description\n2025-05-01,diesel,Generator\n")
    assert r.status_code == 400, r.text
    assert "missing required column" in r.json()["detail"], r.json()
    assert _context(r)["missing"] == ["quantity", "unit"], _context(r)
    assert _stored_activities(path) == []


def test_a_semicolon_delimited_hourly_file_is_refused_saying_so(api):
    client, hdr, path = api
    r = _hourly(client, hdr, b"hour_start;kwh;grid_region\n2025-02-01T00:00:00Z;5;GB\n")
    assert r.status_code == 400, r.text
    assert "missing required column" in r.json()["detail"], r.json()
    assert "semicolon" in r.json()["detail"], r.json()
    assert _stored_hours(path) == []


@pytest.mark.parametrize("header,stored", [
    # the documented header, and the names parse_csv has always mapped
    (ACTS, ("diesel", 5.0, "L")),
    ("date,category,amount,unit,country\n", ("diesel", 5.0, "L")),
    ("date,category,qty,unit,region\n", ("diesel", 5.0, "L")),
    # spaces, case and a UTF-8 byte-order mark, as Excel writes them
    ("\ufeff Date ,CATEGORY,Quantity ,Unit\n", ("diesel", 5.0, "L")),
    # a trailing comma: one blank header cell, as many exports end a line
    ("date,category,quantity,unit,\n", ("diesel", 5.0, "L")),
])
def test_a_well_formed_header_is_read_as_it_always_was(api, header, stored):
    client, hdr, path = api
    cells = {"date": "2025-05-01", "category": "diesel", "subcategory": "",
             "description": "Generator", "quantity": "5", "amount": "5", "qty": "5",
             "unit": "L", "geo": "GB", "country": "GB", "region": "GB"}
    names = [c.strip().lower().lstrip("\ufeff") for c in header.rstrip("\n").split(",")]
    row = ",".join(cells.get(n, "") for n in names) + "\n"
    r = _acts(client, hdr, (header + row).encode())
    assert r.status_code == 200, r.text
    assert _stored_activities(path) == [stored]


@pytest.mark.parametrize("row", [
    "2025-05-01,diesel,5,L,\n",       # a trailing comma on the row but not the header
    "2025-05-01,diesel,,5,L\n",       # one cell too many
])
def test_an_activity_row_wider_than_its_header_is_refused(api, row):
    """pandas reads a first row wider than the header with its leading cell as an index
    and every other cell one column off: '2025-05-01,diesel,5,L,' was stored as date '',
    category '5', quantity None, unit ''."""
    client, hdr, path = api
    r = _acts(client, hdr, ("date,category,quantity,unit\n" + row).encode())
    assert r.status_code == 400, r.text
    assert "row 0" in r.json()["detail"] and "5 cells" in r.json()["detail"], r.json()
    assert _context(r)["cells"] == 5 and _context(r)["columns"] == 4, _context(r)
    assert _stored_activities(path) == []


def test_an_hourly_row_wider_than_its_header_is_refused(api):
    client, hdr, path = api
    r = _hourly(client, hdr, b"hour_start,kwh,grid_region\n2025-02-01T00:00:00Z,5,GB,M1\n")
    assert r.status_code == 400 and "row 0" in r.json()["detail"], r.text
    assert _stored_hours(path) == []

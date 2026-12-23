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
import csv
import json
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


# pandas skips a line of nothing but spaces and tabs, and a leading UTF-8 byte-order mark.
# Every other line is a row: a quoted "" or " ", a quoted line break, a form feed. The
# refusal said "row 1" where check_records numbered the same row 2. Expected row and line
# of the target row, by hand: (bytes before the header, lines between it and row r1).
@pytest.mark.parametrize("lead,between,row,line", [
    (b"", b'""\n', 2, 4),               # header line 1; "" row 0; r1 row 1; target row 2, line 4
    (b"", b'" "\n', 2, 4),              # a quoted space
    (b"", b'"\n"\n', 2, 5),             # a quoted line break: row 0 spans lines 2 and 3
    (b"", b"\x0c\n", 2, 4),             # a form feed is not a space or a tab
    (b"\xef\xbb\xbf\n", b"", 1, 4),     # BOM, blank line 1, header 2; r1 row 0; target row 1
    # controls, which the refusal always counted as check_records does: pandas skips each
    (b"", b"   \n", 1, 4), (b"", b"\t\n", 1, 4), (b"", b"\r\n", 1, 4), (b"\xef\xbb\xbf", b"", 1, 3),
])
def test_the_nul_refusal_counts_rows_as_the_quantity_check_does(api, lead, between, row, line):
    client, hdr, path = api

    def body(quantity: bytes) -> bytes:
        return (lead + ACTS.encode() + between + b"2025-05-01,diesel,,r1,5,L,GB\n"
                + b"2025-05-02,diesel,,target," + quantity + b",L,GB\n")
    checked = _acts(client, hdr, body(b"-1"), name="negative.csv")
    assert checked.status_code == 200, checked.text
    negative = [i for i in checked.json()["issues"] if i.startswith("Negative quantities")]
    assert negative and negative[0].startswith(f"Negative quantities in rows: [{row}]"), \
        checked.json()["issues"]
    refused = _acts(client, hdr, body(b"1\x00000"), name="nul.csv")
    assert refused.status_code == 400, refused.text
    assert (_context(refused).get("row"), _context(refused).get("line")) == (row, line), \
        refused.json()
    assert f"row {row} (line {line} of the file" in refused.json()["detail"], refused.json()


@pytest.mark.parametrize("long_row", [0, 1])
def test_the_nul_refusal_counts_rows_past_a_cell_longer_than_the_csv_default(api, long_row):
    """A 150,000-character description, in the row holding the NUL or in the one before
    it: longer than the csv module's default field limit (131,072), which a fresh worker
    has. The row count stopped at the cell, and the refusal named only the line."""
    client, hdr, path = api
    description = ["r0", "r1"]
    description[long_row] = "x" * 150_000

    def body(quantity: bytes) -> bytes:
        return (ACTS.encode() + f"2025-05-01,diesel,,{description[0]},5,L,GB\n".encode()
                + f"2025-05-02,diesel,,{description[1]},".encode() + quantity + b",L,GB\n")
    checked = _acts(client, hdr, body(b"-1"), name="negative.csv")
    assert checked.status_code == 200, checked.text[:300]
    assert any(i.startswith("Negative quantities in rows: [1]")
               for i in checked.json()["issues"]), checked.json()["issues"]
    before = csv.field_size_limit(131_072)      # reading the file above raised it
    try:
        refused = _acts(client, hdr, body(b"1\x00000"), name="nul.csv")
    finally:
        csv.field_size_limit(before)
    assert refused.status_code == 400, refused.text[:300]
    assert (_context(refused).get("row"), _context(refused).get("line")) == (1, 3), \
        _context(refused)
    assert "row 1 (line 3 of the file" in refused.json()["detail"], refused.json()["detail"]


# --- a refusal quotes back a bounded part of the header -----------------------------------
# A file that is not the CSV it claims to be has a header as long as its first line. The
# refusal quoted every cell of it, several times over, with the remedy at the end: a 1 MiB
# header cell answered about 4 MiB.
_JSON_EXPORT = json.dumps([{"date": f"2025-01-{i % 28 + 1:02d}", "category": "diesel",
                            "quantity": i, "unit": "L"} for i in range(3000)],
                          separators=(",", ":")).encode()
NOT_THIS_CSV = {  # name: (file, the columns its header reads as, by hand)
    "one 1 MiB header cell": (b"x" * 2 ** 20 + b"\n", 1),
    "4,000 columns": ((",".join(f"col_{i}" for i in range(4000)) + "\n"
                       + ",".join("1" for _ in range(4000)) + "\n").encode(), 4000),
    # one line: 3,000 records of 4 keys, each key a cell between commas
    "a minified JSON export": (_JSON_EXPORT, 3000 * 4),
}
SHOWN, CUT = 10, 40           # header names a refusal quotes back, and characters of each


@pytest.mark.parametrize("route", ["/activities/upload_csv", "/hourly/loads"])
@pytest.mark.parametrize("shape", sorted(NOT_THIS_CSV))
def test_a_refusal_quotes_back_a_bounded_part_of_the_header(api, route, shape):
    client, hdr, path = api
    body, columns = NOT_THIS_CSV[shape]
    r = client.post(route, headers=hdr, files={"file": ("f.csv", body, "text/csv")})
    assert r.status_code == 400, r.text[:300]
    assert len(r.content) < 16_000, f"a {len(body):,} byte file answered {len(r.content):,}"
    detail, context = r.json()["detail"], _context(r)
    # It is refused for the columns it lacks, the remedy before the quoted header.
    assert detail.startswith("CSV is missing required column(s)"), detail[:200]
    assert detail.index("separated by commas") < detail.index("Its header reads as"), detail
    assert f"Its header reads as {columns:,} column" in detail, detail[:400]
    assert context.get("columns") == columns, context
    header = context.get("header") or []
    assert 0 < len(header) <= SHOWN and all(len(h) <= CUT + 3 for h in header), header
    if columns > SHOWN:
        assert f"and {columns - SHOWN:,} more" in detail, detail
    assert _stored_activities(path) == [] and _stored_hours(path) == []


def test_a_window_cell_that_is_not_a_date_is_quoted_back_cut(api):
    """The same echo in the coverage-window refusal: each row's cell was quoted in full,
    in the message and twice in each of up to 50 rows of error.context.refusals, so four
    1 MiB cells answered 20 MiB."""
    client, hdr, path = api
    big = "x" * 2 ** 20
    body = "date,category,quantity,unit,coverage_start,coverage_end\n" + "".join(
        f"2025-05-0{i + 1},diesel,5,L,{big},2025-05-31\n" for i in range(4))
    r = _acts(client, hdr, body.encode())
    assert r.status_code == 400, r.text[:300]
    assert len(r.content) < 16_000, f"a {len(body):,} byte file answered {len(r.content):,}"
    detail = r.json()["detail"]                 # its remedy first, then up to ten rows
    assert detail.index("A window needs both") < detail.index("row 0: "), detail
    refusals = _context(r).get("refusals") or []
    assert [x["row"] for x in refusals] == [0, 1, 2, 3], refusals
    for x in refusals:
        assert x["coverage_start"] == "x" * CUT + "...", x["coverage_start"][:60]
        assert x["reason"] == f"coverage_start {'x' * CUT + '...'!r} is not a date", x["reason"]
    assert _stored_activities(path) == []


def test_a_header_naming_thousands_of_columns_twice_is_refused_in_a_few_lines(api):
    client, hdr, path = api
    # 2,000 names, each written twice in a different case: 'n0' and 'N0', 'n1' and 'N1', ...
    header = "date,category,quantity,unit," + ",".join(f"n{i},N{i}" for i in range(2000))
    r = _acts(client, hdr, (header + "\n2025-05-01,diesel,5,L" + ",1" * 4000 + "\n").encode())
    assert r.status_code == 400, r.text[:300]
    assert len(r.content) < 16_000, f"answered {len(r.content):,} bytes"
    detail, context = r.json()["detail"], _context(r)
    assert detail.index("Name each column once") < detail.index("'n0'"), detail
    assert "'n0' (2 columns: E and F, written 'n0' and 'N0')" in detail, detail
    assert "and 1,990 more" in detail, detail
    assert context.get("duplicated_columns") == 2000, context
    assert len(context.get("duplicated") or {}) == SHOWN, context
    assert context["duplicated"][0] == {"name": "n0", "columns": ["E", "F"],
                                        "written": ["n0", "N0"]}, context
    assert _stored_activities(path) == []


def test_long_names_cut_alike_are_told_apart_by_their_columns(api):
    """Two names, each written twice, that differ after the 40 characters a refusal
    quotes: each is its own entry, at its own columns (found by the second verifier:
    one key for two names, and two entries the message could not tell apart)."""
    client, hdr, path = api
    one, two = "A" * 50 + "1", "A" * 50 + "2"
    header = f"date,category,quantity,unit,{one},{one},{two},{two}\n"
    r = _acts(client, hdr, (header + "2025-05-01,diesel,5,L,1,1,2,2\n").encode())
    assert r.status_code == 400, r.text[:300]
    detail, context = r.json()["detail"], _context(r)
    cut, written = "a" * 40 + "...", "A" * 40 + "..."
    assert context.get("duplicated_columns") == 2, context
    assert context.get("duplicated") == [
        {"name": cut, "columns": ["E", "F"], "written": [written]},
        {"name": cut, "columns": ["G", "H"], "written": [written]}], context
    assert (f"{cut!r} (2 columns: E and F, written {written!r}); "
            f"{cut!r} (2 columns: G and H, written {written!r})") in detail, detail


def test_a_name_written_in_many_columns_lists_a_few_of_them(api):
    client, hdr, path = api
    header = "date,category,quantity,unit" + ",x" * 3000 + "\n"
    r = _acts(client, hdr, (header + "2025-05-01,diesel,5,L" + ",1" * 3000 + "\n").encode())
    assert r.status_code == 400, r.text[:300]
    assert len(r.content) < 4_000, f"answered {len(r.content):,} bytes"
    assert "'x' (3,000 columns: E, F, G and 2,997 more)" in r.json()["detail"], r.json()
    assert _context(r)["duplicated"] == [{"name": "x", "columns": ["E", "F", "G"],
                                          "written": ["x"]}], _context(r)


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
    assert named in [d["name"] for d in _context(r)["duplicated"]], _context(r)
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

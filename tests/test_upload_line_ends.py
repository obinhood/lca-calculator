"""An uploaded CSV whose lines end in a lone CR, or that holds a stray one, is stored as
the same file with LF line ends would be: never with its cells under the wrong columns.

pandas' C parser misreads a CR that is not followed by LF in some places, and the upload
stored what it read (found by the second verifier of the ingestion branch):
  * a CR at the start of a line put every cell of that row one column to the left: the
    date was stored as the subcategory and the quantity was lost;
  * in a file whose lines end in CR (Excel for Mac's "CSV (Macintosh)"), a row starting
    with a space read the header again as a row, stored as an activity;
  * a CR-only file with a blank line and a row starting with two spaces read as 262,145
    rows, and an 89-byte file was refused as over 50,000 rows.
A CR inside a quoted cell is the cell's text, as it always was.
"""
import csv
import io
import random
import shutil
import tracemalloc

import pytest

from app.services import csv_lines
from app.services.csv_identifiers import UploadRefused, read_upload_csv
from tests.test_demo_seed import _api_over, _sql, migrated_db  # noqa: F401  (fixture)

ACTS = "subcategory,date,category,description,quantity,unit,geo"
COLS = "date, category, subcategory, description, quantity, unit, geo"
HOURLY = "hour_start,kwh,grid_region,metering_point"

# name: (the file as uploaded, the same file with LF line ends), written out by hand
SHAPES = {
    "a stray CR opening a row": (
        f"{ACTS}\n\r,2025-01-01,diesel,van,5,L,GB\n",
        f"{ACTS}\n\n,2025-01-01,diesel,van,5,L,GB\n"),
    "CR line ends, a row opening with a space": (
        f"{ACTS}\r ,2025-01-01,diesel,van,5,L,GB\r,2025-01-02,diesel,van,6,L,GB\r",
        f"{ACTS}\n ,2025-01-01,diesel,van,5,L,GB\n,2025-01-02,diesel,van,6,L,GB\n"),
    "CR line ends, a blank line, a row opening with two spaces": (
        f"{ACTS}\r \r  ,2025-01-01,diesel,van,5,L,GB\r",
        f"{ACTS}\n \n  ,2025-01-01,diesel,van,5,L,GB\n"),
    "CR line ends after a byte-order mark": (
        f"\ufeff{ACTS}\r ,2025-01-01,diesel,van,5,L,GB\r",
        f"\ufeff{ACTS}\n ,2025-01-01,diesel,van,5,L,GB\n"),
    "CR line ends, a quoted CR kept in its cell": (
        f'{ACTS}\r,2025-01-01,diesel,"van\rfleet",5,L,GB\r ,2025-01-02,diesel,"a, b",6,L,GB\r',
        f'{ACTS}\n,2025-01-01,diesel,"van\rfleet",5,L,GB\n ,2025-01-02,diesel,"a, b",6,L,GB\n'),
    # a quote inside an unquoted cell opens no quoted cell, so the CRs after it end lines
    "CR line ends, a quote inside an unquoted cell": (
        f'{ACTS}\r ,2025-01-01,diesel,5" pipe,5,L,GB\r ,2025-01-02,diesel,van,6,L,GB\r'
        f' ,2025-01-03,diesel,van,7,L,GB\r',
        f'{ACTS}\n ,2025-01-01,diesel,5" pipe,5,L,GB\n ,2025-01-02,diesel,van,6,L,GB\n'
        f' ,2025-01-03,diesel,van,7,L,GB\n'),
    "a stray CR after a quote inside an unquoted cell": (
        f'{ACTS}\n,2025-01-01,diesel,5" pipe,5,L,GB\n\r,2025-01-02,diesel,van,6,L,GB\n',
        f'{ACTS}\n,2025-01-01,diesel,5" pipe,5,L,GB\n\n,2025-01-02,diesel,van,6,L,GB\n'),
    "CRLF line ends and a stray CR": (
        f"{ACTS}\r\n\r ,2025-01-01,diesel,van,5,L,GB\r\n",
        f"{ACTS}\r\n\n ,2025-01-01,diesel,van,5,L,GB\r\n"),
}


@pytest.fixture
def api(migrated_db, tmp_path):  # noqa: F811
    path = tmp_path / "app.db"
    shutil.copy(migrated_db, path)
    with _api_over(path) as client:
        yield client, path


def _org(client, name):
    made = client.post("/organisations", params={"name": name})
    assert made.status_code == 200, made.text
    return made.json()["id"], {"X-API-Key": made.json()["api_key"]}


def _upload(client, hdr, body: str, route="/activities/upload_csv"):
    r = client.post(route, headers=hdr,
                    files={"file": ("f.csv", body.encode("utf-8"), "text/csv")})
    return r.status_code, (r.json().get("issues") if r.status_code == 200 else r.text)


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_file_with_lone_crs_is_stored_as_its_lf_twin_is(api, shape):
    client, path = api
    uploaded, twin = SHAPES[shape]
    as_lf, lf_hdr = _org(client, "LF")
    as_cr, cr_hdr = _org(client, "CR")
    expected = _upload(client, lf_hdr, twin)
    assert expected[0] == 200, expected
    assert _upload(client, cr_hdr, uploaded) == expected
    stored = [_sql(path, f"SELECT {COLS} FROM activities WHERE organisation_id = ? "
                         f"ORDER BY id", org) for org in (as_lf, as_cr)]
    assert stored[0], "the twin stored nothing: the shape tests nothing"
    assert stored[1] == stored[0]
    assert all(row[1] == "diesel" and row[4] in (5.0, 6.0, 7.0) for row in stored[1]), stored[1]
    if "quoted CR" in shape:            # the cell's own CR, not a line end made LF
        assert stored[1][0][3] == "van\rfleet", stored[1]


def test_an_hourly_file_with_cr_line_ends_is_stored_as_its_lf_twin_is(api):
    client, path = api
    rows = [f"{HOURLY}", " 2025-02-01T00:00:00Z,1.5,GB,M1", " 2025-02-01T01:00:00Z,2.5,GB,M1"]
    as_lf, lf_hdr = _org(client, "LF")
    as_cr, cr_hdr = _org(client, "CR")
    expected = _upload(client, lf_hdr, "\n".join(rows) + "\n", route="/hourly/loads")
    assert expected[0] == 200, expected
    assert _upload(client, cr_hdr, "\r".join(rows) + "\r", route="/hourly/loads")[0] == 200
    stored = [_sql(path, "SELECT metering_point, hour_start, kwh FROM hourly_loads WHERE "
                         "organisation_id = ? ORDER BY hour_start", org)
              for org in (as_lf, as_cr)]
    assert len(stored[0]) == 2 and stored[1] == stored[0], stored


@pytest.mark.parametrize("lead", [b"", b"\xef\xbb\xbf"])
def test_a_quoted_first_header_cell_keeps_its_cr(lead):
    """A quote opens a quoted cell at the start of the file too, after a byte-order mark
    or not: its CR is the name's."""
    df = read_upload_csv(lead + b'"note\rs",date,category,quantity,unit\r,2025-01-01,diesel,5,L\r',
                         text_columns={"category"}, required={"date", "category"})
    assert list(df.columns) == ["note\rs", "date", "category", "quantity", "unit"]
    assert df["category"].tolist() == ["diesel"]


# Lines of the shapes pandas reads as no row, as a row, or misread with a lone CR.
_POOL = [b"", b" ", b"\t", b" \t ", b'""', b'" "', b"\x0c", b"\x1c", b"\r",
         b"2025-01-01,diesel,1,L", b" 2025-01-01,diesel,1,L", b"  2025-01-01,diesel,1,L",
         b'"2025-01-01",diesel,1,L', b'2025-01-01,"die\nsel",1,L', b'2025-01-01,"die\rsel",1,L',
         b'"a""b",diesel,1,L']
_TARGETS = [b"2025-01-02,diesel,1MARK,L", b'2025-01-02,"dieMARKsel",1,L',
            b" 2025-01-02,diesel,1MARK,L", b'2025-01-02,diesel,"1MARK",L']


def test_the_nul_refusal_names_the_row_the_quantity_check_reads_whatever_the_line_ends():
    """Differential, seeded: in files of LF, CRLF, lone-CR or mixed line ends, the row the
    NUL refusal names is the row read_upload_csv gives the same cell without its NUL."""
    rng, required = random.Random(20261223), {"date", "category", "quantity", "unit"}
    for _ in range(400):
        style = rng.choice([b"\n", b"\r\n", b"\r", None])
        lines = ([rng.choice(_POOL) for _ in range(rng.randint(0, 5))] + [rng.choice(_TARGETS)]
                 + [rng.choice(_POOL) for _ in range(rng.randint(0, 3))])
        body = rng.choice([b"", b"\xef\xbb\xbf", b"\n", b"\r"]) + b"".join(
            line + (style or rng.choice([b"\n", b"\r\n", b"\r"]))
            for line in [b"date,category,quantity,unit"] + lines)
        df = read_upload_csv(body.replace(b"MARK", b"QZQ"), text_columns={"category"},
                             required=required)
        marked = [i for i, row in zip(df.index, df.astype(str).itertuples(index=False))
                  if any("QZQ" in cell for cell in row)]
        assert len(marked) == 1, body
        with pytest.raises(UploadRefused) as refused:
            read_upload_csv(body.replace(b"MARK", b"\x00"), text_columns={"category"},
                            required=required)
        assert refused.value.context.get("row") == marked[0], body


# Quoted cells as the csv module reads them: escaped quotes, a line break of each kind
# inside one, a quote inside an unquoted cell, a cell left open to the end of the file.
_PIECES = [b"a", b"b1", b" ", b",", b'"', b'""', b"\r", b"\n", b"\r\n", b'"x\ry"',
           b'"x\r\ny"', b'"x\ny"', b'"q""r"', b'5" pipe', b'"open', b'"g""', b"\t"]


def _csv_records(raw: bytes) -> list:
    text = (raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw).decode("latin-1")
    return list(csv.reader(io.StringIO(text, newline="")))


def test_the_csv_module_reads_the_rewritten_file_as_it_reads_the_file():
    """Seeded: every record and cell, the CRs inside quoted cells among them, is the one
    the csv module (which reads a lone CR as a line end) reads in the file as uploaded."""
    rng = random.Random(20261224)
    for _ in range(3000):
        raw = rng.choice([b"", b"\xef\xbb\xbf"]) + b"".join(
            rng.choice(_PIECES) for _ in range(rng.randint(0, 14)))
        assert _csv_records(csv_lines.lone_crs_as_lf(raw)) == _csv_records(raw), raw


_LIMIT = 5 * 1024 * 1024
_COSTLY = {
    "5M lone CRs": b"\r" * _LIMIT,
    "one cell of escaped quotes": b'h\r"' + b'""' * (_LIMIT // 2 - 3) + b'"\r',
    "quotes inside a quoted cell, alternating": b'h\r"' + b'a""' * (_LIMIT // 3 - 2) + b'"\r',
    "1.3M quoted cells": b'h\r' + b'"a",' * (_LIMIT // 4 - 1) + b'"a"\r',
    "a CR-only export with quoted cells": b"date,category,quantity,unit\r"
                                          + b'2025-01-01,"diesel, red",5,L\r' * (_LIMIT // 30),
}


@pytest.mark.parametrize("shape", sorted(_COSTLY))
def test_reading_lone_crs_as_lf_costs_about_a_copy_of_the_file(shape):
    """A 5 MB file is rewritten in at most two more copies of itself. Matching each lone
    CR, and each quoted cell, as its own re.sub match spent 270 to 560 MB on these. (The
    costliest file left is one of 1.3M quoted cells that each hold a CR: 160 MB.)"""
    raw = _COSTLY[shape]
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    try:
        out = csv_lines.lone_crs_as_lf(raw)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        if started:
            tracemalloc.stop()
    assert b"\r" not in out and len(out) == len(raw)
    assert peak <= 2 * len(raw), f"{peak:,} bytes to rewrite a {len(raw):,}-byte file"

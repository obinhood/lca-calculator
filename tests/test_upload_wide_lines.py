"""A header wider than any spreadsheet saves, or a first row wider than its header, is
refused before pandas reads the file.

Found by the second verifier of the ingestion branch: a 5 MB header of 1.7M cells, under
the upload's 5,242,880-byte limit, took pandas 34 s of CPU and about 3 GB to read before
the refusal; a first row of 1.7M cells under a four-column header ran for minutes, as
pandas built an index of its extra cells. So did a narrower one: a 1.1 MB file whose
first row has 16,384 cells, over 49,000 rows, took 93 s and 1.6 GB, all to be refused
for the row. Any key holder could hold a worker so.
"""
import csv
import random

import pytest

from app.services import csv_identifiers, csv_lines
from tests.test_upload_csv_header import (  # noqa: F401  (api and its fixture)
    ACTS, HOURLY, _context, _stored_activities, _stored_hours, api, migrated_db)

WIDEST = 18_278                 # the most columns a spreadsheet saves (Google Sheets')
LIMIT = 5 * 1024 * 1024         # main.MAX_UPLOAD_BYTES
ROUTES = {"/activities/upload_csv": ACTS, "/hourly/loads": HOURLY}


@pytest.fixture(autouse=True)
def csv_limit_at_its_default():
    """The csv module's field limit as a fresh worker has it: it is the process's, and
    reading an earlier upload raises it."""
    before = csv.field_size_limit(131_072)
    yield
    csv.field_size_limit(before)


@pytest.fixture
def pandas_reads(monkeypatch):
    """How long each file pandas is asked to read was. One of over 1 MiB fails the read
    at once: these files are to be refused before pandas, and reading one takes minutes."""
    seen, real = [], csv_identifiers.pd.read_csv

    def spy(source, *args, **kwargs):
        seen.append(len(source.getvalue()))
        if seen[-1] > 2 ** 20:
            raise AssertionError(f"pandas was asked to read {seen[-1]:,} bytes")
        return real(source, *args, **kwargs)
    monkeypatch.setattr(csv_identifiers.pd, "read_csv", spy)
    return seen


def _post(client, hdr, route, body: bytes):
    assert len(body) <= LIMIT, len(body)
    return client.post(route, headers=hdr, files={"file": ("f.csv", body, "text/csv")})


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("blank,lead", [(b"", b""), (b"", b"x" * 200_000 + b","),
                                        (b"\n \t\n\r\n", b"")],
                         ids=["small", "long-first", "after-blank-lines"])
def test_a_header_wider_than_a_spreadsheet_is_refused_before_pandas_reads_it(
        api, pandas_reads, route, blank, lead):
    client, hdr, path = api
    cells = (LIMIT - len(blank) - len(lead)) // 3
    r = _post(client, hdr, route, blank + lead + b"ab," * (cells - 1) + b"ab\n")
    columns = cells + (1 if lead else 0)
    assert r.status_code == 400, r.text[:300]
    assert len(r.content) < 16_000, f"answered {len(r.content):,} bytes"
    detail, context = r.json()["detail"], _context(r)
    assert detail.startswith(f"the header names {columns:,} columns, more than the "
                             f"{WIDEST:,} of any spreadsheet"), detail[:300]
    assert detail.index("Save the sheet") < detail.index("Its header reads as"), detail
    assert f"and {columns - 10:,} more" in detail, detail[-300:]
    assert (context.get("columns"), context.get("most")) == (columns, WIDEST), context
    assert pandas_reads == [], "pandas read the file before it was refused"
    assert _stored_activities(path) == [] and _stored_hours(path) == []


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("between,line", [(b"", 2), (b" \n\r\n", 4)],
                         ids=["next-line", "after-blank-lines"])
def test_a_first_row_wider_than_a_spreadsheet_is_refused_before_pandas_reads_it(
        api, pandas_reads, route, between, line):
    client, hdr, path = api
    header = ROUTES[route].encode()
    cells = (LIMIT - len(header) - len(between)) // 3
    r = _post(client, hdr, route, header + between + b"ab," * (cells - 1) + b"ab\n")
    assert r.status_code == 400, r.text[:300]
    assert len(r.content) < 16_000, f"answered {len(r.content):,} bytes"
    columns = header.count(b",") + 1
    detail = r.json()["detail"]
    assert detail.startswith(
        f"row 0 (line {line} of the file) has {cells:,} cells where the header names "
        f"{columns} columns"), detail[:300]
    # a header naming every cell would itself be refused: that is no remedy here
    assert detail.endswith("(a trailing comma on a row is a cell).") \
        and "name the extra column" not in detail, detail
    assert {k: _context(r).get(k) for k in ("row", "line", "cells", "columns")} == {
        "row": 0, "line": line, "cells": cells, "columns": columns}, _context(r)
    assert pandas_reads == [], "pandas read the file before it was refused"
    assert _stored_activities(path) == [] and _stored_hours(path) == []


@pytest.mark.parametrize("cells", [5, 16_384])
def test_a_first_row_wider_than_its_header_is_refused_before_pandas_reads_it(
        api, pandas_reads, cells):
    """Over 49,000 rows the file is 1.1 MB; pandas took 93 s and 1.6 GB to read it as
    an index of the first row's 16,380 extra cells, refused only after."""
    client, hdr, path = api
    header = "date,category,quantity,unit\n"
    first = "2025-05-01,diesel,5,L" + ",x" * (cells - 4) + "\n"
    body = (header + first + "2025-05-02,diesel,6,L\n" * 49_000).encode()
    r = _post(client, hdr, "/activities/upload_csv", body)
    assert r.status_code == 400, r.text[:300]
    detail = r.json()["detail"]
    assert detail == (
        f"row 0 (line 2 of the file) has {cells:,} cells where the header names 4 "
        f"columns, so its cells would be read under the wrong columns: nothing in this "
        f"file was stored. Give every row the header's columns (a trailing comma on a "
        f"row is a cell), or name the extra column in the header."), detail
    assert pandas_reads == [], f"pandas read {pandas_reads} bytes before the refusal"
    assert _stored_activities(path) == []
    # the remedy it names, followed: the extra columns named, the file is read
    named = header.rstrip("\n") + "".join(f",x{i}" for i in range(cells - 4)) + "\n"
    followed = _post(client, hdr, "/activities/upload_csv",
                     (named + first + "2025-05-02,diesel,6,L\n").encode())
    assert followed.status_code == 200, followed.text[:300]
    assert _stored_activities(path) == [("diesel", 5.0, "L"), ("diesel", 6.0, "L")]


def test_a_header_and_row_as_wide_as_a_spreadsheet_are_read_as_they_always_were(api):
    """The control, at the limit: 18,278 columns, the required ones among them."""
    client, hdr, path = api
    extra = WIDEST - ACTS.count(",") - 1
    header = ACTS.rstrip("\n") + "".join(f",x{i}" for i in range(extra)) + "\n"
    row = "2025-05-01,diesel,,van,5,L,GB" + "," * extra + "\n"
    r = _post(client, hdr, "/activities/upload_csv", (header + row).encode())
    assert r.status_code == 200, r.text[:300]
    assert _stored_activities(path) == [("diesel", 5.0, "L")]
    over = _post(client, hdr, "/activities/upload_csv",
                 (header.rstrip("\n") + ",one_more\n" + row).encode())
    assert over.status_code == 400 and _context(over).get("columns") == WIDEST + 1, over.text


def _first_two(body: bytes) -> list:
    """The header and first row of `body` as the row count reads them, with their lines."""
    out = []
    for n in (1, 2):
        seen = []

        def holds(record, n=n):
            seen.append(record)
            return len(seen) == n
        found = csv_identifiers._first_record(body, holds)
        out += [(found[2], found[1])] if found else []
    return out


def test_the_leading_records_are_the_ones_the_row_count_reads():
    """Differential, seeded: the header and first row the width check reads, passing runs
    of blank lines at C speed, are the records the row count reads, on the same lines."""
    from tests.test_upload_line_ends import _POOL, _TARGETS
    rng = random.Random(1223)
    pool = _POOL + _TARGETS + [b'"open', b'a,"b', b"   ", b" \t"]
    for _ in range(1000):
        lines = [rng.choice(pool) for _ in range(rng.randint(0, 6))]
        ends = [rng.choice([b"\n", b"\r\n", b"\r"]) for _ in lines]
        if ends and rng.random() < 0.3:
            ends[-1] = b""
        body = csv_lines.lone_crs_as_lf(
            rng.choice([b"", b"\xef\xbb\xbf", b"\n", b" \n"])
            + b"".join(line + end for line, end in zip(lines, ends)))
        assert csv_lines.leading_records(body, 2) == _first_two(body), body

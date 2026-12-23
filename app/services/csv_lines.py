"""How the lines of an uploaded CSV are read before pandas reads the file.

pandas' C parser misreads a CR that ends a line on its own, and its cost on a file
grows with every cell of the header and of the first row. So csv_identifiers reads the
line ends, the header and the first row first, as the csv module reads them; each
helper here costs about a copy of the file, whatever the file holds.
"""
import csv
import re

BOM = b"\xef\xbb\xbf"

# Where a quote opens a quoted cell: at the start of a cell, as both readers take it.
_CELL_START = rb"(?:(?<=[,\r\n])|\A)"
# A run of the file in which no CR is inside a quoted cell: text outside quotes, CRs and
# all; a closed quoted cell with no CR in it; a quote inside a cell, which is text.
# Possessive: the re module then keeps no state for each repetition (it kept 300 MB for
# a 5 MB cell of escaped quotes), and a run ends only at a quoted cell a CR is in.
_RUN = rb'(?:' + _CELL_START + rb'"(?:[^"\r]+|"")*+"|[^"]++|(?<=[^,\r\n])")++'
# The file's first run; or a quoted cell a CR is in, kept whole, and the run after it.
_RUN_OR_CR_CELL = re.compile(rb'(?P<lead>' + _RUN + rb')|(?P<cell>' + _CELL_START
                             + rb'"(?:[^"]+|"")*+"?)(?P<run>' + _RUN + rb')?')


def lone_crs_as_lf(raw: bytes) -> bytes:
    """`raw` with every CR that ends a line on its own, outside a quoted cell, as LF; in
    such a file a CRLF outside a quoted cell is LF too, which no reader tells apart. A
    CR inside a quoted cell is kept. One match per quoted cell a CR is in: re.sub spends
    some 90 bytes on each match, and on one per lone CR spent 450 MB on a 5 MB file."""
    if not re.search(rb"\r(?!\n)", raw):
        return raw
    body = raw[len(BOM):] if raw.startswith(BOM) else raw
    return raw[:len(raw) - len(body)] + _RUN_OR_CR_CELL.sub(_line_ends_as_lf, body)


def _line_ends_as_lf(match) -> bytes:
    run = match.group("lead") or match.group("run") or b""
    return (match.group("cell") or b"") + run.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


# From the start of a record, the lines csv_identifiers' row count skips: spaces and tabs
# only. After lone_crs_as_lf a CR outside a quoted cell ends a CRLF, so such a run of
# lines is the run of these characters up to its last LF, or to the end of the file. (A
# character class, not a repeated group: the re module keeps state for each repetition
# of a group, a gigabyte for 5M lines.)
_BLANKS = re.compile(r"[ \t\r\n]*")


def leading_records(raw: bytes, count: int) -> list:
    """[(record, line)] for the first `count` records of `raw` as lone_crs_as_lf leaves
    it, read and skipped as csv_identifiers' row count reads and skips them, with the
    file line each ends on: without reading past them, so a file of millions of blank
    lines costs what pandas' own skip does. Each run of skipped lines is passed at C
    speed; only a record's own lines reach the csv module."""
    text = (raw[len(BOM):] if raw.startswith(BOM) else raw).decode("latin-1")
    allow_cells_as_long_as(text)
    out, pos, end = [], 0, 0

    def lines_from(at):
        nonlocal end
        while at < len(text):
            stop = text.find("\n", at)
            end = len(text) if stop < 0 else stop + 1
            yield text[at:end]
            at = end
    while len(out) < count:
        blank = _BLANKS.match(text, pos).end()
        if blank == len(text):
            break
        last = text.rfind("\n", pos, blank)
        pos = last + 1 if last >= 0 else pos
        try:
            record = next(csv.reader(lines_from(pos)))
        except (csv.Error, StopIteration):
            break
        pos = end
        # the line ends before it, CRLF, CR or LF, counted as the row count counts them
        ends = text.count("\n", 0, pos) + text.count("\r", 0, pos) - text.count("\r\n", 0, pos)
        out.append((record, ends if text.endswith(("\n", "\r"), 0, pos) else ends + 1))
    return out


def allow_cells_as_long_as(text) -> None:
    """Let the csv module read a cell as long as `text`: a header cell may be as long as
    the file. Its limit is the process's, and only ever raised here, to the length of an
    upload in hand (at most 5 MiB)."""
    if csv.field_size_limit() < len(text):
        csv.field_size_limit(len(text))

"""How the lines of an uploaded CSV are read before pandas reads the file.

pandas' C parser misreads a CR that ends a line on its own, so csv_identifiers reads
line ends first, as the csv module reads them, at about the cost of a copy of the file
whatever the file holds.
"""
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

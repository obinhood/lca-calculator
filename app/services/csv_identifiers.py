"""An identifier in an uploaded CSV is text: read it as the text in the file, and know
what an earlier upload, which did not, may have stored instead.

pandas infers a type for every column it reads. For an identifier that is a rewrite:
  * a column of whole numbers is read as integers: meter "007" was stored as "7";
  * one blank or decimal cell makes the column floating point: "1001" was stored as
    "1001.0", two 18-digit EANs that differ in their last digits as one
    "8.7168712e+17", and an id with leading zeros lost its trailing digits;
  * "NA", "N/A", "None", "null", "nan" ... are read as missing: a meter named "NA" fell
    to the unnamed default meter and overwrote its hour, and Namibia ("NA") was stored
    as the default geography, GB;
  * "true"/"FALSE" in any case are booleans ("True"/"False"), and "Infinity", "+inf"
    in any case are floats ("inf"/"-inf").
The same meter re-uploaded after such a rewrite lands under a second name, and the
hourly matcher summed both: one meter's day, re-sent in a file with one blank meter
cell, read 48.5 kWh and complete where 24.5 kWh was used.

READ AS TEXT
`read_upload_csv`, the one reader every CSV upload route uses, reads the named columns
as the text in the file — dtype str, no spelling read as missing — and every other
column exactly as pandas always has, so a blank kWh is still missing and a number still
parses as one. A genuinely blank identifier cell reads as "", which each caller maps as
it always has. A file it would misread is refused before a row of it is read: a NUL
byte, a column named twice, or a header without the columns the caller requires.

WHAT AN EARLIER UPLOAD MAY HAVE STORED
A row written before this cannot be re-read: the file is gone, and so is which upload
wrote which id. `could_be_misread` says whether one id could be pandas' rewrite of
another, so the hourly matcher can withhold an hour two such ids both hold rather than
sum them. Nothing here rewrites a stored id: "007" and "7" may be two real meters.
"""
import csv
import io
import math
import re
from bisect import bisect_left, bisect_right
from typing import Iterable, Mapping, Optional

import pandas as pd

from .csv_lines import BOM as _BOM, allow_cells_as_long_as, leading_records, lone_crs_as_lf

DEFAULT_METER = "default"

# pandas' default missing-value spellings for read_csv. Written out rather than imported
# from a private pandas module; tests/test_csv_identifiers.py pins it to pandas' list.
PANDAS_DEFAULT_NA = frozenset({
    "", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND",
    "1.#QNAN", "<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null"})
# The hourly upload also read these as blank, in any case (main._csv_str).
_BLANK_TO_THE_HOURLY_UPLOAD = frozenset({"nan", "nat", "none"})
# "NA" is a region code (Namibia), not a placeholder; every other spelling above is.
_REGION_CODES_PANDAS_READ_AS_MISSING = frozenset({"NA"})

# ASCII digits only: Python's \d also matches "٧", which pandas does not read as 7.
_INTEGER = re.compile(r"[+-]?[0-9]+")
_CANONICAL_INTEGER = re.compile(r"0|[1-9][0-9]*")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
# pandas reads "inf"/"infinity" in any case, with an optional sign, as a float.
_INFINITY = re.compile(r"([+-]?)(?:inf|infinity)", re.IGNORECASE)
# ... and "true"/"false" in any case, in a column of nothing else (or blanks), as a bool.
_BOOLEANS = {"True": "true", "False": "false"}

# HOW FAR PANDAS' FLOAT PARSER STORES A NUMBER FROM ITS TEXT. read_csv's converter keeps
# the first 17 digit characters of the mantissa — leading zeros included — drops the
# rest, then rounds as it scales. So an id is stored within one unit in the place of its
# 17th digit character (nothing when it has 17 or fewer) plus a rounding slack.
# Measured with pandas 2.2.3, the version requirements.txt pins, over 1,098,240 ids with
# 0-21 leading zeros, 1-26 significant digits, a sign or a fraction, in a float column:
# |stored - float(id)| never exceeded that unit plus 2 units in the last place (peak
# exactly 2.000, e.g. "930824651288733.93" stored "930824651288734.1"). The slack used
# is twice the peak.
_PARSER_DIGITS = 17
_PARSER_SLACK_ULPS = 4


class UploadRefused(ValueError):
    """An uploaded file refused before a row of it is read, because the reader would
    misread it. `context` is the structure behind the message, for `error.context`."""

    def __init__(self, message: str, **context):
        super().__init__(message)
        self.context = context


def read_upload_csv(raw: bytes, *, text_columns: Iterable[str], required: Iterable[str],
                    renames: Optional[Mapping[str, str]] = None) -> pd.DataFrame:
    """`raw` as a DataFrame whose columns are its header's names after strip().lower()
    and `renames`, in which `text_columns` hold the text in the file. THE reader of an
    uploaded CSV: every CSV upload route reads its file here, and the header once.

    A CR that ends a line on its own (Excel for Mac's "CSV (Macintosh)", or a stray one)
    is read as the LF the csv module reads it as: pandas' C parser misread one in places,
    and stored a row's cells one column to the left, the header as a row, or 262,145 rows
    for an 89-byte file. A CR inside a quoted cell is the cell's text, as it always was.

    Refuses (UploadRefused) a file it would misread, before any row of it is returned:
      * a NUL byte anywhere, naming the first row that holds one. pandas' C parser ends
        a cell at one: the quantity "1<NUL>000" was stored as 1.0, and the meter
        "M1<NUL>-spare" read as "M1" and replaced M1's stored hour.
      * a header of more than _WIDEST cells, more than any spreadsheet saves: refused
        before pandas reads it, which took 34 s and 3 GB for a 5 MB header of 1.7M cells.
      * a header without every `required` column. A semicolon- or tab-delimited file
        reads as ONE column, and stored a blank activity for each of its rows. Checked
        first: a file that is not this CSV at all (a JSON export) lacks them too.
      * a header naming one column twice, once normalised and renamed. pandas renamed a
        second "quantity" to "quantity.1" and the upload kept the first figure.
      * a first row with more cells than the header has columns. pandas reads its
        leading cells as an index and every other cell under the wrong column:
        "2025-05-01,diesel,5,L," under four columns was stored as category "5". Refused
        before pandas reads the file: reading one whose first row has 16,384 cells, over
        49,000 rows, took 93 s and 1.6 GB.
    A refusal says its remedy first, then quotes at most _SHOWN names of the header,
    each cut to _CUT characters, with how many there are: the header of a file that is
    not a CSV is as long as its first line, and was echoed back several times over.
    `text_columns` are read as str with no missing-value spellings: "007" stays "007",
    "NA" stays "NA", and a blank cell is "". Every other column is read with pandas'
    default missing values, as it always was. A blank header cell (a trailing comma) is
    a column named "unnamed: <position>", as pandas has always named it.
    """
    raw = lone_crs_as_lf(raw)
    _refuse_nul(raw)
    _refuse_wide_lines(raw)
    renames = renames or {}
    first = pd.read_csv(io.BytesIO(raw), header=None, nrows=1, dtype=str,
                        keep_default_na=False)
    written = [str(c) for c in first.iloc[0]] if len(first) else []
    names = []
    for i, w in enumerate(written):
        n = w.strip().lower()
        names.append(renames.get(n, n) or f"unnamed: {i}")
    missing = sorted({c.strip().lower() for c in required} - set(names))
    if missing:
        raise UploadRefused(
            f"CSV is missing required column(s): {missing}: nothing in this file was "
            f"stored. {_delimiter_hint(written)} Its header reads as "
            f"{_columns(len(written))}: {_quoted(written)}.", missing=missing,
            columns=len(written), header=[cut_text(w) for w in written[:_SHOWN]])
    columns = {}
    for i, n in enumerate(names):
        columns.setdefault(n, []).append(i)
    duplicated = [(n, at) for n, at in columns.items() if len(at) > 1]
    if duplicated:
        shown = [(n, at, list(dict.fromkeys(written[i] for i in at)))
                 for n, at in duplicated[:_SHOWN]]
        said = "; ".join(
            f"{cut_text(n)!r} ({len(at):,} columns: {_letters_of(at)}"
            + (f", written {_quoted(s, _SHOWN_SPELLINGS)})" if s != [n] else ")")
            for n, at, s in shown)
        more = f", and {len(duplicated) - _SHOWN:,} more" if len(duplicated) > _SHOWN else ""
        # Each name shown, cut, with the spreadsheet letters of its first columns and its
        # distinct spellings: two names cut alike are told apart by where they are.
        raise UploadRefused(
            f"the header names a column more than once, so which of its figures to keep "
            f"would be a guess: nothing in this file was stored. Name each column once. "
            f"Named more than once: {said}{more}.", duplicated_columns=len(duplicated),
            duplicated=[{"name": cut_text(n),
                         "columns": [_letters(i) for i in at[:_SHOWN_SPELLINGS]],
                         "written": [cut_text(w) for w in s[:_SHOWN_SPELLINGS]]}
                        for n, at, s in shown])
    wanted = {c.strip().lower() for c in text_columns}
    text = [n for n in names if n in wanted]
    blank = sorted(PANDAS_DEFAULT_NA)
    df = pd.read_csv(io.BytesIO(raw), header=0, names=names,
                     dtype={c: str for c in text}, keep_default_na=False,
                     na_values={c: blank for c in names if c not in text})
    if not isinstance(df.index, pd.RangeIndex):    # refused above, as the csv module reads
        wide = _first_record(raw, lambda record: len(record) > len(names))
        row, line, cells = (wide[0], wide[1], len(wide[2])) if wide else (0, None, None)
        raise _wider_than_its_header(row, line, cells, len(names))
    return df


def _wider_than_its_header(row: int, line: Optional[int], cells: Optional[int],
                           columns: int) -> UploadRefused:
    at = f" (line {line} of the file)" if line else ""
    # Naming the extra columns is a remedy only while the header stays one a sheet saves.
    name = ", or name the extra column in the header" if (cells or 0) <= _WIDEST else ""
    return UploadRefused(
        f"row {row}{at} has {f'{cells:,}' if cells else 'more'} cells where the header "
        f"names {columns:,} columns, so its cells would be read under the wrong columns: "
        f"nothing in this file was stored. Give every row the header's columns (a "
        f"trailing comma on a row is a cell){name}.",
        row=row, line=line, cells=cells, columns=columns)


# The most columns a spreadsheet saves: Google Sheets' 18,278 (column ZZZ). Excel's and
# LibreOffice's rows hold 16,384.
_WIDEST = 18_278


def _refuse_wide_lines(raw: bytes) -> None:
    """Refuse `raw` before pandas reads it if its header has more than _WIDEST cells, or
    its first row more cells than the header has columns, as the csv module reads them
    (and, for a first row, as pandas does: the two agreed on 19,490 seeded files)."""
    records = leading_records(raw, 2)
    if records and len(records[0][0]) > _WIDEST:
        header = records[0][0]
        raise UploadRefused(
            f"the header names {len(header):,} columns, more than the {_WIDEST:,} of any "
            f"spreadsheet, so the file is not a sheet saved as CSV: nothing in this file "
            f"was stored. Save the sheet as a comma-separated CSV whose first line names "
            f"its columns. Its header reads as {_columns(len(header))}: "
            f"{_quoted(header)}.", columns=len(header), most=_WIDEST,
            header=[cut_text(w) for w in header[:_SHOWN]])
    if len(records) == 2 and len(records[1][0]) > len(records[0][0]):
        (header, _line), (row, line) = records
        raise _wider_than_its_header(0, line, len(row), len(header))


# How much of a header a refusal quotes back: names, characters of each, and spellings of
# one name read twice. A JSON export uploaded as a CSV is one line of 60,000 cells.
_SHOWN, _CUT, _SHOWN_SPELLINGS = 10, 40, 3


def cut_text(text: str) -> str:
    """`text`, or its first _CUT characters and '...': how much of a cell a refusal
    quotes back."""
    return text if len(text) <= _CUT else text[:_CUT] + "..."


def _quoted(names, limit: int = _SHOWN) -> str:
    """At most `limit` of `names`, each cut and quoted, then how many more there are."""
    shown = [repr(cut_text(n)) for n in names[:limit]]
    if len(names) > limit:
        return f"{', '.join(shown)} and {len(names) - limit:,} more"
    if len(shown) < 2:
        return shown[0] if shown else "none"
    return f"{', '.join(shown[:-1])} and {shown[-1]}"


def _columns(count: int) -> str:
    return f"{count:,} column" + ("" if count == 1 else "s")


def _letters(index: int) -> str:
    """The letters a spreadsheet gives the column at 0-based `index`: A, ..., Z, AA."""
    letters, index = "", index + 1
    while index:
        index, last = divmod(index - 1, 26)
        letters = chr(ord("A") + last) + letters
    return letters


def _letters_of(at) -> str:
    """The letters of at most _SHOWN_SPELLINGS of the columns `at` (two or more), then
    how many more."""
    shown = [_letters(i) for i in at[:_SHOWN_SPELLINGS]]
    if len(at) > len(shown):
        return f"{', '.join(shown)} and {len(at) - len(shown):,} more"
    return f"{', '.join(shown[:-1])} and {shown[-1]}"


def _delimiter_hint(written) -> str:
    """The remedy for a header without the required columns: the delimiter it holds, if
    any, else to name them."""
    for sep, name in ((";", "semicolon"), ("\t", "tab")):
        if any(sep in w for w in written):
            return (f"Its header holds {sep!r}, so the file looks {name}-delimited, and only "
                    f"a comma separates columns here: save it as a comma-separated CSV.")
    return "Name them in its first line, separated by commas."


_LINE_END = re.compile(rb"\r\n|\r|\n")
_HEADER = -1
# A line pandas reads as no row (skip_blank_lines): nothing but spaces and tabs. Measured
# with pandas 2.2.3: a quoted "" or " ", a quoted line break, a form feed, a vertical tab
# and \x1c-\x1f are each a row, though str.strip() takes the last four for blank.
_SKIPPED_LINE = re.compile(r"[ \t]*(?:\r\n|\r|\n)?")


def _refuse_nul(raw: bytes) -> None:
    """Refuse `raw` if it holds a NUL byte, naming the first row (or the header) holding
    one, counted as check_records counts rows: from 0, the first row under the header."""
    at = raw.find(b"\x00")
    if at < 0:
        return
    line = len(_LINE_END.findall(raw, 0, at)) + 1
    found = _first_record(raw, lambda record: any("\x00" in cell for cell in record))
    row = found[0] if found else None
    if row == _HEADER:
        where, context = f"the header (line {line} of the file)", {"row": None}
    elif row is None:
        where, context = f"line {line} of the file", {}
    else:
        where, context = (f"row {row} (line {line} of the file; rows are counted from 0, "
                          f"the first row under the header)", {"row": row})
    if raw[:4] == b"PK\x03\x04":
        hint = " The file is a ZIP archive, as an .xlsx workbook is: save it as 'CSV UTF-8'."
    elif raw[:2] in (b"\xff\xfe", b"\xfe\xff") or raw[:200].count(b"\x00") * 4 >= len(raw[:200]):
        hint = (" The file looks UTF-16 encoded (Excel's 'Unicode Text'): save it as "
                "'CSV UTF-8'.")
    else:
        hint = " Remove the NUL byte from the cell, or re-export the file as 'CSV UTF-8'."
    raise UploadRefused(
        f"the file holds a NUL byte (0x00) in {where}. A CSV reader ends a cell at one, "
        f"so the cell would be stored cut short: nothing in this file was "
        f"stored.{hint}", line=line, **context)


def _first_record(raw: bytes, holds):
    """(row, line, cells) of the first record of `raw` that `holds` is true of, counted as
    check_records counts rows (from 0, the first row under the header; _HEADER is the
    header), with the file line it ends on. None if none is, or the file is unreadable.

    Read with the csv module, which keeps a NUL inside a cell and a quoted newline inside
    its row, over a latin-1 decoding (one character per byte, so a UTF-8 file splits into
    the same cells), and counted as pandas counts: a leading UTF-8 byte-order mark is no
    text, and a record that is one line of nothing but spaces and tabs is no row. Any
    other record is one: a quoted "" read as blank put every later row one too low."""
    text = raw[len(_BOM):] if raw.startswith(_BOM) else raw
    allow_cells_as_long_as(text)
    lines = io.StringIO(text.decode("latin-1"), newline="").readlines()
    try:
        reader = csv.reader(lines)
        row, read = _HEADER - 1, 0
        for record in reader:
            span, read = lines[read:reader.line_num], reader.line_num
            if len(span) == 1 and _SKIPPED_LINE.fullmatch(span[0]):
                continue
            row += 1
            if holds(record):
                return row, reader.line_num, record
    except csv.Error:
        return None
    return None


def text_cell(value) -> str:
    """A cell of a column read by read_upload_csv, stripped; "" when the column is
    absent. No spelling means blank: "NA" and "None" are ids like any other."""
    return "" if value is None else str(value).strip()


def read_as_blank_before(text: str) -> bool:
    """True for a spelling the hourly upload read as a blank cell before identifiers
    were read as text: pandas' missing-value spellings and _csv_str's nan/nat/none."""
    return text in PANDAS_DEFAULT_NA or text.lower() in _BLANK_TO_THE_HOURLY_UPLOAD


def region_cell(value) -> str:
    """A grid_region cell as text, or "" for a placeholder ("N/A", "None", "null", "nan",
    "#N/A", ...) — a cell that names no region, refused as missing as it always was.
    "NA" is Namibia's code and is kept."""
    text = text_cell(value)
    if text in _REGION_CODES_PANDAS_READ_AS_MISSING or not read_as_blank_before(text):
        return text
    return ""


def _as_pandas_integer(text: str) -> str:
    """How str() prints the integer pandas reads from `text`: "+007" -> "7",
    "-007" -> "-7", "-0" -> "0". Spelled out, not int(), which refuses 4,300+ digits."""
    digits = text.lstrip("+-").lstrip("0") or "0"
    return f"-{digits}" if text.startswith("-") and digits != "0" else digits


def _float_shaped(text: str) -> bool:
    """True when `text` is how str() prints a finite float: "1001.0", "8.7168712e+17"."""
    return (_NUMBER.fullmatch(text) is not None and math.isfinite(float(text))
            and text == repr(float(text)))


def _truncation_unit(number: str) -> float:
    """The place value of the 17th digit character of `number`'s mantissa, leading
    zeros counted — what pandas' parser may drop. 0.0 when it has 17 or fewer."""
    mantissa, _, exponent = number.lstrip("+-").lower().partition("e")
    whole, _, fraction = mantissa.partition(".")
    if len(whole) + len(fraction) <= _PARSER_DIGITS:
        return 0.0
    # Clamped before int(), so an absurdly long exponent cannot hit Python's limit on
    # integer strings; float() of the result is then 0.0 or inf, never an error.
    digits = exponent.lstrip("+-").lstrip("0")
    power = int(digits or "0") if len(digits) <= 7 else 10 ** 7
    power = -power if exponent.startswith("-") else power
    return float(f"1e{power + len(whole) - _PARSER_DIGITS}")


def _parser_tolerance(given: str, value: float, near: float) -> float:
    """How far from `value` (= float(given)) pandas may have stored `given`, judged at
    magnitude `near`."""
    return _truncation_unit(given) + _PARSER_SLACK_ULPS * math.ulp(near)


def could_be_misread(stored: str, given: str) -> bool:
    """True when an upload that let pandas type its identifier columns could have stored
    the id `given` as the different string `stored`:

      * "default" for a spelling read as missing ("NA", "None", "null", "nan", ...);
      * "True"/"False" for "true"/"FALSE"/... in any case;
      * "inf"/"-inf" for "Infinity", "+INF", "-infinity", ... in any case;
      * the integer pandas read from it: "7" for "007" or "+7";
      * the float pandas read from it, as str() prints one, within the parser's error
        (_PARSER_SLACK_ULPS): "1001.0" for "1001", "8.7168712e+17" for an 18-digit EAN,
        "776460178323850.0" for "000776460178323854".
    Directional: pandas adds no leading zero, so a stored "007" is not a misreading of
    "7", and a stored "7.50" (not how a float prints) is text as given. The matcher
    withholds an hour either way round: which id came first is not recorded.
    """
    if stored == given:
        return False
    if stored == DEFAULT_METER:
        return read_as_blank_before(given)
    if stored in _BOOLEANS:
        return given.lower() == _BOOLEANS[stored]
    if stored in ("inf", "-inf"):
        m = _INFINITY.fullmatch(given)
        return m is not None and (m.group(1) == "-") == (stored == "-inf")
    if not _NUMBER.fullmatch(given):
        return False
    if _INTEGER.fullmatch(given) and stored == _as_pandas_integer(given):
        return True
    if not _float_shaped(stored):
        return False
    x, v = float(stored), float(given)
    return (math.isfinite(v)
            and abs(x - v) <= _parser_tolerance(given, v, max(abs(x), abs(v))))


def misreadings_among(ids: Iterable[str]) -> set:
    """{(stored, given)} for every two of `ids` where could_be_misread(stored, given).

    Only pairs that can qualify are compared. The stored side of a rewrite is "default",
    "True", "False", "inf" or "-inf" (each checked against every id), the integer
    computed from a given id that is not already one (a lookup), or a float-shaped id
    within the parser's error of a number-shaped given (a binary search over the sorted
    float-shaped ids). So two canonical integers — consecutive EANs, say — are never
    compared, and the cost is O(n log n) plus the candidates each search returns. An id
    with many leading zeros has a wide tolerance (_truncation_unit), and is compared with
    every float-shaped id inside it.
    """
    ids = {i for i in ids if isinstance(i, str)}
    pairs = set()
    for stored in (DEFAULT_METER, *_BOOLEANS, "inf", "-inf"):
        if stored in ids:
            pairs |= {(stored, g) for g in ids if could_be_misread(stored, g)}
    for given in ids:
        if _INTEGER.fullmatch(given) and not _CANONICAL_INTEGER.fullmatch(given):
            stored = _as_pandas_integer(given)
            if stored in ids and could_be_misread(stored, given):
                pairs.add((stored, given))
    floats = sorted((float(s), s) for s in ids if _float_shaped(s))
    keys = [x for x, _ in floats]
    for given in ids if floats else ():
        if not _NUMBER.fullmatch(given):
            continue
        v = float(given)
        if not math.isfinite(v):
            continue
        # Wide enough for any stored x the rule accepts. Its slack is judged at
        # max(|x|, |v|), and a unit in the last place doubles across a power of two:
        # an accepted x is within twice the tolerance judged at |v|.
        reach = 2 * _parser_tolerance(given, v, abs(v))
        for _x, stored in floats[bisect_left(keys, v - reach):bisect_right(keys, v + reach)]:
            if could_be_misread(stored, given):
                pairs.add((stored, given))
    return pairs

"""An identifier in an uploaded CSV is text: read it as the text in the file, and know
what an earlier upload, which did not, may have stored instead.

pandas infers a type for every column it reads. For an identifier that is a rewrite:
  * a column of whole numbers is read as integers: meter "007" was stored as "7";
  * one blank cell makes the column floating point: "1001" was stored as "1001.0", and
    two 18-digit EANs that differ in their last digits as one "8.7168712e+17";
  * "NA", "N/A", "None", "null", "nan" ... are read as missing: a meter named "NA" fell
    to the unnamed default meter and overwrote its hour, and Namibia ("NA") was stored
    as the default geography, GB.
The same meter re-uploaded after such a rewrite lands under a second name, and the
hourly matcher summed both: one meter's day, re-sent in a file with one blank meter
cell, read 48.5 kWh and complete where 24.5 kWh was used.

READ AS TEXT
`read_csv_keeping_text` reads the named columns as the text in the file — dtype str, no
spelling read as missing — and every other column exactly as pandas always has, so a
blank kWh is still missing and a number still parses as one. A genuinely blank
identifier cell reads as "", which each caller maps as it always has.

WHAT AN EARLIER UPLOAD MAY HAVE STORED
A row written before this cannot be re-read: the file is gone. `could_be_misread` says
whether one stored id could be an earlier upload's rewrite of another, so the hourly
matcher can withhold an hour both hold load in rather than sum them. Nothing here
rewrites a stored id: "007" and "7" may be two real meters.
"""
import io
import math
import re
from typing import Iterable

import pandas as pd

DEFAULT_METER = "default"

# pandas' default missing-value spellings for read_csv. Written out rather than imported
# from a private pandas module; tests/test_csv_identifiers.py pins it to pandas' list.
PANDAS_DEFAULT_NA = frozenset({
    "", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND",
    "1.#QNAN", "<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null"})
# The hourly upload also read these as blank, in any case (main._csv_str).
_BLANK_TO_THE_HOURLY_UPLOAD = frozenset({"nan", "nat", "none"})

_INTEGER = re.compile(r"[+-]?\d+")
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
# pandas' own float parsing is not always correctly rounded. Measured against Python's
# float(): whole numbers up to 10**19 land at most 2 units in the last place away.
_PANDAS_FLOAT_ULPS = 2


def read_csv_keeping_text(raw: bytes, text_columns: Iterable[str]) -> pd.DataFrame:
    """`raw` as a DataFrame in which `text_columns` hold the text in the file.

    A column is matched by its header after strip().lower(), the normalisation every
    caller applies. Those columns are read as str with no missing-value spellings:
    "007" stays "007", "NA" stays "NA", and a blank cell is "". Every other column is
    read with pandas' default missing values, as it always was.
    """
    wanted = {c.strip().lower() for c in text_columns}
    header = pd.read_csv(io.BytesIO(raw), nrows=0).columns
    text = [c for c in header if str(c).strip().lower() in wanted]
    missing = sorted(PANDAS_DEFAULT_NA)
    return pd.read_csv(io.BytesIO(raw), dtype={c: str for c in text},
                       keep_default_na=False,
                       na_values={c: missing for c in header if c not in text})


def text_cell(value) -> str:
    """A cell of a column read by read_csv_keeping_text, stripped; "" when the column is
    absent. No spelling means blank: "NA" and "None" are ids like any other."""
    return "" if value is None else str(value).strip()


def _close(x: float, y: float, ulps: int = _PANDAS_FLOAT_ULPS) -> bool:
    return (math.isfinite(x) and math.isfinite(y)
            and abs(x - y) <= ulps * math.ulp(max(abs(x), abs(y))))


def _as_pandas_integer(text: str) -> str:
    """How str() prints the integer pandas reads from `text`: "+007" -> "7",
    "-007" -> "-7", "-0" -> "0". Spelled out, not int(), which refuses 4,300+ digits."""
    digits = text.lstrip("+-").lstrip("0") or "0"
    return f"-{digits}" if text.startswith("-") and digits != "0" else digits


def could_be_misread(stored: str, given: str) -> bool:
    """True when an upload that let pandas type its identifier columns could have stored
    the id `given` as the different string `stored`:

      * "default" for a spelling read as missing ("NA", "None", "null", "nan", ...);
      * the integer pandas read from it: "7" for "007" or "+7";
      * the float pandas read from it, as str() prints one: "1001.0" for "1001",
        "8.7168712e+17" for an 18-digit EAN, "1000.0" for "1e3".
    Never the other way round: pandas adds no leading zero, so a stored "007" is not a
    misreading of "7", and a stored "7.50" (not how a float prints) is text as given.
    """
    if stored == given:
        return False
    if stored == DEFAULT_METER:
        return given in PANDAS_DEFAULT_NA or given.lower() in _BLANK_TO_THE_HOURLY_UPLOAD
    if not _NUMBER.fullmatch(given):
        return False
    if _INTEGER.fullmatch(given) and stored == _as_pandas_integer(given):
        return True
    return (_NUMBER.fullmatch(stored) is not None and stored == repr(float(stored))
            and _close(float(stored), float(given)))


def misreadings_among(ids: Iterable[str]) -> set:
    """{(stored, given)} for every two of `ids` where `stored` could be an earlier
    upload's rewrite of `given`. Only pairs that can qualify are compared — the default
    meter with every id, and numbers within pandas' rounding of each other — so the
    cost does not grow with the square of the meters."""
    ids = set(ids)
    pairs = set()
    if DEFAULT_METER in ids:
        pairs |= {(DEFAULT_METER, g) for g in ids if could_be_misread(DEFAULT_METER, g)}
    numbers = sorted((float(i), i) for i in ids if _NUMBER.fullmatch(i))
    for n, (x, a) in enumerate(numbers):
        for y, b in numbers[n + 1:]:
            # Twice the rule's tolerance: a tolerance in units in the last place halves
            # across a power of two, and the window must not close before a pair the
            # rule accepts.
            if y != x and not _close(x, y, 2 * _PANDAS_FLOAT_ULPS):
                break
            pairs |= {(s, g) for s, g in ((a, b), (b, a)) if could_be_misread(s, g)}
    return pairs

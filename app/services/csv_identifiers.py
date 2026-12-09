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
`read_csv_keeping_text` reads the named columns as the text in the file — dtype str, no
spelling read as missing — and every other column exactly as pandas always has, so a
blank kWh is still missing and a number still parses as one. A genuinely blank
identifier cell reads as "", which each caller maps as it always has.

WHAT AN EARLIER UPLOAD MAY HAVE STORED
A row written before this cannot be re-read: the file is gone, and so is which upload
wrote which id. `could_be_misread` says whether one id could be pandas' rewrite of
another, so the hourly matcher can withhold an hour two such ids both hold rather than
sum them. Nothing here rewrites a stored id: "007" and "7" may be two real meters.
"""
import io
import math
import re
from bisect import bisect_left, bisect_right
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

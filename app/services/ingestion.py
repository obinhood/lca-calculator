from typing import Tuple

import pandas as pd

from .csv_identifiers import read_csv_keeping_text

CANON_COLUMNS = [
    "date","category","subcategory","description","quantity","unit","geo","source_file"
]

# The CONSUMPTION WINDOW a row covers, when the file declares one: a bill dated 5 Jan
# that covers December. calc prorates a period-scoped run by it, screening checks it for
# overlaps, and it is in the activity fingerprint. Optional, and only these names — no
# other spelling is documented anywhere in this repo, so none is guessed at.
COVERAGE_COLUMNS = ["coverage_start", "coverage_end"]


class CoverageWindowRefused(ValueError):
    """Rows whose consumption window cannot be stored as written.

    The upload stores a file in one transaction and never drops a row, so a row whose
    window it cannot read refuses the file: stored without its window, the row would be
    attributed wholly by `date`, to what may be the wrong reporting period.
    `refusals` holds one {"row", "coverage_start", "coverage_end", "reason"} per row,
    `row` counted from 0 as check_records counts it.
    """

    def __init__(self, refusals):
        self.refusals = refusals
        shown = "; ".join(f"row {r['row']}: {r['reason']}" for r in refusals[:10])
        more = f"; and {len(refusals) - 10} more" if len(refusals) > 10 else ""
        super().__init__(
            f"{len(refusals)} row(s) give a coverage window that cannot be stored as "
            f"written, so nothing in this file was stored (rows are counted from 0, the "
            f"first row under the header): {shown}{more}. A window needs both "
            f"coverage_start and coverage_end, each YYYY-MM-DD or day-first DD/MM/YYYY, "
            f"with the end on or after the start — or neither.")


# The columns a factor is matched on, read as the text in the file (csv_identifiers).
# Inferred, a geography "NA" (Namibia) was read as missing and stored as the default,
# GB; a NAICS code beside a blank cell became "111110.0"; SIC "01" became "1". The
# headers are matched before the mapping below renames country/region to geo.
IDENTIFIER_COLUMNS = {"category", "subcategory", "geo", "country", "region"}

def parse_csv(file_bytes: bytes, filename: str) -> pd.DataFrame:
    df = read_csv_keeping_text(file_bytes, IDENTIFIER_COLUMNS)
    # Normalise headers
    df.columns = [c.strip().lower() for c in df.columns]
    # Minimal mapping heuristics
    mapping = {
        "amount":"quantity",
        "qty":"quantity",
        "country":"geo",
        "region":"geo",
    }
    df = df.rename(columns={k:v for k,v in mapping.items() if k in df.columns})

    for col in CANON_COLUMNS + COVERAGE_COLUMNS:
        if col not in df.columns:
            df[col] = None

    # Normalise string columns: missing cells become "" — never the string "nan",
    # which would defeat exact factor matching downstream. The identifier columns hold
    # the file's text (a blank is "", and "NA" is Namibia); description and unit are
    # read with pandas' default missing values and keep the old handling.
    for col in ("category", "subcategory", "description", "unit", "geo"):
        df[col] = df[col].fillna("").astype(str).str.strip()
    for col in ("description", "unit"):
        df.loc[df[col].str.lower() == "nan", col] = ""

    # Ensure types
    df["quantity"] = pd.to_numeric(df["quantity"], errors="coerce")
    # Normalise dates to zero-padded ISO (YYYY-MM-DD) with a FIXED per-row policy:
    # ISO formats first, then day-first (DD/MM/YYYY, documented UK/EU convention).
    # Never column-wide inference (pd.to_datetime on the whole column can parse the
    # SAME string month-first or day-first depending on sibling rows — a silent
    # date swap). Unparseable/missing -> "" (never the string "nan").
    df["date"] = df["date"].map(_normalise_date)
    # The window's two dates are read with that same per-row policy, and "" is no
    # window. A row whose window cannot be stored as written refuses the file, naming
    # every such row: it is never read as a row without one.
    windows, refusals = [], []
    for i, start, end in zip(df.index, df["coverage_start"], df["coverage_end"]):
        try:
            windows.append(coverage_window(start, end))
        except ValueError as exc:
            refusals.append({"row": int(i), "coverage_start": _text(start),
                             "coverage_end": _text(end), "reason": str(exc)})
    if refusals:
        raise CoverageWindowRefused(refusals)
    df["coverage_start"] = [s for s, _ in windows]
    df["coverage_end"] = [e for _, e in windows]
    df["source_file"] = filename
    return df[CANON_COLUMNS + COVERAGE_COLUMNS]


_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y")


def _text(value) -> str:
    """A cell as stripped text, "" for a blank one (None, pandas' NaN, "nan", "nat",
    "none")."""
    s = str(value).strip() if value is not None else ""
    return "" if s.lower() in ("nan", "nat", "none") else s


def _normalise_date(value) -> str:
    """One row, one deterministic answer: ISO first, then day-first; else ''."""
    from datetime import datetime
    s = _text(value)
    if not s:
        return ""
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def coverage_window(start, end) -> Tuple[str, str]:
    """One row's consumption window as (start, end) ISO dates, or ("", "") for none.

    The rules POST /activities/coverage_window applies. Both cells blank is no window:
    the row is attributed by `date`, as it always was. Otherwise both must be dates —
    read by _normalise_date, the policy `date` is read with, and then by calc's own
    reader, which is what reads them back — with the end on or after the start.
    ValueError says why not. A window is never guessed, and never dropped.
    """
    from .calc import _parse_iso_date
    cells = {"coverage_start": _text(start), "coverage_end": _text(end)}
    dates = {k: _parse_iso_date(_normalise_date(v)) for k, v in cells.items()}
    given = [k for k, v in cells.items() if v]
    reasons = [f"{k} {cells[k]!r} is not a date" for k in given if dates[k] is None]
    if len(given) == 1:
        reasons.append(f"only {given[0]} is given: a window needs both dates, or neither")
    elif given and not reasons and dates["coverage_end"] < dates["coverage_start"]:
        reasons.append(f"coverage_end {dates['coverage_end']} precedes "
                       f"coverage_start {dates['coverage_start']}")
    if reasons:
        raise ValueError("; ".join(reasons))
    return tuple("" if d is None else d.isoformat() for d in dates.values())

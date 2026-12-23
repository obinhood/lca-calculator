"""Ingestion QA: flag problems loudly, never silently drop or guess.

Earlier versions dropped non-positive rows and guessed missing units from the
category (gas billed in kWh vs m3 makes that a silent order-of-magnitude bet).
Now every row is KEPT and surfaced as an issue; the fail-closed calc engine
routes bad quantities/units into visible data/unit-error buckets instead.
"""
from typing import List, Tuple
import numpy as np
import pandas as pd


def check_records(df: pd.DataFrame) -> Tuple[pd.DataFrame, List[str]]:
    issues = []

    def _rows(mask):
        r = df[mask].index.tolist()
        return f"{r[:10]}{'...' if len(r) > 10 else ''}"

    # pandas reads "inf", "Infinity", "+inf" (any case, either sign) as infinity: no
    # measured amount, and stored as one it made every later read of the tenant's
    # activities answer 500 (JSON has no infinity). Reported once, as non-finite, and
    # returned with no quantity — the masks below are all taken before that, so the row
    # is neither a "negative" -inf nor a quantity the file left blank.
    quantity = pd.to_numeric(df["quantity"], errors="coerce")
    non_finite = quantity.notna() & ~np.isfinite(quantity)
    if non_finite.any():
        issues.append(f"Non-finite quantities in rows: {_rows(non_finite)} "
                      f"(kept; excluded from totals as data errors, and stored with no "
                      f"quantity: infinity is not an amount)")

    negative = df["quantity"].notna() & (df["quantity"] < 0) & ~non_finite
    if negative.any():
        issues.append(f"Negative quantities in rows: {_rows(negative)} "
                      f"(kept; excluded from totals as data errors)")

    zero = df["quantity"].notna() & (df["quantity"] == 0)
    if zero.any():
        issues.append(f"Zero quantities in rows: {_rows(zero)} "
                      f"(kept; computed as zero emissions and counted as mapped — "
                      f"verify these are real zero-consumption records)")

    missing_qty = df["quantity"].isna()
    if missing_qty.any():
        issues.append(f"Missing quantities in rows: {_rows(missing_qty)} "
                      f"(kept; excluded from totals as data errors)")

    missing_date = df["date"].isna() | (df["date"].astype(str).str.strip() == "")
    # A consumption window (parse_csv stores both dates or neither) places and prices a
    # row that has no date, so only a row with neither is excluded.
    windowed = (df["coverage_start"].astype(str).str.strip() != "") \
        if "coverage_start" in df else pd.Series(False, index=df.index)
    if (missing_date & ~windowed).any():
        issues.append(f"Missing/unparseable dates in rows: {_rows(missing_date & ~windowed)} "
                      f"(kept; excluded from period-scoped runs as data errors)")
    if (missing_date & windowed).any():
        issues.append(f"Missing/unparseable dates in rows: {_rows(missing_date & windowed)} "
                      f"(kept; placed and priced by their consumption window)")

    missing_unit = df["unit"].isna() | (df["unit"].astype(str).str.strip() == "")
    if missing_unit.any():
        issues.append(f"Missing units in rows: {_rows(missing_unit)} "
                      f"(kept; units are never guessed — these rows will fail "
                      f"unit conversion until corrected)")

    dup = df.duplicated(subset=["date", "category", "subcategory", "quantity", "unit",
                                "geo", "description"],
                        keep=False) & df["quantity"].notna()
    if dup.any():
        issues.append(f"Possible duplicate rows (same date/category/subcategory/"
                      f"quantity/unit): {_rows(dup)} (kept; review before reporting)")

    if non_finite.any():
        df = df.copy()
        df.loc[non_finite, "quantity"] = np.nan
    return df, issues

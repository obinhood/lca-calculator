"""A stored number JSON cannot carry is read back as null, with the reason.

The response encoder refuses an infinity or a NaN (Starlette's JSONResponse is
allow_nan=False), so ONE such value stored in a row made every page of its list and the
whole tenant export a 500: `uncertainty_pct=inf` on one removal record took GET /removals
and GET /organisations/export down for the organisation. POST validation now refuses those
values (services/register_numbers.py), but rows stored before it may hold them, and on
PostgreSQL a NaN is kept as written (SQLite stores it as NULL).

Each such value is withheld as null, never invented as 0 or clamped, and its column is
named with the value it holds, which stays in the database unchanged.
"""
import math
from typing import Dict, Tuple


def reason(value: float) -> str:
    return (f"stored as {value!r}, which is not a number JSON can carry, so it is served "
            f"as null; the stored value is unchanged")


def finite_row(row: dict) -> Tuple[dict, Dict[str, str]]:
    """(the row with each non-finite float as None, {column: why it is None})."""
    out, withheld = {}, {}
    for name, value in row.items():
        if isinstance(value, float) and not math.isfinite(value):
            out[name], withheld[name] = None, reason(value)
        else:
            out[name] = value
    return out, withheld


def listed(row: dict) -> dict:
    """A row as a list endpoint serves it: `null_reasons` names each value withheld."""
    out, withheld = finite_row(row)
    if withheld:
        out["null_reasons"] = withheld
    return out


def exported_note(table: str, row_id, withheld: Dict[str, str]) -> str:
    """The export keeps its rows column for column, so it says in its notes instead."""
    return (f"{table} id {row_id}: " + "; ".join(f"{name} {why}"
                                                for name, why in sorted(withheld.items())))

"""Stored figures that are no finite number, in a tenant export.

A double column holds infinity (SQLite and PostgreSQL both store it), and a PACT footprint
or factor imported before such figures were refused holds one (services/pact_schema.py).
JSON has no number for it (RFC 8259), so encoding the export raised and
GET /organisations/export answered 500: the tenant's whole portability answer was lost
to one figure. Each such figure is exported as null, and a note names it with what was
stored, so nothing is dropped silently. The footprint routes do the same per footprint
(pact_store.footprint_view).
"""
import math
from typing import Optional


def null_non_finite(table: str, rows: list) -> list:
    """Set each non-finite float of `rows` (dicts, changed in place) to None. Returns one
    line per row changed: the table, the row's id, and each column with what it held."""
    lines = []
    for row in rows:
        held = {k: v for k, v in row.items() if isinstance(v, float) and not math.isfinite(v)}
        for k in held:
            row[k] = None
        if held:
            lines.append(f"{table} id {row.get('id')}: "
                         + ", ".join(f"{k} ({v})" for k, v in held.items()))
    return lines


def note(lines: list) -> Optional[str]:
    """The export's note for the lines `null_non_finite` returned, or None when none."""
    if not lines:
        return None
    return ("These stored figures are no finite number, and JSON has no number for them "
            "(RFC 8259), so each is exported as null: " + "; ".join(lines) + ". They were "
            "stored before imports that make such a figure were refused.")

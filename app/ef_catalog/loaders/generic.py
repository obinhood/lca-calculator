"""Generic normalised-CSV adapter.

The robust path: transform any source into a CSV whose columns are FactorRow
fields, then load it. Required columns: category, unit, value. Optional:
subcategory, geography, year, gwp_set, kg_co2, kg_ch4, kg_n2o, kg_co2_biogenic,
ch4_origin, method_type, lca_boundary, base_year, price_basis.

``kg_co2_biogenic`` is the biogenic CO2 (kg per activity unit) a run reports SEPARATELY
from the scopes; it is never part of ``value``. Leave it empty for a biomass fuel only if
the figure is unknown: the run's biogenic pool is then NOT DETERMINED, never 0.

A COLUMN THIS ADAPTER DOES NOT READ IS REFUSED (ValueError, nothing parsed), as are a
column named twice, a figure under a column with no name and a figure beyond the last
column of the header. Each used to be dropped without a word, so a misspelt or unsupported
column lost its figures while the load reported success.

PER-GAS MASSES FOR ANY OTHER GAS use a ``gas:<identity>`` column, where the
identity is one services/gwp.py knows — a pure species or a refrigerant blend:

    category,subcategory,unit,value,gwp_set,gas:SF6
    switchgear,SF6 leakage,kg,24300,AR6,1.0

    category,subcategory,unit,value,gwp_set,gas:R-410A
    refrigerant,chiller top-up,kg,2255.5,AR6,1.0

That is the operator-facing route to the HFCs, PFCs, SF6 and NF3 that complete the
Kyoto basket. The cell holds kg of ACTUAL GAS per activity unit, never a CO2e
figure: the GWP set is applied at calculation time, which is what makes a
refrigerant or switchgear line move between AR5 and AR6 instead of being frozen at
whichever vintage it was imported under. An EMPTY cell means the source published
nothing for that gas and no row is stored; an explicit 0 means published-and-zero
and IS stored, because the two are not the same claim.
"""
import csv
import io
from typing import Dict, List

from ...services.number_text import plain_float, plain_int
from .base import FactorRow

# Column prefix declaring a per-gas mass for a gas without a dedicated column.
_GAS_COL_PREFIX = "gas:"


def _f(v):
    return plain_float(v) if v not in (None, "") else None


def _i(v):
    return plain_int(v) if v not in (None, "") else 0


def _gas_masses(r: dict) -> Dict[str, float]:
    """``gas:<identity>`` cells for one row, as an identity -> kg map.

    Unparseable and unknown-gas cells are left in place rather than dropped here;
    ``load_factors`` validates and REJECTS the whole row, so a typo in a gas name
    fails loudly at load time instead of silently contributing nothing to a total.
    """
    out: Dict[str, float] = {}
    for col, val in r.items():
        if not col or not col.strip().lower().startswith(_GAS_COL_PREFIX):
            continue
        gas = col.strip()[len(_GAS_COL_PREFIX):].strip()
        if not gas or val in (None, ""):
            continue
        try:
            out[gas] = plain_float(val)
        except (TypeError, ValueError):
            out[gas] = float("nan")   # rejected by load_factors' fail-closed check
    return out


# Every column this adapter reads, besides the ``gas:<identity>`` family.
_COLUMNS = ("category", "subcategory", "unit", "value", "geography", "year", "gwp_set",
            "kg_co2", "kg_ch4", "kg_n2o", "kg_co2_biogenic", "ch4_origin", "method_type",
            "lca_boundary", "base_year", "price_basis")
_REQUIRED = ("category", "unit", "value")


def _read_as(name: str):
    """The field a header name is read into: the column itself, or ("gas", identity) for a
    per-gas column (whose prefix _gas_masses matches in any case); None if never read."""
    if name.lower().startswith(_GAS_COL_PREFIX):
        gas = name[len(_GAS_COL_PREFIX):].strip()
        return ("gas", gas) if gas else None
    return name if name in _COLUMNS else None


def _check_header(names: List[str]) -> None:
    """Refuse a header naming a column this adapter would not read, or one field twice."""
    named = [n for n in names if n]
    unknown = [n for n in named if _read_as(n) is None]
    if unknown:
        raise ValueError(
            f"unknown column(s) {unknown}: the generic loader reads only {list(_COLUMNS)} "
            f"and {_GAS_COL_PREFIX}<identity>, and refuses any other column rather than "
            f"dropping its figures")
    fields = [_read_as(n) for n in named]
    twice = sorted({n for n in named if fields.count(_read_as(n)) > 1})
    if twice:
        raise ValueError(f"column(s) {twice} appear more than once: only one of each "
                         f"would be read")
    missing = [n for n in _REQUIRED if n not in named]
    if missing:
        raise ValueError(f"missing required column(s) {missing}")


def _cells(names: List[str], cells: List[str], line: int) -> dict:
    """One data row as {column: cell}, refusing a figure no column names."""
    for i, cell in enumerate(cells):
        if cell.strip() and (i >= len(names) or not names[i]):
            where = ("beyond the last column of the header" if i >= len(names)
                     else f"under column {i + 1}, which has no name")
            raise ValueError(f"line {line}: the figure {cell.strip()!r} sits {where}")
    return {n: (cells[i] if i < len(cells) else None) for i, n in enumerate(names) if n}


def parse_generic_csv(data: bytes) -> List[FactorRow]:
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig")))
    names = [(n or "").strip() for n in next(reader, [])]
    if not any(names):
        return []
    _check_header(names)
    rows = []
    for cells in reader:
        if not cells:
            continue                      # a blank line, as csv.DictReader skips it
        r = _cells(names, cells, reader.line_num)
        rows.append(FactorRow(
            category=(r.get("category") or "").strip(),
            subcategory=(r.get("subcategory") or "").strip(),
            unit=(r.get("unit") or "").strip(),
            value=plain_float(r["value"]),
            geography=(r.get("geography") or "Global").strip(),
            year=_i(r.get("year")),
            gwp_set=(r.get("gwp_set") or "AR6").strip(),
            kg_co2=_f(r.get("kg_co2")), kg_ch4=_f(r.get("kg_ch4")), kg_n2o=_f(r.get("kg_n2o")),
            kg_co2_biogenic=_f(r.get("kg_co2_biogenic")),
            # These three are TOKENS compared downstream (ch4_origin routes the GWP
            # variant; lca_boundary is matched against the Table 5.4 acceptance vocabulary;
            # price_basis selects the EEIO basis), so they are stripped here — a CSV cell
            # holding only whitespace is an ABSENT value, not a token that matches nothing.
            ch4_origin=((r.get("ch4_origin") or "").strip() or None),
            method_type=(r.get("method_type") or "average_data").strip(),
            lca_boundary=((r.get("lca_boundary") or "").strip() or None),
            base_year=(_i(r.get("base_year")) or None) if r.get("base_year") else None,
            price_basis=((r.get("price_basis") or "").strip() or None),
            gas_masses=_gas_masses(r),
        ))
    return rows

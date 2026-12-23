"""No hourly figure too large for a double is published as a number, and none is a 500.

Stored kWh and rates are each finite, but they add and multiply: two meters' 1.5e308
kWh in one hour sum to inf, two certificates of 1e308 kWh overflow math.fsum, and 10
kWh at 1e308 kg/kWh is 1e309 kg. Every later report answered 500, from fsum's
OverflowError or from an inf JSON cannot carry, and the 500 hid every other figure the
tenant needed (audit H8). The writers refuse a value that is not finite; whatever
ceiling they set on its size, rows stored before it stay stored, and this module is
the last line for them.

A total too large for a double is unknown, not 0 and not the largest double: `publish`
replaces every non-finite number in the payload with None and says which, and why, in
`figures_not_finite`, which every report carries (empty when nothing overflowed). Sums
use `fsum`, which never raises, and a share whose whole is not finite is NaN, so it is
nulled too rather than read as 0%.

The null is also explained where it stands. A block's own reasons describe coverage and
pricing, and while those were met they read None beside a total nulled for its size,
which says nothing was withheld. So each block that loses a figure lists it under
`not_finite`, and a `withheld_reason` beside it that read None now gives the reason.
"""
import math
from fractions import Fraction
from typing import Iterable

_LISTED = 50
_REASON = (
    " too large for a double-precision number (beyond about 1.8e308, in kWh or kg "
    "CO2e): stored rows add or multiply past that limit. Each is null rather than a "
    "number, because any number published in its place would understate or overstate "
    "it, and so is every figure computed from one. Each block holding one lists it "
    "under `not_finite`, and each hour row holding one is listed here in `hours`. "
    "Where it is load: upload that hour of each meter again with its correct value "
    "(POST /hourly/loads replaces a stored meter-hour), or delete a row by its id "
    "(DELETE /hourly/loads/{id}); every stored row, with its id, meter and hour, is in "
    "GET /organisations/export under data.hourly_loads. For a certificate or a grid "
    "rate there is no correction route: report it.")
_WITHHELD = ("Withheld: too large for a double-precision number, beyond about 1.8e308 "
             "(see figures_not_finite).")


def fsum(values: Iterable[float]) -> float:
    """math.fsum, except that it returns inf (or NaN) instead of raising.

    fsum raises when a partial sum overflows, even if later terms would bring the total
    back into range, so the exact sum is settled with fractions before calling it inf.
    """
    values = list(values)
    try:
        return math.fsum(values)
    except (OverflowError, ValueError):
        pass
    if any(math.isnan(v) for v in values) or (math.inf in values and -math.inf in values):
        return math.nan
    if math.inf in values or -math.inf in values:
        return math.inf if math.inf in values else -math.inf
    exact = sum(map(Fraction, values), Fraction(0))
    try:
        return float(exact)
    except OverflowError:
        return math.inf if exact > 0 else -math.inf


def said(kwh: float) -> str:
    """A kWh figure as prose states it: never "inf"."""
    return (str(round(kwh, 6)) if math.isfinite(kwh)
            else "a quantity too large to represent (see figures_not_finite)")


def publish(payload: dict) -> dict:
    """The payload with every non-finite number replaced by None, and an account of it.

    `figures_not_finite`: `count` and `figures` (the first _LISTED paths) outside the
    hour rows; `hour_rows`, how many hour rows hold one, and `hours`, the first _LISTED
    of them (hour, grid region and the figures nulled), since a report asked for
    without its hour rows has no other way to say which hour; and `reason`, None when
    none. Each block that loses a figure lists it under `not_finite`, and a
    `withheld_reason` in it that read None gives the reason.
    """
    paths, rows, hours = [], 0, []

    def clean(node, path, found):
        if isinstance(node, float) and not math.isfinite(node):
            found.append(path)
            return None
        if isinstance(node, dict):
            out, lost = {}, []
            for k, v in node.items():
                out[k] = clean(v, f"{path}.{k}" if path else k, found)
                if isinstance(v, float) and out[k] is None:
                    lost.append(k)
            if lost:
                out["not_finite"] = lost
                if "withheld_reason" in out and out["withheld_reason"] is None:
                    out["withheld_reason"] = _WITHHELD
            return out
        if isinstance(node, list):
            return [clean(v, f"{path}[{i}]", found) for i, v in enumerate(node)]
        return node

    out = {}
    for key, value in payload.items():
        if key == "hours" and isinstance(value, list):
            cleaned = []
            for row in value:
                found = []
                cleaned.append(clean(row, key, found))
                if found:
                    rows += 1
                    if len(hours) < _LISTED and isinstance(row, dict):
                        hours.append({"hour": row.get("hour"),
                                      "grid_region": row.get("grid_region"),
                                      "figures": [f[len(key) + 1:] for f in found]})
            out[key] = cleaned
        else:
            out[key] = clean(value, key, paths)
    what = " and ".join(([f"{len(paths)} figure(s) of this report"] if paths else [])
                        + ([f"figures in {rows} hour row(s)"] if rows else []))
    out["figures_not_finite"] = {
        "count": len(paths),
        "figures": paths[:_LISTED],
        "hour_rows": rows,
        "hours": hours,
        "reason": what[:1].upper() + what[1:] + " are" + _REASON if what else None,
    }
    return out

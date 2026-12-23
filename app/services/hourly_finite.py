"""No hourly figure too large for a double is published as a number, and none is a 500.

Stored kWh and rates are each finite, but they add and multiply: two meters' 1.5e308
kWh in one hour sum to inf, two certificates of 1e308 kWh overflow math.fsum, and 10
kWh at 1e308 kg/kWh is 1e309 kg. Every later report answered 500, from fsum's
OverflowError or from an inf JSON cannot carry, and the 500 hid every other figure the
tenant needed (audit H8). The writers bound what they accept; this module is the last
line for rows already stored.

A total too large for a double is unknown, not 0 and not the largest double: `publish`
replaces every non-finite number in the payload with None and says which, and why, in
`figures_not_finite`, which every report carries (empty when nothing overflowed). Sums
use `fsum`, which never raises, and a share whose whole is not finite is NaN, so it is
nulled too rather than read as 0%.
"""
import math
from fractions import Fraction
from typing import Iterable

_LISTED = 50
_REASON = (
    " too large for a double-precision number (beyond about 1.8e308, in kWh or kg "
    "CO2e): stored rows add or multiply past that limit. Each is null rather than a "
    "number, because any number published in its place would understate or overstate "
    "it, and so is every figure computed from one. A load row can be deleted (DELETE "
    "/hourly/loads/{id}) and uploaded again with its correct value; for a certificate "
    "or a grid rate, report it.")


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
    hour rows, `hour_rows` the hour rows holding one, and `reason`, None when none.
    """
    paths, rows = [], 0

    def clean(node, path, found):
        if isinstance(node, float) and not math.isfinite(node):
            found.append(path)
            return None
        if isinstance(node, dict):
            return {k: clean(v, f"{path}.{k}" if path else k, found)
                    for k, v in node.items()}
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
                rows += bool(found)
            out[key] = cleaned
        else:
            out[key] = clean(value, key, paths)
    what = " and ".join(([f"{len(paths)} figure(s) of this report"] if paths else [])
                        + ([f"figures in {rows} hour row(s)"] if rows else []))
    out["figures_not_finite"] = {
        "count": len(paths),
        "figures": paths[:_LISTED],
        "hour_rows": rows,
        "reason": what[:1].upper() + what[1:] + " are" + _REASON if what else None,
    }
    return out

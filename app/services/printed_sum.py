"""When parts printed beside a total do not add up to it, the text says why.

A plain-text report rounds every figure on its own, which is the honest way to print a
figure: Scope 1/2/3 of 10.00408, 10.0045 and 10.00405 kg print as 10.00 each beside a
total of 30.01, the unrounded sum rounded once. Re-rounding the parts until they add up
(largest remainder) would print one of them as a figure it is not. So every line keeps
its own rounding and the block gets one line naming what the printed lines sum to.

That line blames rounding only when it is rounding: the unrounded parts must reproduce
the total by the same rule the worked calculations use (reports/derivation._reconcile).
Lines that do not add up even unrounded say that instead.
"""
from decimal import Decimal
from typing import Iterable, List, Optional


def sum_note(total: Optional[float], parts: Iterable[float], *, dp: int = 2,
             unit: str = "kgCO2e") -> List[str]:
    """[] when the parts as printed sum to the total as printed; else one indented line."""
    from ..reports.derivation import _reconcile
    parts = [p or 0.0 for p in parts]
    if total is None or not parts:
        return []
    shown_total = Decimal(f"{total:.{dp}f}")
    shown_sum = sum((Decimal(f"{p:.{dp}f}") for p in parts), Decimal(0))
    if shown_sum == shown_total:
        return []
    if _reconcile(sum(parts), total)[0]:
        return [f"  Rounding: each line is rounded to {dp} dp on its own, so these lines sum "
                f"to {shown_sum} {unit}; unrounded they sum to the total, {shown_total} {unit}."]
    return [f"  These lines sum to {sum(parts):.{dp}f} {unit}, which is NOT the total of "
            f"{shown_total} {unit}: the total no longer matches the lines behind it."]

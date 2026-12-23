"""The numbers POST /removals, /targets and /credits store: each one a statement can use.

They were stored as sent. `uncertainty_pct=inf` broke every read of the ledger (JSON
carries no infinity); a buffer of -300% and a durability of -1,000 years read as a ready
removals statement; a year of 10**20 overflowed the INTEGER column, a 500; a credit's
vintage could be the year 3000; and a removal's `as_of_date` of '20250615' or
'2025-W24-7' (both read as dates by Python 3.11) was stored raw, where the run compares
it as a string, so the removal fell out of its period and the statement read a false zero.

Free of HTTP, like the rest of services/: a refusal is `NumberRefused`, a 400 naming the
field, what was sent and the range it must be in.
"""
import math
import re
from datetime import date
from typing import Optional

# A percentage of the quantity: a share, never negative and never more than the whole.
PERCENT = (0.0, 100.0)
# A span of years. The upper bound is the widest value a PostgreSQL INTEGER column holds,
# so a value either engine cannot store is the same 400 on both, not a 500 on one.
YEARS_SPAN = (0, 2 ** 31 - 1)
# A thousand gigatonnes, some 27 years of the world's fossil CO2: no one holding or removal
# is larger, and the engine's kilogram figures (x 1,000) and their sums stay finite. A
# finite 1e306 t was stored, and the run over it, or a neutrality summing two, was a 500.
MAX_TCO2E = 1e12
# Calendar years: the range every other year this API takes is held to (the residual-mix
# year, POST /reference/residual_mix_rates). A vintage is no later than the year it is now.
FIRST_YEAR, LAST_YEAR = 1990, 2100

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")       # ASCII digits only, unlike \d


class NumberRefused(ValueError):
    """A value POST /removals, /targets or /credits refuses: 400 with this sentence."""


def quantity(name: str, value: float) -> None:
    if not math.isfinite(value) or not 0 < value <= MAX_TCO2E:
        raise NumberRefused(f"{name} must be a finite number > 0 and at most "
                            f"{MAX_TCO2E:,.0f} tCO2e, not {value!r}")


def percent(name: str, value: Optional[float]) -> None:
    if value is None:
        return
    lo, hi = PERCENT
    if not math.isfinite(value) or not lo <= value <= hi:
        raise NumberRefused(f"{name} must be a percentage from 0 to 100, not {value!r}")


def years_span(name: str, value: Optional[int]) -> None:
    if value is None:
        return
    lo, hi = YEARS_SPAN
    if not lo <= value <= hi:
        raise NumberRefused(f"{name} must be a whole number of years from {lo} to {hi:,}, "
                            f"not {value!r}")


def calendar_year(name: str, value: Optional[int], *, latest: int = LAST_YEAR) -> None:
    if value is None:
        return
    if not FIRST_YEAR <= value <= latest:
        raise NumberRefused(f"{name} must be a year from {FIRST_YEAR} to {latest}, "
                            f"not {value!r}")


def vintage(name: str, value: Optional[int], this_year: int) -> None:
    """A vintage is the year the tonne was issued or removed: not one still to come."""
    calendar_year(name, value, latest=this_year)


def iso_day(name: str, value: Optional[str]) -> Optional[str]:
    """One day written YYYY-MM-DD, returned as it is stored (surrounding whitespace
    dropped), or None when not given. Anything else is refused, never guessed: Python
    3.11 also reads '20250615', '2025-W24-7' and '2025-166' as dates, and a string
    comparison of those against a YYYY-MM-DD as-of is wrong."""
    if value is None:
        return None
    text = value.strip()
    try:
        if not _DAY.fullmatch(text):
            raise ValueError
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise NumberRefused(f"{name} must be one day written YYYY-MM-DD, not {value!r}")


def removal_numbers(*, uncertainty_pct, buffer_pct, expected_durability_years,
                    monitoring_period_years, vintage_year, this_year: int) -> None:
    percent("uncertainty_pct", uncertainty_pct)
    percent("buffer_pct", buffer_pct)
    years_span("expected_durability_years", expected_durability_years)
    years_span("monitoring_period_years", monitoring_period_years)
    vintage("vintage_year", vintage_year, this_year)


def target_years(*, base_year: int, target_year: int) -> None:
    calendar_year("base_year", base_year)
    calendar_year("target_year", target_year)

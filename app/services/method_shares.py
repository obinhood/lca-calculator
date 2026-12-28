"""The shares of a run's emissions by calculation method: one rule, and how it is said.

`primary_data_share_pct` and `spend_based_share_pct` divide by the emissions of every
line. A run whose lines total 0 kgCO2e (no activity records, or records of a zero
quantity) published both as 0.0, and five reports printed "primary-data share 0.0%": a
finding that none of the data is primary, over emissions there are none of. The Scope 3
statement has always published its own per-category share as null there.
"""
SHARES_NOT_MEASURED = ("the run's lines total 0 kgCO2e, so there are no emissions to take "
                       "a share of")


def method_shares(primary_kg: float, spend_kg: float, total_kg: float) -> dict:
    """Both shares as they are published. The reason is a key of null shares only, so the
    payload of every run with emissions is what it always was."""
    if not total_kg:
        return {"primary_data_share_pct": None, "spend_based_share_pct": None,
                "share_pct_reason": SHARES_NOT_MEASURED}
    return {"primary_data_share_pct": round(100.0 * primary_kg / total_kg, 2),
            "spend_based_share_pct": round(100.0 * spend_kg / total_kg, 2)}


def share_reason(method_split: dict) -> dict:
    """What qualifies the shares, for a payload that copies them alone: the reason of null
    ones, and the frozen spellings of a method they were not filed with."""
    return {k: method_split[k] for k in ("share_pct_reason", "method_types_reread")
            if k in method_split}


def primary_share_shown(method_split: dict) -> str:
    """The primary-data share in a sentence: the figure, or that there is none to state."""
    pct = method_split["primary_data_share_pct"]
    return "not measured (the run's lines total 0 kgCO2e)" if pct is None else f"{pct}%"

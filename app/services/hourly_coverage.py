"""Hour coverage for the hourly matcher: which meter-hours of a period have load data,
and why a period that lacks any cannot report a total.

EVERY METER, EVERY HOUR
A meter with any load row in the period is expected in every hour of it. Counting hours
alone read a period complete when one meter reported every hour and a second fell silent
for four: each hour had SOME load, so the total was published without the second
meter's four hours. An hour one meter reported still lacks every other meter's load.

AN EXPLICIT ZERO IS A STATEMENT; A MISSING ROW IS UNKNOWN
A meter that was off, or was commissioned or decommissioned during the period, is
completed by uploading 0 kWh rows for the hours it drew nothing. Both uploaders accept
them (the CSV upload refuses only a negative or non-finite kWh, Green Button only a
negative reading) and a 0 kWh row covers its hour like any other. Nothing here guesses
that a silent meter was off.

WHAT THIS CANNOT SEE WITHOUT A REGISTER
A meter with no load row in the period is invisible unless the organisation registers its
meters: then every registered meter active in the period is expected too, and one that
sent nothing is listed here with 0 hours (hourly_meter_register). With no register,
coverage is complete only over the meters the data names, and the report says
`meter_set: "not_verified"` wherever it states completeness.
"""
from typing import Optional

# The CFE, deliverability and certificates blocks and emissions.hours_with_load_data say
# in this field that their figures are computed over the load data that exists and
# nothing else. A certificate produced in an hour with no load scored is in none of them:
# it is counted in certificates.in_hours_with_no_scored_load (hourly_certificates).
COVERS = "hours_with_load_data"

_METERS_LISTED = 50
_RUNS_PER_METER = 10
_NAMED = 3


def runs_not_in(period_hours: list, covered: set) -> list:
    """The hours of `period_hours` (the period's hour keys, in order) NOT in `covered`,
    as runs of consecutive hours."""
    runs, run = [], None
    for key in period_hours:
        if key in covered:
            run = None
            continue
        if run is None:
            run = {"from": key, "to": key, "hours": 0}
            runs.append(run)
        run["to"] = key
        run["hours"] += 1
    return runs


def meter_coverage(period_hours: list, held: dict, ambiguous: dict) -> list:
    """One entry per meter with any load row in the period, short meters first.

    `held` is {(metering point, entity id): {hours of the period it holds a row in}}. An
    hour withheld as ambiguous is held but not present: it is not scored.
    """
    expected = len(period_hours)
    out = []
    for (point, entity), hours in held.items():
        withheld = len(hours & ambiguous.keys())
        present = len(hours) - withheld
        # Every held hour is in the period, so a meter holding as many hours as the
        # period has holds all of them.
        runs = [] if len(hours) >= expected else runs_not_in(period_hours, hours)
        out.append({
            "metering_point": point, "entity_id": entity,
            "hours_present": present, "hours_expected": expected,
            "hours_without_load_data": sum(r["hours"] for r in runs),
            "hours_withheld_as_ambiguous": withheld,
            "runs_without_load_data": runs[:_RUNS_PER_METER],
            "runs_without_load_data_count": len(runs),
            "complete": present >= expected,
        })
    out.sort(key=lambda m: (m["complete"], m["hours_present"] - m["hours_expected"],
                            m["metering_point"], m["entity_id"] is not None,
                            m["entity_id"] or 0))
    return out


def listed(meters: list) -> list:
    return meters[:_METERS_LISTED]


def _meter_name(m: dict) -> str:
    entity = "" if m["entity_id"] is None else f" (entity {m['entity_id']})"
    return f"meter {m['metering_point']!r}{entity}"


def _runs_text(runs: list, total_runs: Optional[int] = None) -> str:
    named = ", ".join(f"{r['from']} to {r['to']} ({r['hours']} h)" for r in runs[:_NAMED])
    total = len(runs) if total_runs is None else total_runs
    return named + (f", and {total - _NAMED} more run(s)" if total > _NAMED else "")


def coverage_warning(hours_with_load: int, expected_hours: int, ambiguous: dict,
                     unreadable: list, meters: list,
                     register_warning: Optional[str] = None) -> Optional[str]:
    """Why hour coverage is incomplete, then what the meter register found
    (`register_warning`: a registered meter that sent nothing, or load from a meter the
    register does not have for the period), or None. Unreadable rows are NAMED (meter,
    spelling, kWh): a count alone does not tell the reader which figure is missing."""
    parts = []
    if hours_with_load < expected_hours:
        parts.append(
            f"Load data covers {hours_with_load} of {expected_hours} hours. An unmetered "
            f"hour is MISSING, not a zero-load hour — scoring it as 'load 0, matched 0' "
            f"would count as perfectly matched and inflate the CFE score. This score "
            f"describes only the metered hours.")
        if ambiguous:
            parts.append(
                f"{len(ambiguous)} of the missing hours have load data that is withheld "
                f"as ambiguous (see ambiguous_load): a meter-hour stored more than once, "
                f"a row that does not start on a UTC hour, or an hour held under two "
                f"ids one of which may be a rewrite of the other ('007' and '7', '1001' "
                f"and '1001.0'). It is neither summed nor guessed. Two different meters "
                f"so named are withheld too: rename one to be counted.")
    # Meters short in hours that some other meter DID report: the hour count above
    # cannot see them, because each such hour has load.
    beyond = [m for m in meters
              if m["hours_without_load_data"] > expected_hours - hours_with_load
              - len(ambiguous)]
    if beyond:
        parts.append(
            f"{len(beyond)} of {len(meters)} meter(s) lack load data in hours another "
            f"meter reported (see meters): such an hour is missing that meter's load, "
            f"not complete. A meter that drew nothing in an hour is recorded with a "
            f"0 kWh row; a missing row is unknown.")
    if unreadable:
        named = "; ".join(f"meter {u['metering_point']!r} at {u['stored_as']!r} "
                          f"({u['kwh']} kWh)" for u in unreadable[:10])
        more = f"; and {len(unreadable) - 10} more" if len(unreadable) > 10 else ""
        parts.append(
            f"{len(unreadable)} stored load row(s) have an hour_start that cannot be "
            f"read, so the hour each belongs to is unknown and its kWh is in no hour of "
            f"any period: {named}{more} (see malformed_load). Coverage is incomplete "
            f"until each is corrected or deleted (DELETE /hourly/loads/{{id}}).")
    if register_warning:
        parts.append(register_warning)
    return " ".join(parts) or None


def coverage_reason(meters: list, expected_hours: int, ambiguous: dict,
                    unreadable: list, registered: bool = False,
                    register_reason: Optional[str] = None) -> str:
    """Why the period's emissions total is withheld for coverage, naming each meter's
    missing hours. Called only when coverage is incomplete, which is always a meter
    without a row in some hour, an hour withheld as ambiguous, or an unreadable row.
    `registered`: the organisation has a meter register, so a registered meter active in
    the period is expected too; `register_reason` names each that sent nothing."""
    parts = [register_reason] if register_reason else []
    gaps = [m for m in meters if m["hours_without_load_data"]]
    if gaps:
        named = "; ".join(
            f"{_meter_name(m)} has none in {m['hours_without_load_data']} of "
            f"{expected_hours} hours: {_runs_text(m['runs_without_load_data'], m['runs_without_load_data_count'])}"
            for m in gaps[:_NAMED])
        more = f"; and {len(gaps) - _NAMED} more meter(s)" if len(gaps) > _NAMED else ""
        also = (", and every registered meter active during it," if registered else "")
        parts.append(f"Every meter with load in the period{also} is expected in every "
                     f"hour of it, and {len(gaps)} of {len(meters)} meter(s) have hours "
                     f"with no load data: {named}{more}; see hour_coverage.meters.")
    if ambiguous:
        hours = sorted(ambiguous)
        more = f", and {len(hours) - _NAMED} more" if len(hours) > _NAMED else ""
        parts.append(f"{len(hours)} hour(s) have load that is withheld as ambiguous: "
                     f"{', '.join(hours[:_NAMED])}{more}; see hour_coverage.ambiguous_load.")
    if unreadable:
        named = "; ".join(f"meter {u['metering_point']!r} at {u['stored_as']!r} "
                          f"({u['kwh']} kWh)" for u in unreadable[:_NAMED])
        more = (f"; and {len(unreadable) - _NAMED} more"
                if len(unreadable) > _NAMED else "")
        parts.append(f"{len(unreadable)} stored load row(s) have an hour_start that "
                     f"cannot be read, so their kWh may belong to this period: "
                     f"{named}{more}; see hour_coverage.malformed_load.")
    return (
        "The hourly emissions total is withheld because hour coverage is incomplete. "
        + " ".join(parts) +
        " A missing hour is unknown consumption, not zero. Load and rates are never "
        "negative, so the load that is there sums to the period's emissions at most, "
        "and to less by whatever the missing meter-hours drew: published as the "
        "period's total, that sum could only understate it. A meter that was off, or "
        "was commissioned or decommissioned during the period, is completed by "
        "uploading explicit 0 kWh rows for those hours: an explicit zero is a "
        "statement, a missing row is unknown. emissions.hours_with_load_data is what "
        "the load that is there contributes and nothing more. The total is published "
        "once every meter has readable, unambiguous load data in every hour of the "
        "period and every hour is priced.")


def cfe_coverage_note(meter_hours: int, meters: int, expected_hours: int,
                      unreadable: list) -> str:
    unplaced = (f", and {len(unreadable)} stored load row(s) cannot be placed in any "
                f"hour" if unreadable else "")
    return (f"This score is over the load data that exists, not the period's score: "
            f"{meter_hours} of the {meters * expected_hours} meter-hours the period "
            f"needs ({meters} meter(s) x {expected_hours} hours) have load data"
            f"{unplaced} (see hour_coverage). The missing load could move it either "
            f"way, and which hours were uploaded decides which way: load uploaded only "
            f"for the hours its certificates cover scores 100% whatever the rest of "
            f"the period did.")

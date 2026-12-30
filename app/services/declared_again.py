"""What a row that is voided had declared on it, for the row uploaded in its place.

"Void each and upload the right one" was printed of any wrong row, and an upload writes what a
file says and no more: the day, the category, the amount, the market and the days covered. What
was declared on the old row since stays on the old one, which no run counts. A meter of a 40 %
venture put right as the text said became the organisation's own, 3,229.468 kg for 2,311.619;
one declared Scope 3, Category 8 came back in Scope 2, and its category had no line. Nothing
said so, and both runs were complete.

So wherever a text takes a row out and another in, it says what the old one has that the new
one will not: `DECLARED`, every declaration a run or a pack reads off an activity
(`attribution.ACTIVITY_RECORDS`), and a factor a person bound. Each with the value it has, and
only where it has one.
"""
from typing import Iterable, Optional
from urllib.parse import quote

from sqlalchemy.orm import object_session

from ..models import ReportingEntity

VOID = "POST /activities/{activity_id}/void, with a reason"
UPLOAD = "POST /activities/upload_csv"
BIND_ONE = "POST /mappings/{activity_id}/override?factor_id="
# Values one text gives, a call each, before it counts the rest.
_VALUES = 20
# A chain longer than this is read where it is listed.
_CHAIN_SHOWN = 400

#: A declaration on an activity: what it is called, the call that makes it, and the columns
#: the call's parameters are.
DECLARED = {
    "scope": ("scope", "/activities/scope", ("scope",)),
    "ghgp_category": ("Scope 3 category", "/activities/ghgp-categories", ("ghgp_category",)),
    "entity": ("entity", "/activities/entity", ("entity_id",)),
    "coverage_window": ("consumption window", "/activities/coverage_window",
                        ("coverage_start", "coverage_end")),
    "series_key": ("series", "/activities/series_key", ("series_key",)),
    "crosswalk_chain": ("classification chain", "/activities/crosswalk_chain", ()),
}


def declare(what: str, activity=None) -> str:
    """The call that declares `what`: with its values left open, or those `activity` has."""
    _, path, columns = DECLARED[what]
    values = ["" if activity is None else quote(str(getattr(activity, c)), safe="")
              for c in columns]
    call = f"POST {path}?" + "".join(f"{c}={v}&" for c, v in zip(columns, values)
                                     ) + "activity_ids="
    if what != "crosswalk_chain":
        return call
    hops = activity and activity.crosswalk_chain
    return call + (", the hops as a JSON body" if not hops else
                   f", with the JSON body {hops}" if len(hops) <= _CHAIN_SHOWN else
                   f", with the hops GET /activities lists for {activity.id} as a JSON body")


def is_declared(activity, what: str) -> bool:
    column = (DECLARED[what][2] or (what,))[0]
    return getattr(activity, column) is not None


def _of(activity, skip: Iterable) -> list:
    """[(what it is called, the call that states it of another row)]"""
    from .attribution import HUMAN_BOUND_STATUSES       # it reads the remedies at load
    if activity.entity_id is not None and object_session(activity).get(
            ReportingEntity, activity.entity_id) is None:
        skip = {*skip, "entity"}            # an older row can name one there is not (404)
    out = [(DECLARED[what][0], declare(what, activity)) for what in DECLARED
           if what not in skip and is_declared(activity, what)]
    if ("factor" not in skip and activity.factor_id is not None
            and activity.mapping_status in HUMAN_BOUND_STATUSES):
        out.append(("factor", f"{BIND_ONE}{activity.factor_id}"))
    return out


def declared_again(rows: Iterable, skip: Iterable = ()) -> Optional[str]:
    """What is to be declared on the rows uploaded in place of the activities `rows`, or None.
    `skip`: what the text says already, or what was wrong with the old one."""
    same = {}
    for a in rows:
        for said in _of(a, skip):
            same.setdefault(said, []).append(a.id)
    if not same:
        return None
    each = [f"the {word} of activit{'ies' if len(ids) > 1 else 'y'} "
            f"{', '.join(map(str, sorted(ids)))} ({call})" for (word, call), ids in same.items()]
    more = len(each) - _VALUES
    return ("declare again on each new row what was declared on the old one, which an upload "
            "does not copy: "
            + "; ".join(each[:_VALUES])
            + (f"; and {more} more, which GET /activities lists on the voided rows"
               if more > 0 else ""))


def void_and_upload(rows: Iterable, *, how: str = "", skip: Iterable = ()) -> str:
    """The correction of the wrong activities `rows`, whose ids the text has named. `how`: what
    the right one has that they lack."""
    again = declared_again(rows, skip)
    return (f"void each ({VOID}) and upload the right one{how} ({UPLOAD})"
            + (f", then {again}" if again else ""))

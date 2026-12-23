"""How the screening register finds a wrong-unit row, costs a finding, and re-opens one.

Split out of services/screening.py, which calls these. Each rule answers one finding of
the December 2026 audit (UNC-04 to UNC-07).

THE UNIT SIGNATURE, ROW BY ROW (UNC-04). The check compared only the smallest and the
largest quantity of a group, so a December keyed 1.05 (its MWh figure) among eleven kWh
months was missed: Feb / Dec is exactly 1000, but max / min was 1200 / 1.05 = 1143, 14%
off it. Now a group of three or more is read against its MEDIAN, the series' own level,
taken on the log scale because the constants are ratios: for an odd count the middle row,
for an even one the geometric mean of the middle two, and the finding names the two, so a
reader can recompute it. A row standing at least MIN_DIAGNOSTIC_RATIO from it is compared
with every sibling on the median's side of it, against every constant, and the best match
is filed: the two rows, with the far one named as the row probably in the wrong unit, since
it is the one off the series' level and the sibling is the evidence. That needs a level:
most of the group's rows within 3x of the median. Half a group keyed in one unit and half
in another has none (the median falls between the halves), and naming the farther row
blamed one half in one pair and the other half in the next, so there each pair names both
rows and blames neither. Rows within 3x of the median are never tested, so a seasonal
series (winter 1100, summer 290: 3.79x end to end, the US gallon<->litre constant) raises
no prompt, where comparing the extremes raised one. Two rows alone keep the pair rule, and
cannot say which of them is wrong, so that finding names both and blames neither. Its key
is unchanged, so a disposition still attaches; and where a row's defect fits several pairs,
one the register already holds is filed again, so a disposition stays attached when the
group grows or the rule changes which pair it would pick.

ONE DEFECT, ONE COST (UNC-06, UNC-07). The effect of a finding is the emissions at risk
on the rows it names. For most checks one row is wrong, so it is the largest of them.
For duplicate_row it is every copy but the smallest, sum - min: n copies of one invoice
overstate the run by n - 1 of them, and the run's own total moves by one copy per copy;
where the copies are costed differently (bound to different factors) which is the extra
one is not known, so the larger are taken, as the pair's larger row was before.
Every finding is still filed, but the ledger accumulates each defect once. A copy stands
for the first row of its group: a finding naming a copy names that row's defect again (an
overlap between a copy and a third bill is the first row's overlap with it), and one
naming two copies of a group is those same copies, already costed by the group. Then where
two findings name the same rows (a duplicated bill with a window is a duplicate_row and an
overlapping_coverage_window; one bill keyed twice, once in MWh, is an overlap and a unit
signature), the set counts once, at the larger effect.

A RE-DETECTED CORRECTION RE-OPENS (UNC-05). A finding marked corrected that a later
screen finds again was not corrected: the run still counts what it describes. It re-opens
like a returning superseded one, and the disposition it carried is kept in its history,
never discarded (ISAE 3410 para 69).
"""
import bisect
import json
import math
from collections import defaultdict
from typing import Optional

# Two log-distances from the median closer than this are a tie: neither row is blamed.
_TIE = 1e-9


# --- the unit signature -------------------------------------------------------------

def check_unit_signature(acts: list, held=frozenset()) -> list:
    """Every row of a group that a conversion constant ties to a sibling, as findings.

    `held` is the keys of findings the register holds live: a pair among them is chosen
    before any other pair that fits as well."""
    from .screening import _norm
    groups = defaultdict(list)
    for a in acts:
        q = a.quantity
        if q is None or not isinstance(q, (int, float)) or not math.isfinite(q) or q <= 0:
            continue
        # Deliberately excludes `date` from the signature: a unit error usually shows up
        # as one month recorded in the wrong unit alongside its siblings.
        groups[(a.entity_id, _norm(a.category), _norm(a.subcategory),
                _norm(a.geo), _norm(a.unit))].append(a)
    out = []
    for rows in groups.values():
        if len(rows) == 2:
            out.extend(_pair(rows))
        elif len(rows) > 2:
            out.extend(_group(rows, held))
    return out


def _constant(ratio: float):
    from .screening import UNIT_SIGNATURE_TOLERANCE, UNIT_SIGNATURES
    for const, label in UNIT_SIGNATURES.items():
        if abs(ratio - const) <= const * UNIT_SIGNATURE_TOLERANCE:
            return const, label
    return None


def _pair(rows: list) -> list:
    from .screening import MIN_DIAGNOSTIC_RATIO, UNIT_SIGNATURE_TOLERANCE
    lo, hi = sorted(rows, key=lambda r: (r.quantity, r.id))
    ratio = hi.quantity / lo.quantity
    match = _constant(ratio) if ratio >= MIN_DIAGNOSTIC_RATIO else None
    if match is None:
        # Ordinary operational variation, or a jump no constant explains.
        return []
    const, label = match
    threshold = (f"ratio >= {MIN_DIAGNOSTIC_RATIO} and "
                 f"|ratio - {const}| <= {UNIT_SIGNATURE_TOLERANCE:.0%} of {const}")
    return [_finding(lo, hi, None, ratio, const, label, threshold, "")]


def _median(qs: list) -> tuple:
    """(median, as the finding writes it) of sorted positive quantities, on the log scale:
    the middle one for an odd count, the geometric mean of the middle two for an even one,
    named with both, so the figure can be recomputed from the rows."""
    n = len(qs)
    if n % 2:
        return qs[n // 2], f"{qs[n // 2]:g}"
    a, b = qs[n // 2 - 1], qs[n // 2]
    m = math.sqrt(a * b)
    return m, f"{m:g}, with an even count the geometric mean of the middle two, {a:g} and {b:g}"


def _group(rows: list, held=frozenset()) -> list:
    from .screening import (MIN_DIAGNOSTIC_RATIO, UNIT_SIGNATURE_TOLERANCE, UNIT_SIGNATURES,
                            finding_key)
    tol = UNIT_SIGNATURE_TOLERANCE
    median, written = _median(sorted(r.quantity for r in rows))
    at = defaultdict(list)
    for r in sorted(rows, key=lambda r: r.id):
        at[r.quantity].append(r)                 # every row carrying each level
    levels = sorted(at)

    def far(q):
        return abs(math.log(q / median))

    def off(q):
        return max(q / median, median / q) >= MIN_DIAGNOSTIC_RATIO

    # The series has a level only when most of its rows stand within the diagnostic ratio
    # of the median; only then is the row off it the one in the wrong unit.
    level = 2 * sum(1 for r in rows if not off(r.quantity)) > len(rows)

    out, filed = [], set()
    for r in sorted(rows, key=lambda r: r.id):
        q = r.quantity
        if not off(q):
            continue
        best = None
        for const, label in UNIT_SIGNATURES.items():
            # The sibling sits a constant TOWARD the median: a row keyed in MWh among
            # kWh months is a thousand times below them.
            lo_q, hi_q = ((q * const * (1 - tol), q * const * (1 + tol)) if q < median
                          else (q / (const * (1 + tol)), q / (const * (1 - tol))))
            for lvl in levels[bisect.bisect_left(levels, lo_q):
                              bisect.bisect_right(levels, hi_q)]:
                ratio = max(q, lvl) / min(q, lvl)
                if abs(ratio - const) > const * tol:
                    continue
                for s in at[lvl]:
                    # A pair the register holds first: the same defect stays one finding,
                    # with its disposition, when another pair would fit as well.
                    known = bool(held) and \
                        finding_key("unit_signature", [r.id, s.id], f"{const}") in held
                    rank = (not known, abs(ratio - const) / const, far(lvl), s.id)
                    if best is None or rank < best[0]:
                        best = (rank, s, const, label, ratio)
        if best is None:
            continue
        _, s, const, label, ratio = best
        if far(q) < far(s.quantity) - _TIE:
            continue        # the sibling is the one off the series' level: its own turn
        culprit = r if level and far(q) > far(s.quantity) + _TIE else None
        ids = (min(r.id, s.id), max(r.id, s.id))
        if (ids, const) in filed:
            continue
        filed.add((ids, const))
        lo, hi = sorted((r, s), key=lambda x: (x.quantity, x.id))
        threshold = (f"a row standing >= {MIN_DIAGNOSTIC_RATIO}x from the median of its "
                     f"group, with |ratio to a sibling - {const}| <= {tol:.0%} of {const}")
        context = (f"; activity {r.id} ({q:g}) stands {max(q / median, median / q):.1f}x "
                   f"{'below' if q < median else 'above'} the median ({written}) of the "
                   f"{len(rows)} rows in its group")
        if not level:
            context += (", and no level holds most of them, so which of the two is in the "
                        "wrong unit cannot be told")
        out.append(_finding(lo, hi, culprit, ratio, const, label, threshold, context))
    return out


def _finding(lo, hi, culprit, ratio, const, label, threshold, context) -> dict:
    from .screening import HIGH_CONFIDENCE_RATIO, _mk
    confident = ratio >= HIGH_CONFIDENCE_RATIO
    a, b = sorted((lo.id, hi.id))
    head = f"ratio={ratio:.4f} is within tolerance of {const} ({label}){context}"
    if culprit is None:
        who, may = f"one of activities {a} and {b}", f"one of activities {a} and {b}"
        rather = f"rather than one being genuinely {ratio:.0f}x the other"
    else:
        other = hi if culprit is lo else lo
        who = may = f"activity {culprit.id}"
        rather = (f"rather than genuinely {ratio:.0f}x "
                  f"{'below' if culprit is lo else 'above'} activity {other.id}")
    observed = (f"{head} — {who} is probably recorded in the wrong unit {rather}"
                if confident else
                f"{head}, which MAY mean {may} is recorded in the wrong unit — but a "
                f"{ratio:.1f}x seasonal or operational swing explains it equally well. "
                f"Check the unit label; this is a prompt, not a diagnosis")
    return _mk("unit_signature", "high" if confident else "medium", [lo.id, hi.id],
               "rows sharing category, subcategory, unit and geography differ by an "
               "operational amount, not by a unit-conversion constant",
               threshold, observed, detail_key=f"{const}")


# --- what a finding costs ------------------------------------------------------------

def finding_effect(check_code: str, effects: list):
    """(effect_kg, unquantifiable) for a finding whose named rows put `effects` at risk.

    None in `effects` is a row whose effect could not be determined. A duplicate group
    with fewer than two known copies has no determinable overstatement: None, not 0.
    Where some rows are known and some not, the effect is what the known rows put at risk,
    a lower bound of the whole, and it is accumulated as one (screening.summary)."""
    known = [e for e in effects if e is not None]
    unquantifiable = len(known) < len(effects)
    if check_code == "duplicate_row":
        # n - 1 copies; which is the extra one is not known, so the largest n - 1.
        effect = sum(known) - min(known) if len(known) >= 2 else None
    else:
        effect = max(known) if known else None
    return effect, unquantifiable


def _rows_named(r) -> tuple:
    ids = json.loads(r.related_activity_ids) if r.related_activity_ids else None
    return tuple(sorted(ids)) if ids else ("finding", r.id)


def accumulated_effect(rows: list) -> float:
    """The accumulated misstatement of quantified findings, each defect once.

    A copy in a duplicate group stands for the group's first row, so the rows a finding
    names are read with each copy as that row: a finding naming a copy is the same defect
    as one naming the first row, and a finding naming two copies of one group is the
    group's own cost again. The group's finding keeps its rows, its cost (the copies but
    one) a defect of its own. Then every SET of rows counts once, at the largest effect
    any finding gives it."""
    first = {}
    for r in rows:
        if r.check_code == "duplicate_row":
            ids = _rows_named(r)
            for i in ids:
                first[i] = ids[0]
    per_set = {}
    for r in rows:
        ids = _rows_named(r)
        if r.check_code != "duplicate_row" and ids[0] != "finding":
            same = tuple(sorted({first.get(i, i) for i in ids}))
            if len(same) < len(ids):
                continue            # two copies of one group: the group's cost
            ids = same
        per_set[ids] = max(per_set.get(ids, 0.0), r.estimated_effect_kg)
    return sum(per_set.values())


def materiality_verdict(exceeds: bool, unquantifiable: int) -> Optional[bool]:
    """Whether the accumulated uncorrected misstatement exceeds materiality, from scr-v2.

    The accumulated figure counts the part of each effect that could be quantified, so
    where `unquantifiable` findings remain it is a lower bound. True once that bound
    `exceeds` materiality; while it does not, None, since what could not be quantified may
    carry it over: unknown is never a no. False only when every finding was quantified.
    The live ledger and the frozen statement (which stores None as False beside the count)
    both read it here."""
    if exceeds:
        return True
    return None if unquantifiable else False


# --- re-opening --------------------------------------------------------------------

REOPENED_BECAUSE = {
    "corrected": "the screen detected this defect again, so it was not corrected: the "
                 "figures still carry what it describes",
    "superseded": "the defect returned after it had gone from the activity data",
}


def reopen(row, now: str) -> None:
    """Re-open a finding a screen detected again, keeping the disposition it carried."""
    if row.disposition_reason_code is not None:
        history = (json.loads(row.disposition_history)
                   if row.disposition_history is not None else [])
        history.append({
            "status": row.status, "reason_code": row.disposition_reason_code,
            "note": row.disposition_note, "dispositioned_at": row.dispositioned_at,
            "by": row.disposition_actor, "by_user_id": row.disposition_actor_user_id,
            "cleared_at": now, "cleared_because": REOPENED_BECAUSE[row.status]})
        row.disposition_history = json.dumps(history)
    row.status = "open"
    row.disposition_reason_code = None
    row.disposition_note = None
    row.dispositioned_at = None
    # WHO disposed it goes with the disposition. Left behind, a re-opened finding would
    # name a decider for a judgement it no longer carries.
    row.disposition_actor = None
    row.disposition_actor_user_id = None


def history_view(row) -> Optional[list]:
    """NULL stays None: the finding predates the history, and what it cleared is unknown."""
    return json.loads(row.disposition_history) if row.disposition_history is not None \
        else None

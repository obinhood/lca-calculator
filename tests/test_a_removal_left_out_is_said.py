"""A removal a run will not count is named until it is put right, and never left out in silence.

Measured on 63d98ba8. Two removals of 2025, 5 t and 7 t, were recorded with days in 2026, and a
reversal of the first. The statement was refused, naming the three. With the 7 t recorded again
on its day in 2025, the text said "recompute the run" and no more: the new statement was ready
at 7,000 kg, and said nothing of the others.
"""
import re

import pytest

from tests.recompute_cases_util import (GRID, bind_the_grid, carry_over, figure, open_again,
                                        remove, said)
from tests.refusal_cases_util import (POWER, UNKNOWN, WHY, compute, names_only_routes, numbered,
                                       org)
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

NONE_COUNTED = "excluded every removal record"
LEFT_OUT = "dated after its last day"
STATED = ("removals_co2e_separate", "removals_reversed_co2e")


def stated(o, run):
    return tuple(figure(o, run, path) for path in STATED)


def reversal(o, of, tonnes, day, period=None):
    return remove(o, tonnes, day, period, record_kind="reversal", reverses_record_id=of)


def dated_late(live):  # noqa: F811
    o = org(live, POWER)
    five, seven = remove(o, 5, "2026-02-28"), remove(o, 7, "2026-03-28")
    return o, five, seven, reversal(o, five, 2, "2026-04-30")


def void_in_turn(o, text):
    """The records the text names, voided in the order it gives."""
    names_only_routes(text)
    order = re.search(r"in the order ([\d, ]+) \(", text)
    ids = [int(i) for i in order[1].split(", ")] if order else numbered(text, "oid removals")
    for rid in ids:
        o.ok(o.post(f"/removals/{rid}/void", {"reason": WHY}))
    return ids


def last_day(text):
    return re.search(r"POST /removals with reporting_period_id=\d+ and an as_of_date up to "
                     r"([\d-]+)\)", text)[1]


def test_each_of_them_is_named_until_it_is_put_right(live):  # noqa: F811
    """5 + 7 t gross and 2 t reversed, whichever is put right first."""
    o, five, seven, back = dated_late(live)
    run = o.run(o.p)
    text = said(o, run, "removals", NONE_COUNTED)
    assert set(numbered(text, "oid removals")) == {five, seven, back}
    o.ok(o.post(f"/removals/{seven}/void", {"reason": WHY}))
    remove(o, 7, "2025-06-30")

    text = said(o, run, "removals", NONE_COUNTED)
    assert set(void_in_turn(o, text)) == {five, back}
    assert last_day(text) == "2025-12-31"
    reversal(o, remove(o, 5, "2025-02-28"), 2, "2025-04-30")
    again = compute(o, text)
    assert said(o, again, "removals", NONE_COUNTED) is None
    assert said(o, again, "removals", LEFT_OUT) is None
    assert stated(o, again) == (12000, 2000)


def test_a_statement_that_leaves_one_out_says_which(live):  # noqa: F811
    """The 7 t alone put right and the run computed: 7,000 kg, and the 5 t and its reversal
    named beside it; put right as the warning says, 12,000 and 2,000."""
    o, five, seven, back = dated_late(live)
    o.ok(o.post(f"/removals/{seven}/void", {"reason": WHY}))
    remove(o, 7, "2025-06-30")
    run = o.run(o.p)
    assert stated(o, run) == (7000, 0)
    text = said(o, run, "removals", LEFT_OUT)
    assert text in o.report("removals", run_id=run)["warnings"]
    assert text.startswith(f"removal records {five}, {back} are of this reporting period")
    assert set(void_in_turn(o, text)) == {five, back}
    # Nothing is left to put right, and the statement is still the one that leaves them out.
    assert said(o, run, "removals", LEFT_OUT) is None
    reversal(o, remove(o, 5, "2025-02-28"), 2, "2025-04-30")
    again = compute(o, text)
    assert said(o, again, "removals", LEFT_OUT) is None
    assert stated(o, again) == (12000, 2000)


def test_the_warning_is_no_part_of_what_was_filed(live):  # noqa: F811
    """A run is filed over a record of a later day as it always was: the pack's stamp covers
    the removals gate, which does not have the warning."""
    o = org(live, POWER)
    remove(o, 7, "2025-06-30")
    run = o.run(o.p)

    def stamp():
        return o.ok(o.get("/assurance/evidence_pack", run_id=run))["pack"]["content_hash"]
    filed = stamp()
    late = remove(o, 5, "2026-02-28")
    assert (said(o, run, "removals", LEFT_OUT) or "").startswith(
        f"removal record {late} is of this")
    assert stamp() == filed


# --- over a filed year --------------------------------------------------------------------

def follow(o, text, *, opened=False):
    """The period the text says to open, unless it is; the carry; the computation: in the order
    the text has them. A step that records something in the new period comes after it."""
    if not opened:
        assert text.index("pen another reporting period") < text.index("/scope3/declarations")
        o.fresh = open_again(o, text)
    assert text.index("/removals/carry") < text.index("After that, compute")
    carry_over(o, text)
    return compute(o, text, reporting_period_id=o.fresh)


def test_the_removals_of_a_filed_year_go_with_its_partial_run(live):  # noqa: F811
    """10,000 kWh, 500 that no factor priced, and 3 t: the refusal of the run as PARTIAL said
    nothing of the removals, and the restated year had none."""
    o = org(live, POWER, UNKNOWN)
    remove(o, 3, "2025-06-30")
    run = o.run(o.p)
    o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    text = said(o, run, "removals", "run is PARTIAL")
    names_only_routes(text)
    bind_the_grid(o, text)
    again = follow(o, text)
    assert figure(o, again, "total_co2e") == pytest.approx(10500 * GRID["AR6"])
    assert stated(o, again) == (3000, 0)
    assert o.report("removals", run_id=again)["disclosure_ready"] is True


def test_one_recorded_again_leaves_the_others_to_be_carried(live):  # noqa: F811
    """5, 7, 9 and 3 t, 2 t of the first reversed: 24 t gross. The 5 t recorded again in the
    new period made the text say no more than "recompute", for 5 t."""
    o = org(live, POWER)
    five, *_ = [remove(o, t, day) for t, day in (
        (5, "2025-06-30"), (7, "2025-07-31"), (9, "2025-08-31"))]
    reversal(o, five, 2, "2025-09-30")
    run = o.run(o.p)
    assert stated(o, run) == (21000, 2000)
    remove(o, 3, "2025-10-31")
    o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    text = said(o, run, "removals", "removals ledger changed")
    o.fresh = open_again(o, text)
    remove(o, 5, "2025-06-30", o.fresh, stands_for_record_id=five)
    text = said(o, run, "removals", "removals ledger changed")
    again = follow(o, text, opened=True)
    assert stated(o, again) == (24000, 2000)
    assert said(o, again, "removals", "does not: no figure of run") is None

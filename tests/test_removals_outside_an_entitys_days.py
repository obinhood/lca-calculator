"""A removal counted for an entity on none of its days, and the calls that put it right.

An entity's removals are weighted by its share as its lines are, so a run that counted one
outside the entity's days is asked about like any other. Voiding it is one way out, and a
record that a live one reverses is not voided (409): the reversal goes first, wherever it is.
"""
import re

import pytest

from tests.refusal_cases_util import names_only_routes
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_entities_outside_a_period import EDITED, NO_DAY, WHY, Years


def removed(y, year=2025, entity="plant", **more):
    return y.o.ok(y.o.post("/removals", **{
        **dict(removal_category="technological", method="daccs", scope="1", quantity_tco2e=1.0,
               quantification_method="metered", monitoring_method="Metered at the well",
               expected_durability_years=1000, reporting_period_id=y.p[year]),
        **({"entity_id": y.plant} if entity else {}), **more}))["id"]


def test_a_removal_counted_outside_its_entitys_days_counts_as_counted(live):  # noqa: F811
    """1 t held at 40% is 400 kg. Corrected to 90% the run still stood, ready, at 400."""
    y = Years(live, approach="equity_share", equity_share_pct=40, effective_to="2024-12-31")
    o = y.o
    removal = removed(y)
    run = y.run(2025)
    (text,) = y.says(run, NO_DAY)
    names_only_routes(text)
    assert "1 removal record(s)" in text
    assert f"removals {removal}: POST /removals/{{removal_id}}/void" in text

    def refuses(report):
        return [b for b in o.report(report, run_id=run)["blockers"] if NO_DAY in b]
    assert refuses("removals") and refuses("issb_s2")
    y.correct(equity_share_pct=90)
    assert y.says(run, EDITED)
    o.ok(o.post(f"/removals/{removal}/void", {"reason": WHY}))
    assert "/void" not in y.says(run, NO_DAY)[0]                # done: only the run is left
    again = y.run(2025)
    assert not y.says(again, NO_DAY)


@pytest.mark.parametrize("where", [dict(), dict(year=2026), dict(entity=None)])
def test_the_reversal_of_a_removal_is_voided_first_wherever_it_is(live, where):  # noqa: F811
    """In a later period, or another entity's, it was not named, and the void it stood in the
    way of answered 409."""
    y = Years(live, effective_to="2024-12-31")
    o, removal = y.o, removed(y)
    reversal = removed(y, record_kind="reversal", reverses_record_id=removal, **where)
    run = y.run(2025)
    (text,) = y.says(run, NO_DAY)
    names_only_routes(text)
    order = [int(i) for i in re.search(r"in the order ([\d, ]+)", text)[1].split(", ")]
    assert order == [reversal, removal], text
    assert ("not counted of theirs in this run" in text) == bool(where), text
    assert o.post(f"/removals/{removal}/void", {"reason": WHY}).status_code == 409
    for i in order:
        o.ok(o.post(f"/removals/{i}/void", {"reason": WHY}))
    assert "/void" not in y.says(run, NO_DAY)[0]
    assert not y.says(y.run(2025), NO_DAY)


def test_entities_past_the_ones_named_are_said_to_be_left(live):  # noqa: F811
    """Twenty were named of any number, and nothing said there were others."""
    y = Years(live)
    for n in range(21):
        removed(y, entity_id=y.declare(f"Site {n}", effective_to="2024-12-31"), entity=None)
    (text,) = y.says(y.run(2025), NO_DAY)
    assert len(re.findall(r"POST /entities/\d+/correct", text)) == 20
    assert "/correct; and 1 more, named here once these are done with effective_from" in text, text

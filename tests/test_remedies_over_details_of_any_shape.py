"""The calls the evidence pack prints are read off the lines a run froze, and a line can hold
anything under a key: an older engine's shape, or a row put in by hand.

Measured with `"pricing_date": "2025-06-01"` on one line: GET /assurance/evidence_pack
answered 500 (AttributeError: 'str' object has no attribute 'get') where 59c95f48 answered
200, since what closes the pack's gaps is now read off every line for every pack. A value of
another type is as if it were absent; what else on the line shows a declaration still counts.
"""
import json

import pytest

from app.models import EmissionLineItem
from tests.refusal_cases_util import FACTS, POWER, WASTE, edit, org
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

SHAPES = ("2025-06-01", ["a", 1], 7.5, None)
# Keys the run's summary, which the pack is built on, cannot read in every shape: it answered
# 500 over them on 59c95f48 as well, and none is read for a remedy.
THE_SUMMARY_S = {
    "activity_category", "data_quality", "factor_id", "ghgp_category", "ghgp_category_source",
    "crosswalk",
    "instruments_skipped_gwp_vintage", "instruments_skipped_market", "kwh_contractual_rank0",
    "kwh_grid_fallback", "kwh_market_unverified", "kwh_residual_mix", "method_basis",
    "method_type"}


@pytest.fixture
def declared(live):  # noqa: F811
    """A run over lines with a scope, an entity and a window declared, none by a person."""
    o = org(live, POWER, WASTE)
    site = o.ok(o.post("/entities", name="Site", accounting_category="subsidiary", **FACTS))
    rows = {a["category"]: a["id"] for a in o.ok(o.get("/activities"))["items"]}
    power = str(rows["electricity"])
    o.ok(o.post("/activities/scope", scope=2, activity_ids=power))
    o.ok(o.post("/activities/entity", entity_id=site["id"], activity_ids=power))
    o.ok(o.post("/activities/coverage_window", coverage_start="2025-02-01",
                coverage_end="2025-02-28", activity_ids=power))
    o.power, o.live = power, live
    return o, o.run(o.p)


def lines_of(o, run):
    with o.live.Session() as db:
        return {i: json.loads(d) for i, d in db.query(
            EmissionLineItem.id, EmissionLineItem.details).filter_by(run_id=run)}


def stored(o, details):
    """`details` as every line's own, whatever they now hold."""
    edit(o.live, lambda db: [db.query(EmissionLineItem).filter_by(id=i).update(
        {"details": json.dumps(d)}) for i, d in details.items()])


def to_declare_again(o, run):
    """What the pack says a person is to declare again, by the words of its call."""
    r = o.get("/assurance/evidence_pack", run_id=run)
    assert r.status_code == 200, r.text[:300]
    said = " ".join(x["remedy"] for x in r.json()["current_state"]["remedies"]
                    if x["section"] == "evidence_gaps")
    return {what for what in ("scope", "entity", "consumption window")
            if f"declare again the {what} of activities {o.power} (" in said}


def test_a_value_of_another_type_takes_no_pack_down(declared):
    o, run = declared
    was = lines_of(o, run)
    keys = {k for d in was.values() for k in d}
    assert {"consolidation", "pricing_date", "declared_by", "scope_source"} < keys
    assert THE_SUMMARY_S - {"crosswalk"} < keys
    down = []
    for key in sorted(keys - THE_SUMMARY_S):
        for value in SHAPES:
            stored(o, {i: {**d, key: value} for i, d in was.items() if key in d})
            if o.get("/assurance/evidence_pack", run_id=run).status_code != 200:
                down.append((key, value))
        stored(o, was)
    assert down == []


def test_what_else_the_line_shows_still_counts(declared):
    """Its decider lost, a declaration the line shows counts as nobody's; the line's word for
    it lost, the frozen decider says it was made."""
    o, run = declared
    was = lines_of(o, run)
    every = {"scope", "entity", "consumption window"}
    assert to_declare_again(o, run) == every
    for value in SHAPES:
        for keys, left in ((("declared_by",), every),
                           (("consolidation", "pricing_date", "scope_source"), every),
                           (("declared_by", "consolidation"), every - {"entity"}),
                           (("declared_by", "pricing_date"), every - {"consumption window"})):
            stored(o, {i: {**d, **dict.fromkeys(keys, value)} for i, d in was.items()})
            assert to_declare_again(o, run) == left, (keys, value)

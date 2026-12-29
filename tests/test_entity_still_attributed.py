"""What is still in the way of withdrawing an entity can be asked without withdrawing it.

POST /entities/{id}/withdraw refuses (409) while a live activity, removal or hourly meter is
attributed to the entity, and was the only call that said which. Asked again once the last
of them was dealt with, it did not answer: it withdrew the entity, for good. The app, which
deals with them one at a time, had nothing to ask between two of them. GET
/entities/{id}/history now says it too, by the same rule.
"""
import re

import pytest

from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)
from tests.test_activity_void_races import live  # noqa: F401  (fixture)
from tests.test_entity_correction import declared, stored
from tests.test_entity_withdrawal import REMOVAL, refused, withdraw

NOTHING = {"activities": 0, "removals": 0, "removal_records": [], "meters": 0,
           "meter_records": []}


def held(o, entity_id):
    return o.ok(o.get(f"/entities/{entity_id}/history"))["still_attributed"]


def recorded(o, entity_id=None, **more):
    whose = {} if entity_id is None else {"entity_id": entity_id}
    return o.ok(o.post("/removals", **{**REMOVAL, **whose, **more}))["id"]


def test_it_says_what_the_withdrawal_is_refused_over_until_nothing_is(live):  # noqa: F811
    o = live.org("Held")
    jv, other = declared(o), declared(o, name="Other")
    assert held(o, jv) == NOTHING
    o.upload([("2025-02-15", "electricity", "", "HQ", 100 + i, "kWh", "GB") for i in range(3)])
    o.ok(o.post("/activities/entity", entity_id=jv))
    removal = recorded(o, jv)
    # The reversal is the other entity's, and is to be voided first all the same.
    back = recorded(o, other, record_kind="reversal", reverses_record_id=removal,
                    quantity_tco2e=4, as_of_date="2025-06-30")
    meter = o.ok(o.post("/hourly/meters", {"label": "Roof"}, metering_point="P-1",
                        entity_id=jv, active_from="2025-01-01"))["id"]
    recorded(o, other, quantity_tco2e=99)
    o.ok(o.post("/hourly/meters", metering_point="P-1", entity_id=other))

    was = stored(live)
    now = held(o, jv)
    said, context = refused(withdraw(o, jv))
    assert {k: now[k] for k in ("activities", "removals", "meters")} == \
        {k: context[k] for k in ("activities", "removals", "meters")} == \
        {"activities": 3, "removals": 1, "meters": 1}
    order = [r["id"] for r in now["removal_records"]]
    assert order == [back, removal]
    assert order == [int(i) for i in re.search(r"in the order ([\d, ]+) \(", said)[1].split(",")]
    assert now["removal_records"][0] == {
        "id": back, "entity_id": other, "record_kind": "reversal", "reverses_record_id": removal,
        "removal_category": "technological", "method": "dac", "quantity_tco2e": 4.0,
        "as_of_date": "2025-06-30"}
    assert now["meter_records"] == [{
        "id": meter, "metering_point": "P-1", "entity_id": jv, "label": "Roof",
        "active_from": "2025-01-01", "active_to": None}]
    assert held(o, jv) == now and stored(live) == was            # asking changes nothing

    # One at a time, asked again after each, and the entity still there at the end of it.
    first, _, last = o.ok(o.get("/activities", entity_id=jv))["items"]
    o.ok(o.post(f"/activities/{first['id']}/void", {"reason": "typed twice"}))
    assert held(o, jv)["activities"] == 2
    o.ok(o.post("/activities/entity", activity_ids=str(last["id"]), entity_id=other))
    assert held(o, jv)["activities"] == 1
    o.ok(o.post("/activities/entity", from_entity_id=jv, to_organisation=True))
    for i, left in ((back, [removal]), (removal, [])):
        o.ok(o.post(f"/removals/{i}/void", {"reason": "entered twice"}))
        assert [r["id"] for r in held(o, jv)["removal_records"]] == left
    o.ok(o.post(f"/hourly/meters/{meter}/correct", {"entity_id": None, "reason": "the site's"}))
    assert held(o, jv) == NOTHING
    assert o.ok(o.get(f"/entities/{jv}/history"))["entity"]["withdrawn_at"] is None
    o.ok(withdraw(o, jv))
    assert held(o, jv) == NOTHING


def test_it_lists_the_first_fifty_and_counts_them_all(api):  # noqa: F811
    o = api.org("Many")
    jv = declared(o)
    ids = [recorded(o, jv, quantity_tco2e=1 + i) for i in range(52)]
    back = recorded(o, record_kind="reversal", reverses_record_id=ids[-1])
    now = held(o, jv)
    # The one that must go first is among those listed, though what it reverses is not.
    assert now["removals"] == 52
    assert [r["id"] for r in now["removal_records"]] == [back] + ids[:49]


def test_a_figure_json_cannot_carry_is_null_with_its_reason(api):  # noqa: F811
    """A quantity stored before the register refused one that is not finite."""
    from sqlalchemy import text
    o = api.org("Infinite")
    jv = declared(o)
    removal = recorded(o, jv)
    with api.Session() as db:
        db.execute(text("UPDATE removal_records SET quantity_tco2e = 9e999 WHERE id = :i"),
                   {"i": removal})
        db.commit()
    [r] = held(o, jv)["removal_records"]
    assert r["quantity_tco2e"] is None and "inf" in r["null_reasons"]["quantity_tco2e"], r


@pytest.mark.parametrize("who", ["another organisation", "an id of nobody's"])
def test_what_an_entity_holds_is_its_own_organisations_to_read(api, who):  # noqa: F811
    a, b = api.org("A"), api.org("B")
    jv = declared(a)
    r = b.get(f"/entities/{jv}/history") if who == "another organisation" else \
        a.get(f"/entities/{jv + 99}/history")
    assert r.status_code == 404 and "still_attributed" not in r.text

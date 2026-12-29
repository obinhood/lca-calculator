"""A remedy names the rows its refusal is about, all of them, while they still need it.

Measured on 8b767070, with waste at 0.48 kg/kg. 1,000 kg declared Category 12, then 70 kg
uploaded after: the refusal counted one line and said to give category 'waste' one. Sent as
printed with 5, it wrote both rows (updated: 2), so Category 12 went from 480 kg to 0 and
Category 5 read 513.6 kg, where 33.6 kg is right, and nothing refused any more. Over a Scope 2
and a Scope 3 row of electricity the same call put a Scope 3 category on the Scope 2 one, and
the next run was refused for that row, which no route could put back.

Each test reads the call out of the refusal and sends it as printed, on both databases.
"""
import re

import pytest

from app.models import CalculationRun
from app.reports.sbti_v2 import _scope3_by_category
from app.services.sbti_v2 import _unplaced_reason
from tests.refusal_cases_util import (POWER, WASTE, WHY, compute, names_only_routes, org,
                                       refusal)
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

NO_CATEGORY = "carry no GHGP category"
CATEGORIES = "/activities/ghgp-categories"


def activities(o):
    return {a["id"]: a for a in o.ok(o.get("/activities", limit=500))["items"]}


def by_description(o):
    return {a["description"]: a for a in activities(o).values()}


def sent(o, text, path, **filled):
    """The call to `path` as `text` prints it, its blanks `filled` in."""
    query = re.search(re.escape(f"POST {path}?") + r"([^\s;)]*)", text)[1]
    params = dict(p.split("=") for p in query.split("&"))
    assert set(filled) == {k for k, v in params.items() if not v}, text
    return o.ok(o.post(path, **{**params, **filled}))


def scope3_kg(o, run):
    cats = o.report("scope3_inventory", run_id=run)["scope3"]["categories"]
    return {c: v["co2e_kg"] for c, v in cats.items() if v["co2e_kg"]}


# --- a category is given to the lines that have none --------------------------------------

def test_a_category_goes_to_the_line_without_one_alone(live):  # noqa: F811
    """1,000 kg x 0.48 = 480 kg stays in Category 12; the 70 kg is 33.6 kg of Category 5."""
    o = org(live, POWER, WASTE)
    o.ok(o.post(CATEGORIES, category="waste", ghgp_category=12))
    o.upload([("2025-04-15", "waste", "landfill_msw", "Office", 70, "kg", "GB")], "late.csv")
    run = o.run(o.p)
    text = refusal(o, run, NO_CATEGORY)
    assert "{'ambiguous_unassigned': 1}" in text
    names_only_routes(text)
    assert sent(o, text, CATEGORIES, ghgp_category=5)["updated"] == 1
    assert by_description(o)["Skip"]["ghgp_category"] == 12
    again = compute(o, text)
    assert refusal(o, again, NO_CATEGORY) is None
    assert scope3_kg(o, again) == {"5": pytest.approx(33.6), "12": pytest.approx(480)}


def test_a_scope_2_line_of_the_same_activity_is_not_given_one(live):  # noqa: F811
    o = org(live, POWER, ("2025-04-15", "electricity", "", "Leased", 500, "kWh", "GB"))
    leased = by_description(o)["Leased"]["id"]
    o.ok(o.post("/activities/scope", scope=3, activity_ids=leased))
    run = o.run(o.p)
    text = refusal(o, run, NO_CATEGORY)
    assert sent(o, text, CATEGORIES, ghgp_category=8)["updated"] == 1
    now = by_description(o)
    assert (now["HQ"]["ghgp_category"], now["Leased"]["ghgp_category"]) == (None, 8)
    assert refusal(o, compute(o, text), NO_CATEGORY) is None


def test_a_line_moved_out_of_scope_3_since_is_not_given_one(live):  # noqa: F811
    """A category on a line now in Scope 1 is a contradiction no route takes back."""
    o = org(live, POWER, WASTE)
    run = o.run(o.p)
    skip = by_description(o)["Skip"]["id"]
    o.ok(o.post("/activities/scope", scope=1, activity_ids=skip))
    text = refusal(o, run, NO_CATEGORY)
    assert CATEGORIES not in text, text
    assert refusal(o, compute(o, text), NO_CATEGORY) is None


def test_lines_of_two_activities_are_two_calls(live):  # noqa: F811
    """One call holds one category, and a skip of waste is not a car journey."""
    o = org(live, POWER, WASTE, (
        "2025-04-15", "car", "average", "Trips", 100, "km", "GB"))
    run = o.run(o.p)
    rows, text = by_description(o), refusal(o, run, NO_CATEGORY)
    calls = re.findall(r"POST (/activities/ghgp-categories\?\S*) for '(\w+)'", text)
    assert calls == [(f"{CATEGORIES}?ghgp_category=&activity_ids={rows[d]['id']}", c)
                     for d, c in (("Trips", "car"), ("Skip", "waste"))], text


def test_the_sbti_refusal_over_the_same_lines_sends_its_reader_to_their_ids(live):  # noqa: F811
    o = org(live, POWER, WASTE)
    run = o.run(o.p)
    with live.Session() as db:
        said = _unplaced_reason(_scope3_by_category(db, db.get(CalculationRun, run))[1])
    names_only_routes(said)
    assert "activity_ids=" in said and "GET /reports/scope3_inventory" in said
    (named,) = [b for b in o.report("scope3_inventory", run_id=run)["blockers"]
                if NO_CATEGORY in b]
    assert f"activity_ids={by_description(o)['Skip']['id']}" in named


# --- the route takes ids as the other declarations do -------------------------------------

def test_the_route_takes_ids_alone_or_with_a_category(live):  # noqa: F811
    o, other = org(live, POWER, WASTE), live.org("Other")
    other.upload([WASTE])
    foreign = by_description(other)["Skip"]["id"]
    hq, skip = (by_description(o)[d]["id"] for d in ("HQ", "Skip"))

    def give(**params):
        r = o.post(CATEGORIES, ghgp_category=5, **params)
        return r.status_code, r.json()
    said = {"ghgp_category": 5, "declared_by": "org_key", "note": "Recompute the run to apply."}
    assert give(activity_ids=f"{skip},{skip}") == (200, {
        "updated": 1, "category": None, "activity_ids": [skip], **said})
    assert give(activity_ids=skip, category="waste") == (200, {
        "updated": 1, "category": "waste", "activity_ids": [skip], **said})
    assert give(category="waste") == (200, {
        "updated": 1, "category": "waste", "activity_ids": None, **said})
    assert by_description(o)["Skip"]["ghgp_category_actor"] == "org_key"

    was = activities(o), activities(other)
    voided = by_description(o)["HQ"]["id"]
    for status, params in ((400, {}), (400, {"subcategory": "landfill_msw"}),
                           (400, {"activity_ids": ""}), (400, {"activity_ids": "1_0"}),
                           (400, {"activity_ids": f"{hq},{skip}", "category": "waste"}),
                           (400, {"activity_ids": skip, "subcategory": "other"}),
                           (404, {"activity_ids": f"{skip},{foreign}"}),
                           (404, {"activity_ids": 10 ** 9})):
        assert give(**params)[0] == status, params
        assert (activities(o), activities(other)) == was, params
    o.ok(o.post(f"/activities/{voided}/void", {"reason": WHY}))
    assert give(activity_ids=voided)[0] == 409

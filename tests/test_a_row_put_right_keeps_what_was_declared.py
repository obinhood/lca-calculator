"""A text that takes a wrong row out and the right one in says what must be declared again.

Measured on 63d98ba8. 9,000 kWh of a venture held at 40 %, uploaded in furlongs, were voided and
uploaded in kWh as the text said, and the new row was the organisation's own: 19,000 kWh at
0.169972 kg, 3,229.468, where 10,000 + 9,000 x 40 % is 2,311.619. One declared Scope 3, Category
8 came back in Scope 2, and its category had no line. Neither was said.

Each test sends the calls as printed, to the row uploaded in place of the one they name.
"""
import json

import pytest

from app.models import ActivityRecord, EmissionFactor
from app.services import declared_again as rule
from app.services.attribution import ACTIVITY_RECORDS
from tests.recompute_cases_util import (GRID, INTEGRITY, declared_again, figure, over, said)
from tests.recompute_scope2_cases_util import MARKET, MIX, SCOPE_2, mix
from tests.refusal_cases_util import (FACTS, ODD, POWER, WHY, compute, edit, names_only_routes,
                                       numbered, org, refusal)
from tests.report_gates_util import EQUITY, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)
from tests.test_remedies_name_what_is_left import NO_CATEGORY, activities, scope3_kg

G = GRID["AR6"]
HOPS = [{"from_scheme": "local:COA", "from_code": "6100", "to_scheme": "UNSPSC",
         "table_version": "fy25"}]


def venture(o):
    """An entity the organisation holds 40 % of, consolidated by equity share."""
    o.consolidate("equity_share", EQUITY)
    return o.ok(o.post("/entities", name="JV", accounting_category="associate", **FACTS))["id"]


def row_of(o, description):
    return next(a for a in activities(o).values() if a["description"] == description)


def put_right(o, text, *rows, before="or activities"):
    """The rows the text names voided and `rows` uploaded: {the old activity: the new one}."""
    assert "POST /activities/{activity_id}/void" in text and "/activities/upload_csv" in text
    ids, there = numbered(text, before), set(activities(o))
    for aid in ids:
        o.ok(o.post(f"/activities/{aid}/void", {"reason": WHY}))
    o.upload(list(rows), name="put_right.csv")
    new = sorted(set(activities(o)) - there)
    assert len(new) == len(ids) == len(rows)
    return dict(zip(ids, new))


# --- each thing a declaration says of a row ----------------------------------------------

def of_the_venture(api, o, row):
    o.ok(o.post("/activities/entity", entity_id=venture(o), activity_ids=row))


def of_category_8(api, o, row):
    o.ok(o.post("/activities/scope", scope=3, activity_ids=row))
    o.ok(o.post("/activities/ghgp-categories", ghgp_category=8, activity_ids=row))


def of_two_months(api, o, row):
    o.ok(o.post("/activities/coverage_window", coverage_start="2024-12-01",
                coverage_end="2025-01-31", activity_ids=row))


def on_a_factor_of_our_own(api, o, row):
    """0.5 kg/kWh, of CO2 alone, bound by a person: an upload is matched to the grid's again."""
    api.load_factors("category,subcategory,unit,value,kg_co2,geography,year\n"
                     "site power,annex,kWh,0.5,0.5,GB,2025\n")
    with api.Session() as db:
        factor = db.query(EmissionFactor.id).filter_by(source="TEST_LOADER").one()[0]
    o.ok(o.post(f"/mappings/{row}/override", factor_id=factor))


def on_a_meter(api, o, row):
    o.ok(o.post("/activities/series_key", series_key="meter & sub/7", activity_ids=row))


def of_a_chain(api, o, row):
    o.ok(o.post("/activities/crosswalk_chain", HOPS, activity_ids=row))


DECLARED = {  # how many calls, and what of the 9,000 kWh the run counts, in kg
    "an entity": (of_the_venture, 1, 0.4 * 9000 * G),
    "a scope and a category": (of_category_8, 2, 9000 * G),
    # 31 of its 62 days are of 2025.
    "a consumption window": (of_two_months, 1, 9000 / 2 * G),
    "a factor bound by hand": (on_a_factor_of_our_own, 1, 9000 * 0.5),
    "a series": (on_a_meter, 1, 9000 * G),
    "a classification chain": (of_a_chain, 1, 9000 * G),
}
COLUMNS = ("scope", "ghgp_category", "entity_id", "coverage_start", "coverage_end", "series_key",
           "crosswalk_chain")


@pytest.mark.parametrize("case", DECLARED)
def test_what_was_declared_on_the_old_row_is_declared_on_the_new_one(live, case):  # noqa: F811
    """10,000 kWh of the organisation's own, 1,699.72 kg, and the 9,000 in the wrong unit."""
    declare, calls, theirs = DECLARED[case]
    o = org(live, POWER, ODD)
    wrong = row_of(o, "Annex")["id"]
    declare(live, o, wrong)
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=wrong).update(
        {"unit": "furlong"}))
    run = o.run(o.p)
    text = said(o, run, "removals", "run is PARTIAL")
    names_only_routes(text)
    new = put_right(o, text, ODD)
    assert list(new) == [wrong]
    assert declared_again(o, text, new) == calls, text

    old, now = (activities(o)[i] for i in (wrong, new[wrong]))
    assert {c: now[c] for c in COLUMNS} == {c: old[c] for c in COLUMNS}
    again = compute(o, text)
    assert figure(o, again, "total_co2e") == pytest.approx(10000 * G + theirs)
    if case == "a scope and a category":
        assert figure(o, again, "scope2.location_based") == pytest.approx(10000 * G)
        assert scope3_kg(o, again) == {"8": pytest.approx(theirs)}


def test_nothing_is_asked_for_that_was_not_declared(live):  # noqa: F811
    """A factor the resolver bound is matched to the new row as it was to the old one."""
    o = org(live, POWER, ODD)
    edit(live, lambda db: db.query(ActivityRecord).filter_by(
        organisation_id=o.id, description="Annex").update({"unit": "furlong"}))
    text = said(o, o.run(o.p), "removals", "run is PARTIAL")
    assert "/activities/upload_csv" in text and "declare again" not in text, text


def test_the_rule_knows_every_declaration_a_pack_attributes():
    assert set(rule.DECLARED) == set(ACTIVITY_RECORDS.values())


def test_many_values_are_counted_and_not_printed():
    """Twenty calls of one text; one for a value many rows share."""
    rows = [ActivityRecord(id=i, series_key=f"meter {i}", scope="1") for i in range(1, 31)]
    text = rule.declared_again(rows)
    assert text.count("series_key=") == 19 and text.count("/activities/scope?scope=1&") == 1
    assert f"the scope of activities {', '.join(map(str, range(1, 31)))} (POST" in text
    assert text.endswith("; and 11 more, which GET /activities lists on the voided rows")
    long = [dict(HOPS[0], from_code="6" * 400)]
    text = rule.declared_again([ActivityRecord(id=3, crosswalk_chain=json.dumps(long))])
    assert text.endswith("(POST /activities/crosswalk_chain?activity_ids=, with the hops GET "
                         "/activities lists for 3 as a JSON body)")


# --- every text that takes a row out and another in ---------------------------------------

@pytest.mark.parametrize("case, rows, words, by_hand", (
    ("a negative quantity", [ODD], "run is PARTIAL", 19000 * G),
    ("every quantity zero", [POWER], "recorded a ZERO", 10000 * G),
    ("electricity of no market", [POWER], "has no market", 10000 * MIX),
    ("electricity by the kg", [("2025-02-17", "electricity", "", "Annex", 9000, "kWh", "GB")],
     "could not be converted to kWh", 19000 * MIX)))
def test_a_row_of_the_venture_stays_the_ventures(live, case, rows, words, by_hand):  # noqa: F811
    """Every row is the venture's, so the run is 40 % of what the same rows are to an owner."""
    c = {**INTEGRITY, **SCOPE_2}[case]
    o = c.setup(live)
    jv = venture(o)
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=",".join(
        map(str, activities(o)))))
    run = o.run(o.p)
    text = said(o, run, c.report, words)
    assert declared_again(o, text, put_right(o, text, *rows)) == 1, text
    if "market" in case:
        mix(o)
    path = MARKET if by_hand in (10000 * MIX, 19000 * MIX) else "total_co2e"
    assert figure(o, compute(o, text), path) == pytest.approx(0.4 * by_hand)


def test_a_row_whose_category_contradicts_its_scope(live):  # noqa: F811
    """Uploaded again without the category that was wrong: it is not asked for, its entity is.
    0.4 x 10,000 kWh."""
    o = org(live, POWER)
    jv, row = venture(o), row_of(o, "HQ")["id"]
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=row))
    o.ok(o.post("/activities/ghgp-categories", ghgp_category=3, category="electricity"))
    text = refusal(o, o.run(o.p), NO_CATEGORY)
    assert "ghgp_category=3" not in text, text
    assert declared_again(o, text, put_right(o, text, POWER)) == 1
    again = compute(o, text)
    assert refusal(o, again, NO_CATEGORY) is None
    assert figure(o, again, "total_co2e") == pytest.approx(0.4 * 10000 * G)


def test_a_finding_that_blocks_the_run(live):  # noqa: F811
    """A row with no unit the screen refuses, of the venture: 10,000 + 0.4 x 9,000."""
    o = over(POWER, ODD, spoil=("Annex", {"quantity": -5.0}))(live)
    jv, row = venture(o), row_of(o, "Annex")["id"]
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=row))
    o.ok(o.post("/activities/screen"))
    text = refusal(o, o.run(o.p), "blocking")
    assert declared_again(o, text, put_right(o, text, ODD)) == 1, text
    o.ok(o.post("/activities/screen"))
    again = compute(o, text)
    assert figure(o, again, "total_co2e") == pytest.approx((10000 + 0.4 * 9000) * G)


def test_the_void_itself_says_what_the_right_row_needs(live):  # noqa: F811
    o = org(live, POWER, ODD)
    jv, row = venture(o), row_of(o, "Annex")["id"]
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=row))
    note = o.ok(o.post(f"/activities/{row}/void", {"reason": WHY}))["note"]
    assert f"the entity of activity {row} (POST /activities/entity?entity_id={jv}&" in note
    plain = o.ok(o.post(f"/activities/{row_of(o, 'HQ')['id']}/void", {"reason": WHY}))["note"]
    assert "declare again" not in plain


@pytest.mark.parametrize("froze", (True, False), ids=("in a run", "in none"))
def test_a_run_refused_over_a_quantity_past_a_number(live, froze):  # noqa: F811
    """1e308 kg of a fuel at 3 kg/kg, read off a bill for 9,000: 1,699.72 + 0.4 x 27,000."""
    live.load_factors("category,subcategory,unit,value,kg_co2,geography,year\n"
                      "site fuel,annex,kg,3,3,GB,2025\n")
    fuel = ("2025-04-15", "site fuel", "", "Annex", 9000, "kg", "GB")
    o = org(live, POWER, fuel)
    jv, row = venture(o), row_of(o, "Annex")["id"]
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=row))
    with live.Session() as db:
        factor = db.query(EmissionFactor.id).filter_by(source="TEST_LOADER").one()[0]
    o.ok(o.post(f"/mappings/{row}/override", factor_id=factor))
    if froze:
        o.run(o.p)
    edit(live, lambda db: db.query(ActivityRecord).filter_by(id=row).update(
        {"quantity": 1e308}))
    r = o.post("/calculate/run", reporting_period_id=o.p)
    assert r.status_code == 422, r.text
    (text,) = [t for t in r.json()["error"]["context"]["remedies"] if t.startswith(f"activity {row}:")]
    assert ("/void" in text) is froze
    if froze:
        o.ok(o.post(f"/activities/{row}/void", {"reason": WHY}))
    else:
        o.ok(o.c.delete(f"/activities/{row}", headers=o.h, params={"reason": "correction"}))
    o.upload([fuel], name="put_right.csv")
    assert declared_again(o, text, {row: max(activities(o))}) == 2, text
    assert figure(o, o.run(o.p), "total_co2e") == pytest.approx(10000 * G + 0.4 * 27000)


def test_esos_energy_under_a_category_it_does_not_know(live):  # noqa: F811
    """12 kg uploaded as `r410a_topup`, of the venture, are recorded as its refrigerant."""
    live.load_factors("category,subcategory,unit,value,kg_co2,geography,year\n"
                      "r410a_topup,,kg,3,3,GB,2025\nrefrigerant,,kg,3,3,GB,2025\n")
    o = org(live, POWER, ("2025-05-20", "r410a_topup", "", "chiller", 12, "kg", "GB"))
    jv, row = venture(o), row_of(o, "chiller")["id"]
    o.ok(o.post("/activities/entity", entity_id=jv, activity_ids=row))
    run, later = o.run(o.p), o.run(o.p)         # computed again with nothing put right
    text = said(o, run, "esos", "An activity is classified when")
    names_only_routes(text)
    assert f"#{later}" not in text, text
    new = put_right(o, text, ("2025-05-20", "refrigerant", "", "chiller", 12, "kg", "GB"))
    assert declared_again(o, text, new) == 1, text
    again = compute(o, text)
    assert o.report("esos", run_id=again)["carriers_unclassified"] == []
    assert figure(o, again, "total_co2e") == pytest.approx(10000 * G + 0.4 * 12 * 3)

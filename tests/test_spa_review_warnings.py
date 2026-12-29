"""The review queue shows what the server warned of in a decision.

POST /mappings/{id}/approve and /override answer `warnings`: why a run will refuse the line
as it is now bound (services/mapping_decision.binding_warnings). The page threw the answer
away and the row left the queue, so a preparer who bound a supplier's rate to a Scope 2
line met it only as a missing figure in the next run.

The page keeps the warnings with the activity they are about, until the next decision is
made or they are dismissed. How the answer is taken is pinned in
tests/test_spa_late_answers.py (`act`); this holds the words shown and the API's answer.
"""
from app.models import EmissionFactor
from tests.spa_source_util import flat, source
from tests.test_spa_unknown_is_not_no import _call, env  # noqa: F401  (env is a fixture)


def test_the_warnings_are_shown_with_the_activity_and_can_be_dismissed():
    review = flat(source("components/Review.tsx"))
    at = review.find("{warned && (")
    assert -1 < at < review.find("{error && <p className=\"bad\">{error}</p>}"), at
    shown = review[at:review.find("{error && <p")]
    assert "Activity #{warned.activity.activity_id} ({activityLine(warned.activity)})" in shown
    assert "{warned.warnings.map((w) => <li key={w}>{w}</li>)}" in shown, shown
    assert "<button onClick={() => setWarned(null)}>Dismiss</button>" in shown, shown
    # Set by a decision that was answered, and by the dismissal: a refused decision, or a
    # read of the queue, leaves them up.
    assert review.count("setWarned(") == 2, review.count("setWarned(")


def test_the_activity_is_named_with_every_digit_of_its_quantity():
    line = {"category": "electricity", "subcategory": "", "date": "2025-03-01", "unit": "kWh"}
    said = _call("activityText", "activityLine", [
        [{**line, "quantity": 100000}], [{**line, "quantity": 0.12345678}],
        [{**line, "quantity": 0, "subcategory": "green"}], [{**line, "quantity": None}]])
    assert said == ["100,000 kWh, electricity, 2025-03-01", "0.12345678 kWh, electricity, 2025-03-01",
                    "0 kWh, electricity/green, 2025-03-01", "electricity, 2025-03-01"], said


def test_what_the_page_reads_is_what_both_decisions_answer(env):  # noqa: F811
    """A supplier's rate bound to two Scope 2 lines, one overridden and one approved after:
    each answer carries `warnings`, a list, empty where a run can price the line."""
    from app import main as main_mod
    db = next(main_mod.app.dependency_overrides[main_mod.get_db]())
    rate = EmissionFactor(source="S", version="1", geography="GB", year=2024,
                          category="electricity", subcategory="green", unit="kWh",
                          gwp_set="AR6", value=0.01, method_type="supplier_specific")
    db.add(rate)
    db.commit()
    rate_id = rate.id
    db.close()
    key = env.post("/organisations", params={"name": "Warned"}).json()["api_key"]
    org = {"X-API-Key": key}
    up = env.post("/activities/upload_csv", headers=org, files={"file": (
        "a.csv", "date,category,subcategory,description,quantity,unit,geo\n"
                 "2025-01-15,electricity,mystery,HQ,1200,kWh,GB\n"
                 "2025-01-16,electricity,mystery,Depot,300,kWh,GB\n", "text/csv")})
    assert up.status_code == 200 and up.json()["mapping"]["needs_review"] == 2, up.text
    first, second = [a["activity_id"] for a in
                     env.get("/mappings/review", headers=org).json()["activities"]]
    warned = env.post(f"/mappings/{first}/override", params={"factor_id": rate_id}, headers=org)
    assert warned.status_code == 200, warned.text
    said, = warned.json()["warnings"]
    assert f"factor {rate_id}" in said and "cannot price this line" in said, said
    fine = env.post(f"/mappings/{second}/approve", headers=org)
    assert fine.status_code == 200 and fine.json()["warnings"] == [], fine.text

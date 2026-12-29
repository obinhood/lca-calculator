"""The review queue shows what the server warned of in a decision.

POST /mappings/{id}/approve and /override answer `warnings`: why a run will refuse the line
as it is now bound (services/mapping_decision.binding_warnings). The page threw the answer
away and the row left the queue, so a preparer who bound a supplier's rate to a Scope 2
line met it only as a missing figure in the next run.

The page keeps the warnings with the activity they are about, until the next decision is
made or they are dismissed. How the answer is taken is pinned in
tests/test_spa_late_answers.py (`act`); this holds the words shown and the API's answer.
"""
import re

from app.models import EmissionFactor
from tests.spa_source_util import SRC, flat, source
from tests.test_spa_unknown_is_not_no import (  # noqa: F401  (env is a fixture)
    _call, _node, _render, env)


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


def test_a_long_factor_name_does_not_push_the_decision_out_of_its_card():
    """A select is as wide as its longest option: "purchased_goods_and_services/... [GB]
    0.169972/kWh" made the decision, and the table, wider than the card at 1024 px. What the
    browser does with the rule is looked at in a browser; this pins the rule and its use."""
    css = " ".join((SRC / "styles.css").read_text().split())
    decide = re.search(r"\.decide \{([^}]*)\}", css)[1]
    # `1fr` alone is minmax(auto, 1fr): at least as wide as the select.
    assert "grid-template-columns: minmax(0, 1fr);" in decide, decide
    assert ".decide input, .decide select { width: 100%; min-width: 0; }" in css
    assert ".review-table, .scrolls { overflow-x: auto; }" in css
    review = flat(source("components/Review.tsx"))
    assert '<div className="review-table"><table>' in review and "</table></div>" in review
    cell = review[review.index('{!ro && <td> <div className="decide">'):]
    assert cell.index('<input className="factor-search"') < cell.index("<select ") < \
        cell.index("Override </button> </div> </td>}"), cell
    assert review.count("<select ") == 1


def test_a_table_too_wide_for_its_card_scrolls_in_it():
    """At 390 px the activities ran out of their card and widened the page, which the phone
    then zoomed out of. The table scrolls, and not what holds it with the bar below: a bar in a
    box that scrolls sticks to that box and not to the window."""
    css = " ".join((SRC / "styles.css").read_text().split())
    assert ".review-table, .scrolls { overflow-x: auto; }" in css
    for rule in re.findall(r"([^{}]*)\{[^{}]*overflow[^{}]*\}", css):
        assert not re.search(r"\.rows(?![\w-])[^ ]*\s*(,|$)", rule.strip()), rule
    for page in ("Activities", "HeldRemovals", "HeldMeters"):
        said = flat(source(f"components/{page}.tsx"))
        assert said.count("<table>") == said.count('<div className="scrolls"><table>') == 1, page
        assert said.count("</table>") == said.count("</table></div>") == 1, page
    page = flat(source("components/Activities.tsx"))
    # The bar is beside the box that scrolls, and both are in `.rows`.
    assert '"><div className="scrolls"><table>' in page.replace("}>", '">'), page
    assert "</table></div> {canWrite && ( <ActivityMove " in page, page


def test_a_date_stays_in_one_piece():
    """At 1024 px a date broke as "2025-04-" / "15": a browser breaks a line at a hyphen."""
    css = " ".join((SRC / "styles.css").read_text().split())
    assert ".day { white-space: nowrap; }" in css
    day, = _render("components/Day", [{"iso": "2025-04-15"}])
    assert day == '<span class="day">2025-04-15</span>', day
    # A time breaks from its day where it must, and the day does not.
    when, = _node("spa_render.mjs", {
        "component": "components/CrosswalkTable", "export": "When",
        "renders": [{"iso": "2025-04-15T10:22:31.5+00:00"}]}, ["esbuild", "react", "react-dom"])
    assert '<span class="day">2025-04-15</span> 10:22 UTC</span>' in when.replace("<!-- -->", ""), when
    # No date in these tables is written any other way.
    for page, dates in (("Review", ["q.date"]), ("HeldRemovals", ["r.as_of_date"]),
                        ("Activities", ["a.date", "a.coverage_start", "a.coverage_end"]),
                        ("HeldMeters", ["m.active_from", "m.active_to"])):
        said = flat(source(f"components/{page}.tsx"))
        for d in dates:
            assert f"<Day iso={{{d}}} />" in said, (page, d)
            assert f"{{{d}}}" not in said.replace(f"iso={{{d}}}", ""), (page, d)
            assert f"{{{d} ||" not in said and f"${{{d}}}" not in said, (page, d)

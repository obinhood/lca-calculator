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
from tests.spa_source_util import SRC, flat, source, strip_comments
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


def _tables(text):
    """For each `<table` of a component, the class of every <div> it is in, outermost first."""
    text, found, inside = strip_comments(text), [], []
    for m in re.finditer(r"<div\b|</div>|<table\b", text):
        if m[0] == "<table":
            found.append(list(inside))
        elif m[0] == "</div>":
            inside.pop()
        else:
            # The end of the tag: a `>` outside its braces, for an attribute may hold `=>`.
            i, deep = m.end(), 0
            while deep or text[i] != ">":
                deep += {"{": 1, "}": -1}.get(text[i], 0)
                i += 1
            if text[i - 1] != "/":
                named = re.search(r'className="([^"]*)"', text[m.end():i])
                inside.append(named[1] if named else "")
    assert inside == [], "a <div> was not read as closed"
    return found


def _scrolls(divs):
    return any({"scrolls", "review-table"} & set(names.split()) for names in divs)


def test_every_table_scrolls_in_its_card_where_it_is_too_wide_for_it():
    """At 390 px the activities ran out of their card and widened the page, which the phone
    then zoomed out of; so did the CSV format (521 px), the entities (633) and the audit trail
    (577). A table goes in a box that scrolls, in the component that draws it."""
    css = " ".join((SRC / "styles.css").read_text().split())
    assert ".review-table, .scrolls { overflow-x: auto; }" in css
    tables = {p.name: _tables(p.read_text()) for p in sorted(SRC.rglob("*.tsx"))}
    assert sum(len(t) for t in tables.values()) >= 21, "the tables were not found"
    bare = {name: len(b) for name, t in tables.items() if (b := [d for d in t if not _scrolls(d)])}
    assert bare == {}, bare
    # And the scan sees one that is outside, beside a box as much as with none.
    boxed = '<div className="scrolls" onClick={() => { a > b; }}><table></table></div>'
    assert [_scrolls(d) for d in _tables(f"<div />{boxed}<div><table></table></div><table>")
            ] == [True, False, False]


def test_the_box_the_activities_scroll_in_does_not_hold_the_bar():
    """A bar in a box that scrolls sticks to that box and not to the window."""
    css = " ".join((SRC / "styles.css").read_text().split())
    for rule in re.findall(r"([^{}]*)\{[^{}]*overflow[^{}]*\}", css):
        assert not re.search(r"\.rows(?![\w-])[^ ]*\s*(,|$)", rule.strip()), rule
    page = flat(source("components/Activities.tsx"))
    assert '"><div className="scrolls"><table>' in page.replace("}>", '">'), page
    assert "</table></div> {canWrite && ( <ActivityMove " in page, page


def test_a_select_in_a_row_is_no_wider_than_its_row():
    """A run is listed with its period, its date and its total: the select was as wide as the
    longest of them, and widened the footprint page to 423 px on a phone of 390."""
    css = " ".join((SRC / "styles.css").read_text().split())
    assert ".row > select, .row > .field { max-width: 100%; }" in css
    # Each of the three stands in the row itself, where the rule reaches it. The runs a report
    # is compared with are listed the same way, in a field of a row, which its select fills.
    page = flat(source("components/Dashboard.tsx"))
    panel = page[page.index('<div className="panel"> <div className="row">'):]
    assert panel[:panel.index("</div>")].count("<select ") == page.count("<select ") == 3
    assert "label.field { display: flex; flex-direction: column;" in css
    fields = flat(source("components/Reports.tsx"))
    row = fields[fields.index('<div className="row" style={{ alignItems: "flex-end", gap: 14 }}>'):]
    assert "</div>" not in row[:row.index("{runOptionLabel(r)}")], row[:200]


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

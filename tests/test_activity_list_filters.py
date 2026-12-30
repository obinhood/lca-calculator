"""GET /activities answers the question it is asked.

It read no parameter but its page, so `GET /activities?entity_id=5` answered 200 with every
activity there is, `total_matched` counting them all, and so did an entity of nobody's, a
category nothing has and a date that is no date. A client that asked for one entity's rows
took the organisation's for them, and the app, which could ask for no part of the list,
moved the whole of an entity or nothing.

The rows, by hand (FY2025 is 1 January to 31 December 2025):

    row      date        window                    belongs to   FY2025
    winter   2024-12-20  2024-12-15..2025-01-14    Plant        in: 14 of its days are
    january  2025-01-15                            Plant        in
    late     2025-03-01  2024-03-01..2024-03-31    itself       out: its window decides
    june     2025-06-01                            itself       in
    undated  none                                  itself       in: every run reads it
    old      2024-02-15                            Depot        out
"""
import pytest

from app.services.activity_filters import MAPPING_STATUSES
from app.services.calc import activities_in_scope
from tests.report_gates_util import api, seeded  # noqa: F401  (fixtures)
from tests.test_activity_void_races import live  # noqa: F401  (fixture)
from tests.test_entity_correction import declared

HEAD = "date,category,subcategory,description,quantity,unit,geo,coverage_start,coverage_end\n"
FIRST = ("2024-12-20,gas,,winter,100,kWh,GB,2024-12-15,2025-01-14\n"
         "2025-01-15,electricity,,january,200,kWh,GB,,\n"
         "2025-03-01,electricity,,late,300,kWh,GB,2024-03-01,2024-03-31\n")
SECOND = ("2025-06-01,not_a_category,,june,400,kWh,GB,,\n"
          ",electricity,,undated,500,kWh,GB,,\n"
          "2024-02-15,gas,,old,600,kWh,GB,,\n")
FY25 = dict(date_from="2025-01-01", date_to="2025-12-31")


def _upload(o, name, rows):
    return o.ok(o.c.post("/activities/upload_csv", headers=o.h,
                         files={"file": (name, HEAD + rows, "text/csv")}))


def _filled(host):
    o = host.org("Rows")
    o.plant, o.depot = declared(o, name="Plant"), declared(o, name="Depot")
    _upload(o, "first.csv", FIRST)
    _upload(o, "second.csv", SECOND)
    o.ids = {a["description"]: a["id"] for a in o.ok(o.get("/activities"))["items"]}
    for entity, rows in ((o.plant, ("winter", "january")), (o.depot, ("old",))):
        o.ok(o.post("/activities/entity", entity_id=entity,
                    activity_ids=",".join(str(o.ids[r]) for r in rows)))
    return o


@pytest.fixture
def o(live):  # noqa: F811
    return _filled(live)


def named(o, **asked):
    """The rows an answer lists, oldest first, once its count agrees with them."""
    out = o.ok(o.get("/activities", **asked))
    rows = [a["description"] for a in out["items"]]
    assert out["total_matched"] == len(rows), out
    assert (out["has_more"], out["next_offset"]) == (False, None), out
    assert [a["id"] for a in out["items"]] == sorted((a["id"] for a in out["items"]),
                                                     reverse=True), "not newest first"
    return rows[::-1]


def test_each_filter_lists_what_it_names_and_no_more(o):
    everything = ["winter", "january", "late", "june", "undated", "old"]
    assert named(o) == everything
    assert named(o, entity_id=o.plant) == ["winter", "january"]
    assert named(o, to_organisation=True) == ["late", "june", "undated"]
    assert named(o, to_organisation=False) == ["winter", "january", "old"]
    # As it is stored: an upload lowers a category and leaves out the blanks around it.
    assert named(o, category="gas") == named(o, category=" Gas ") == ["winter", "old"]
    assert named(o, source_file="second.csv") == ["june", "undated", "old"]
    assert named(o, source_file="SECOND.csv") == []
    assert named(o, mapping_status="unmapped") == ["june"]
    assert named(o, mapping_status="auto") == ["winter", "january", "late", "undated", "old"]


# Every declaration made on the activities of a category, and what else it needs.
DECLARATIONS = [
    ("/activities/entity", {"to_organisation": True}, "updated"),
    ("/activities/scope", {"scope": "1"}, "activities_updated"),
    ("/activities/ghgp-categories", {"ghgp_category": 3}, "updated"),
    ("/activities/series_key", {"series_key": "boiler"}, "activities_updated"),
    ("/activities/coverage_window", {"coverage_start": "2025-01-01",
                                     "coverage_end": "2025-01-31"}, "updated"),
]


@pytest.mark.parametrize("path, declared_, count", DECLARATIONS)
def test_a_declaration_reaches_the_rows_the_list_shows_for_a_category(o, path, declared_, count):
    """`category=Gas` listed 2 rows, and moving "Gas" to an entity answered 200 with
    `updated: 0`: every declaration but one read the category as typed."""
    for asked in ("gas", " Gas ", "GAS"):
        assert len(named(o, category=asked)) == 2
        assert o.ok(o.post(path, category=asked, **declared_))[count] == 2, asked
    assert o.ok(o.post(path, category="gases", **declared_))[count] == 0


def test_a_conversion_chain_reaches_the_rows_the_list_shows_for_a_category(o):
    chain = [{"from_scheme": "UNSPSC", "from_code": "15111501", "to_scheme": "ISIC"}]
    counts = [o.c.post("/activities/crosswalk_chain", params={"category": c}, json=chain,
                       headers=o.h) for c in ("gas", " Gas ")]
    assert [r.status_code for r in counts] == [200, 200], counts[0].text
    assert [r.json()["activities_updated"] for r in counts] == [2, 2], counts[1].text


def test_filters_together_narrow_each_other(o):
    assert named(o, entity_id=o.plant, category="gas") == ["winter"]
    assert named(o, entity_id=o.plant, category="gas", source_file="second.csv") == []
    assert named(o, to_organisation=True, mapping_status="auto", **FY25) == ["undated"]
    assert named(o, to_organisation=False, entity_id=o.depot) == ["old"]


def test_a_blank_names_the_rows_with_none(o):
    """One sent empty is no filter forgotten: it asks for the rows that state none."""
    assert named(o, source_file="") == [] and named(o, category="") == []
    _upload(o, "third.csv", "2025-07-01,,,blank,1,kWh,GB,,\n")
    assert named(o, category="") == ["blank"]


def test_the_dates_are_those_a_run_of_the_period_covers(o, live):  # noqa: F811
    """By hand in the module's table, and by the run's own rule beside it."""
    from app.models import ReportingPeriod
    mine = named(o, **FY25)
    assert mine == ["winter", "january", "june", "undated"]
    period = o.period()
    with live.Session() as db:
        covered = activities_in_scope(db, o.id, db.get(ReportingPeriod, period))
        assert sorted(a.id for a in covered) == sorted(o.ids[r] for r in mine)
    # Either end alone, both of them inclusive: winter's window is 15 December to 14 January.
    assert named(o, date_from="2025-01-14") == ["winter", "january", "june", "undated"]
    assert named(o, date_from="2025-01-15") == ["january", "june", "undated"]
    assert named(o, date_to="2024-12-15") == ["winter", "late", "undated", "old"]
    assert named(o, date_to="2024-12-14") == ["late", "undated", "old"]
    assert named(o, date_from="2025-06-01", date_to="2025-06-01") == ["june", "undated"]


def test_a_filtered_list_is_paged_by_what_matched(o):
    """Two at a time over the three of `to_organisation`, with the dates and without."""
    for asked, rows in (({"to_organisation": True}, ["undated", "june", "late"]),
                        ({"date_to": "2024-12-31"}, ["old", "undated", "late", "winter"])):
        seen, offset = [], 0
        while offset is not None:
            page = o.ok(o.get("/activities", limit=2, offset=offset, **asked))
            assert page["total_matched"] == len(rows), page
            assert (page["limit"], page["offset"]) == (2, offset), page
            seen += [a["description"] for a in page["items"]]
            offset = page["next_offset"]
        assert seen == rows, asked
        past = o.ok(o.get("/activities", offset=50, **asked))
        assert (past["items"], past["total_matched"], past["has_more"]) == ([], len(rows), False)


def test_a_page_of_dates_wider_than_one_read_is_whole_and_in_order(live):  # noqa: F811
    """The rows a date picks are read by id, 500 at a time: 1,000 asked for of 1,203."""
    o = live.org("Many")
    _upload(o, "many.csv", "".join(f"2025-01-15,gas,,r{i},{i + 1},kWh,GB,,\n"
                                   for i in range(1203)))
    page = o.ok(o.get("/activities", date_from="2025-01-01", limit=1000))
    assert (len(page["items"]), page["total_matched"], page["next_offset"]) == (1000, 1203, 1000)
    assert [a["description"] for a in page["items"]] == [f"r{i}" for i in range(1202, 202, -1)]


def test_a_voided_row_stays_listed_under_a_filter(o):
    o.ok(o.post(f"/activities/{o.ids['january']}/void", {"reason": "typed twice"}))
    rows = o.ok(o.get("/activities", entity_id=o.plant, **FY25))["items"]
    assert [(a["description"], bool(a["voided_at"])) for a in rows] == [
        ("january", True), ("winter", False)]


@pytest.mark.parametrize("asked, status, said", [
    ({"date_from": "01/01/2025"}, 400, "date_from must be a date written YYYY-MM-DD"),
    ({"date_to": "20251231"}, 400, "date_to must be a date written YYYY-MM-DD"),
    ({"date_to": ""}, 400, "date_to must be a date written YYYY-MM-DD"),
    ({"date_from": "2025-12-31", "date_to": "2025-01-01"}, 400,
     "date_from must be on or before date_to"),
    ({"mapping_status": "matched"}, 400, "mapping_status must be one of"),
    ({"mapping_status": ""}, 400, "mapping_status must be one of"),
    ({"entity_id": "Plant"}, 422, "entity_id"),
    ({"entity_id": 2 ** 31}, 422, "entity_id"),
    ({"to_organisation": "perhaps"}, 422, "to_organisation"),
    ({"entity_id": 1, "to_organisation": True}, 400, "never both"),
    ({"limit": 0, "category": "gas"}, 400, "limit must be 1..1000"),
])
def test_a_value_it_cannot_read_is_refused_and_never_ignored(api, asked, status, said):  # noqa: F811
    o = _filled(api)
    r = o.get("/activities", **asked)
    assert (r.status_code, said in r.text) == (status, True), (asked, r.status_code, r.text)
    if "mapping_status" in asked:
        assert all(s in r.text for s in MAPPING_STATUSES), r.text


def test_an_entity_of_another_organisations_is_no_empty_list(api):  # noqa: F811
    o, other = _filled(api), api.org("Other")
    theirs = declared(other, name="Theirs")
    for eid in (theirs, 9999, 0, -1):
        r = o.get("/activities", entity_id=eid)
        assert (r.status_code, r.json()["detail"]) == (
            404, "entity not found for this organisation"), (eid, r.text)
    assert named(other, entity_id=theirs) == []            # its own holds nothing: a 200
    # A withdrawn entity is one still: what it holds, voided rows included, can be read.
    gone = declared(o, name="Gone")
    o.ok(o.post(f"/entities/{gone}/withdraw", {"reason": "declared twice"}))
    assert named(o, entity_id=gone) == []


def test_a_parameter_no_list_reads_is_passed_over_as_everywhere(api):  # noqa: F811
    o = _filled(api)
    for path in ("/activities", "/runs", "/removals"):
        assert o.ok(o.get(path, nonsense=1)) == o.ok(o.get(path)), path


def test_every_status_a_row_can_have_is_one_it_can_be_asked_for_by(api):  # noqa: F811
    """A row stored without a status is unmapped, as a run and the evidence pack read it."""
    from sqlalchemy import text
    o = _filled(api)
    for status, row in zip(MAPPING_STATUSES, o.ids.values()):
        with api.Session() as db:
            db.execute(text("UPDATE activities SET mapping_status = :s WHERE id = :i"),
                       {"s": None if status == "unmapped" else status, "i": row})
            db.commit()
    for status, row in zip(MAPPING_STATUSES, o.ids):
        assert row in named(o, mapping_status=status), status

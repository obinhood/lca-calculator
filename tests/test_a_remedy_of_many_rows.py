"""What a partial run left out is read by every page of the app that shows its coverage, so
the text that names it prices no more rows than it has room for.

Measured over 20,000 activities, 2,000 of them left out: naming them priced all 20,000 again,
and read every market line of the run once more, on each request. GET /results/summary took
3.7 s of processor time, against 2.2 s without the text.
"""
import re

import pytest

from app.models import ActivityRecord, EmissionFactor
from app.services import calc, remedy_steps
from tests.recompute_cases_util import GRID
from tests.refusal_cases_util import POWER, compute, edit, numbered, org
from tests.report_gates_util import seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

LEFT = 1700             # more than one text names, and more than three reads of 500


@pytest.fixture
def priced(monkeypatch):
    """The activities priced since it was last cleared."""
    asked, real = [], calc.price_line

    def price_line(db, a, *args):
        asked.append(a.id)
        return real(db, a, *args)
    monkeypatch.setattr(calc, "price_line", price_line)
    return asked


def coverage_text(o, run, priced):
    priced.clear()
    return o.ok(o.get("/results/summary", run_id=run))["coverage"].get("coverage_remedy")


def copies(api, o, category, **kw):
    """LEFT more of the row of `category`, without the price of uploading them."""
    def add(db):
        a = db.query(ActivityRecord).filter_by(organisation_id=o.id, category=category).one()
        same = {c.name: getattr(a, c.name) for c in ActivityRecord.__table__.columns
                if c.name not in ("id", "upload_hash", "series_key")}
        db.bulk_insert_mappings(ActivityRecord, [{**same, **kw} for _ in range(LEFT - 1)])
    edit(api, add)


def bind(api, ids, factor):
    edit(api, lambda db: [db.query(ActivityRecord).filter(
        ActivityRecord.id.in_(ids[i:i + 500])).update({"factor_id": factor},
                                                      synchronize_session=False)
        for i in range(0, len(ids), 500)])


def test_a_text_prices_what_it_names_and_counts_the_rest(live, priced):  # noqa: F811
    """1,700 rows of 500 kWh with no factor. A text names 1,000 and counts "up to" 700, which it has not looked at; those bound,
    it names the 700; and 850,000 kWh more than the 10,000 are in the run computed after."""
    o = org(live, POWER, ("2025-04-15", "mystery", "", "Annex", 500, "kWh", "GB"))
    copies(live, o, "mystery")
    run = o.run(o.p)
    text = coverage_text(o, run, priced)
    first = numbered(text, "or activities")
    assert (len(first), len(set(priced))) == (1000, 1000)
    assert "; and up to 700 more, named here once these are done, then recompute" in text

    with live.Session() as db:
        grid = db.query(ActivityRecord.factor_id).filter_by(
            organisation_id=o.id, category="electricity").scalar()
    bind(live, first, grid)
    text = coverage_text(o, run, priced)
    rest = numbered(text, "or activities")
    assert len(rest) == 700 and not set(rest) & set(first) and " more, named here" not in text
    bind(live, rest, grid)
    text = coverage_text(o, run, priced)
    assert text.startswith("Recompute the run (POST /calculate/run with ")

    again = compute(o, text)
    whole = o.ok(o.get("/results/summary", run_id=again))
    assert whole["total_co2e"] == pytest.approx(860_000 * GRID["AR6"])
    # Computed again, the first run has nothing to put right, and no row of it is priced.
    assert coverage_text(o, run, priced).startswith(f"Run #{again} is a sound, current")
    assert priced == []


def test_rows_put_right_since_are_priced_up_to_a_bound(live, priced, monkeypatch):  # noqa: F811
    """1,700 rows bound since the run, the last of them to a factor per kg. The text prices the
    500 it may, finds nothing left to put right, and says to compute the run again; that run
    has 1,699 x 500 kWh and names the last. With no factor, the last is looked at first."""
    monkeypatch.setattr(remedy_steps, "_AT_MOST", 500)
    o = org(live, POWER, ("2025-04-15", "mystery", "", "Annex", 500, "kWh", "GB"))
    copies(live, o, "mystery")
    run = o.run(o.p)
    with live.Session() as db:
        ids = [i for (i,) in db.query(ActivityRecord.id).filter_by(
            organisation_id=o.id, category="mystery").order_by(ActivityRecord.id)]
        grid = db.query(ActivityRecord.factor_id).filter_by(
            organisation_id=o.id, category="electricity").scalar()
        per_kg = db.query(EmissionFactor.id).filter_by(unit="kg").first()[0]
    bind(live, ids[:-1], grid)
    assert numbered(coverage_text(o, run, priced), "or activities") == [ids[-1]]

    bind(live, ids[-1:], per_kg)
    text = coverage_text(o, run, priced)
    assert text.startswith("Recompute the run (POST ") and len(priced) == 500
    again = compute(o, text)
    assert o.ok(o.get("/results/summary", run_id=again))["total_co2e"] == pytest.approx(
        (10_000 + 1699 * 500) * GRID["AR6"])
    assert numbered(coverage_text(o, again, priced), "or activities") == [ids[-1]]


def test_one_vintage_is_offered_where_no_row_is_of_the_other(live, priced):  # noqa: F811
    """1,700 rows stated under AR5 alone: a run under AR5 prices them all, and is offered. Not
    beside one stated under AR6, which that run would leave out in turn."""
    o = org(live, ("2025-04-15", "mystery", "", "Annex", 500, "kWh", "GB"))

    def stated_under(gwp_set, category):
        def add(db):
            f = EmissionFactor(source="Own", version="1", year=2025, geography="GB", unit="kWh",
                               category="mystery", subcategory=gwp_set, value=0.5,
                               gwp_set=gwp_set, method_type="average_data")
            db.add(f)
            db.flush()
            db.query(ActivityRecord).filter_by(
                organisation_id=o.id, category=category).update({"factor_id": f.id})
        edit(live, add)
    stated_under("AR5", "mystery")
    copies(live, o, "mystery")
    text = coverage_text(o, o.run(o.p), priced)
    assert re.search(r"gwp_set=(\w+) in place of AR6 below", text)[1] == "AR5"
    under = compute(o, text, gwp_set="AR5")
    assert o.ok(o.get("/results/summary", run_id=under))["total_co2e"] == pytest.approx(425_000)

    o.upload([POWER])
    stated_under("AR6", "electricity")
    text = coverage_text(o, o.run(o.p), priced)
    assert "or activities " in text and "in place of" not in text

"""What a partial run left out is read by every page of the app that shows its coverage, so
the text that names it prices no more rows than it has room for.

Measured over 20,000 activities, 2,000 of them left out: naming them priced all 20,000 again,
and read every market line of the run once more, on each request. GET /results/summary took
3.7 s of processor time, against 2.2 s without the text.
"""
import re

import pytest
from sqlalchemy import event

from app.models import ActivityRecord, CalculationRun, EmissionFactor, MappingAuditEvent
from app.services import calc, remedy_steps, scope2_steps
from app.services.residual_mix import scope2_residual_mix_completeness
from tests.recompute_cases_util import GRID, said, strings
from tests.recompute_scope2_cases_util import MIX, own_rates, state_our_own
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


@pytest.fixture
def read(monkeypatch):
    """The activities a remedy has read since it was last cleared."""
    asked, real = [], remedy_steps._live

    def live_ones(db, ids):
        asked.extend(ids)
        return real(db, ids)
    monkeypatch.setattr(remedy_steps, "_live", live_ones)
    return asked


def test_the_scope_of_many_rows_is_declared_in_rounds(live, read):  # noqa: F811
    """1,700 rows of 500 kWh in a category no rule knows, at the grid's rate. The text of the
    scope split names 1,000 and has read no more; the 700 are next, once the 1,000 are passed
    over; and the run after has all 860,000 kWh in Scope 2, where the first had 10,000."""
    o = org(live, POWER, ("2025-04-15", "mystery", "", "Annex", 500, "kWh", "GB"))
    with live.Session() as db:
        grid = db.query(ActivityRecord.factor_id).filter_by(
            organisation_id=o.id, category="electricity").scalar()
    copies(live, o, "mystery", factor_id=grid)
    edit(live, lambda db: db.query(ActivityRecord).filter_by(
        organisation_id=o.id, category="mystery").update({"factor_id": grid}))
    run = o.run(o.p)

    def scope_text():
        read.clear()
        (said,) = {t for t in strings(o.ok(o.get("/results/summary", run_id=run)))
                   if "unrecognised and defaulted to Scope 3" in t}
        return said
    for count, looked_at, rest in ((1000, 1000, True), (700, 1700, False)):
        text = scope_text()
        ids = numbered(text, "1, 2 or 3, of activities")
        assert (len(ids), len(set(read))) == (count, looked_at)
        assert (" and up to 700 more, named here once these are done" in text) == rest
        for i in range(0, len(ids), 500):
            o.ok(o.post("/activities/scope", scope=2,
                        activity_ids=",".join(map(str, ids[i:i + 500]))))
    again = compute(o, scope_text())
    assert o.ok(o.get("/results/summary", run_id=again))["scope2"]["location_based"] == (
        pytest.approx(860_000 * GRID["AR6"]))


def test_what_closes_a_packs_gaps_is_named_in_rounds_too(live, read):  # noqa: F811
    """1,700 rows bound to their factor with no decision journalled. The pack says to record
    1,000 of them and counts the rest; those decided, it names the rest."""
    o = org(live, POWER, ("2025-04-15", "mystery", "", "Annex", 500, "kWh", "GB"))
    with live.Session() as db:
        grid = db.query(ActivityRecord.factor_id).filter_by(
            organisation_id=o.id, category="electricity").scalar()
        db.query(MappingAuditEvent).delete()
        db.commit()
    copies(live, o, "mystery", factor_id=grid)
    run = o.run(o.p)

    def undecided():
        (said,) = {r["remedy"] for r in o.ok(o.get("/assurance/evidence_pack", run_id=run))[
            "current_state"]["remedies"] if "ecord the decision of each" in r["remedy"]}
        return said, numbered(said, "the decision of each of activities")
    text, ids = undecided()
    assert len(ids) == 1000 and " and up to 700 more, named here once" in text
    edit(live, lambda db: db.add_all(MappingAuditEvent(
        organisation_id=o.id, activity_id=i, action="overridden", to_factor_id=grid,
        at="2025-06-01T00:00:00Z") for i in ids))
    text, rest = undecided()
    assert len(rest) == 700 and not set(ids) & set(rest) and " more, named here" not in text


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


def test_a_gate_asks_a_step_of_every_year_once(live, monkeypatch):  # noqa: F811
    """Electricity of no market in three years is refused in three texts, and what puts it
    right is the same rows in each: read once, they are named in all three."""
    o = org(live, *((f"{year}-04-15", "electricity", "", "HQ", 1000, "kWh", "GB")
                    for year in (2023, 2024, 2025)))
    edit(live, lambda db: db.query(ActivityRecord).filter_by(organisation_id=o.id).update(
        {"geo": None}))
    run, asked, real = o.run(None), [], scope2_steps.market_or_day

    def market_or_day(*args, **kw):
        asked.append(kw)
        return real(*args, **kw)
    monkeypatch.setattr(scope2_steps, "market_or_day", market_or_day)
    with live.Session() as db:
        gate = scope2_residual_mix_completeness(db, db.get(CalculationRun, run))
    texts = [b for b in gate["blockers"] if "has no market" in b]
    ids = sorted(a["id"] for a in o.ok(o.get("/activities"))["items"])
    assert [numbered(t, "or activities") for t in texts] == [ids] * 3 and len(asked) == 1


# --- a rate for each of many markets --------------------------------------------------------

def in_markets(live, n, o=None):  # noqa: F811
    """1,000 kWh more in each of `n` markets no residual mix is on file for."""
    rows = [("2025-04-15", "electricity", "", f"M{i:03d}", 1000, "kWh", "GB") for i in range(n)]
    if o is None:
        o = org(live, *rows)
    else:
        o.upload(rows, name=f"{n}.csv")
    edit(live, lambda db: db.query(ActivityRecord).filter_by(organisation_id=o.id).update(
        {"geo": ActivityRecord.description}))
    return o, o.run(o.p)


def test_the_rates_of_a_report_are_read_once(live):  # noqa: F811
    """Eight queries a market and year were asked, 1.8 s of a summary over 3,000 markets
    having become 3.8. As many are asked now over 40 markets as over 10."""
    counts, o = [], None
    for n in (10, 40):
        o, run = in_markets(live, n, o)
        with live.Session() as db:
            engine, asked = db.get_bind(), []

            def count(*args):
                asked.append(args[2])
            event.listen(engine, "before_cursor_execute", count)
            gate = scope2_residual_mix_completeness(db, db.get(CalculationRun, run))
            event.remove(engine, "before_cursor_execute", count)
        assert len([t for t in gate["warnings"] if "no residual mix is on file" in t]) == n
        counts.append(len(asked))
    assert counts[0] == counts[1], counts


def test_past_twenty_texts_the_step_is_read_in_the_first(live):  # noqa: F811
    """30 markets at the grid average, a text for each: twenty spell out the calls that load a
    rate, and ten say where to read them and with what market. Each names the computation.
    M025's rate alone, loaded by the calls of M000's text for it: 1,000 kWh at 0.30."""
    o, run = in_markets(live, 30)
    texts = {re.search(r"market (M\d+) / 2025", t)[1]: t for t in o.ok(
        o.get("/results/summary", run_id=run))["scope2"]["residual_mix"]["warnings"]
        if "no residual mix is on file" in t}
    assert len(texts) == 30 and all("(POST /calculate/run with" in t for t in texts.values())
    whole = [m for m, t in texts.items() if own_rates(t)]
    assert whole == [f"M{i:03d}" for i in range(20)]
    text = texts["M025"]
    assert ("o what the text on market M000 / 2025 says to do first, with market=M025 in its "
            "calls, then recompute the run (POST") in text, text
    state_our_own(o, texts["M000"].replace("market=M000", "market=M025"))
    assert "/calculate/run" in said(o, run, "summary", "(market M025 / 2025)")
    assert "M000 / 2025 says" not in said(o, run, "summary", "(market M025 / 2025)")
    again = compute(o, text)
    lines = o.ok(o.get("/results/summary", run_id=again))["scope2"]
    assert lines["kwh_residual_mix"] == 1000
    assert lines["market_based"] == pytest.approx(29 * 1000 * GRID["AR6"] + 1000 * MIX)


def test_a_different_step_is_spelled_out_whatever_came_before(live):  # noqa: F811
    """Of 25 markets the last has a rate for its second half: its text asks for the first."""
    o, run = in_markets(live, 25)
    o.ok(o.post("/market_instruments", instrument_type="residual_mix", market="M024",
                kg_co2e_per_kwh=MIX, gwp_set="AR6", start_date="2025-07-01",
                end_date="2025-12-31"))
    (asked,) = own_rates(said(o, run, "summary", "(market M024 / 2025)"))
    assert (asked["market"], asked.get("start_date"), asked.get("end_date")) == (
        "M024", "2025-01-01", "2025-06-30")
    assert "says to do first" in said(o, run, "summary", "(market M023 / 2025)")

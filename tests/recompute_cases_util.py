"""Refusals that said "recompute" and named no call: how each is reached, and what following
its text to the letter gives. Beside `refusal_cases_util`, whose helpers these use.

A `Case`: `setup(api)` gives an organisation whose period's data a run will be refused over,
and `after(o, run)` what is done to the run once it is computed; `report` and `words` find
the text; `act(o, text)` does what the text says to do before the computation, every id and
parameter read out of it; `figures` is what the new run then reports, derived by hand beside
the case from electricity at 0.169972 kg/kWh (tests/report_gates_util.py).
"""
import json
import re
from typing import Callable, NamedTuple, Optional
from urllib.parse import parse_qsl

from app.models import ActivityRecord, CalculationRun, EmissionFactor, RemovalRecord
from tests.refusal_cases_util import ODD, POWER, UNKNOWN, WHY, edit, numbered, org
from tests.report_gates_util import ADMIN

# The seeded grid factor, kg CO2e per kWh: 0.168337 CO2 + 0.00001 CH4 x 27.0 + 0.000005 N2O x
# 273 under AR6; x 28 and x 265 under AR5.
GRID = {"AR6": 0.169972, "AR5": 0.169942}


class Case(NamedTuple):
    setup: Callable
    report: str
    words: str
    act: Callable
    figures: dict
    after: Optional[Callable] = None
    gwp_sets: tuple = ("AR6", "AR5")        # an open period's, and a frozen one's


def strings(body):
    if isinstance(body, str):
        yield body
    for v in (body.values() if isinstance(body, dict) else
              body if isinstance(body, list) else ()):
        yield from strings(v)


def said(o, run, report, words, **params):
    """The one text of the report that holds `words`, or None. A note that quotes it whole is
    the same text."""
    params = {"run_id": run, **params}
    body = (o.ok(o.get("/results/summary", **params)) if report == "summary"
            else o.report(report, **params))
    found = {t for t in strings(body) if words in t}
    found = {t for t in found if not any(other != t and other in t for other in found)}
    assert len(found) <= 1, found
    return found.pop() if found else None


def names_every_computation(text):
    """No "recompute", "restate" or "compute ... run" in the text without its call beside it."""
    bare = re.sub(r"(re)?comput\w+ (the|a|it|that)?\s?[\w -]*\(POST /calculate/run[^)]*\)", "", text)
    bare = re.sub(r"sound, current recomputation of|compute it \(POST|declare its|"
                  r"compute under the set", "", bare)
    assert not re.search(r"\b(re-?compute|recalculate|restate|re-run)\b", bare, re.I), text


def open_again(o, text, included=()):
    """The period the text says to open over the dates of the frozen one, with its screen."""
    frozen = re.search(r"pen another reporting period over the dates of period (\d+)", text)
    assert frozen and "POST /reporting_periods" in text, text
    (was,) = [p for p in o.ok(o.get("/reporting_periods"))["items"]
              if p["id"] == int(frozen[1])]
    fresh = o.period(label="Restated", start=was["start_date"], end=was["end_date"])
    assert "POST /scope3/declarations" in text, text
    o.screen(fresh, included=included)
    return fresh


def figure(o, run, path):
    """The figure at `path`, "scope2.market_based", in the run's summary, or in the report a
    path "secr:energy_use_kwh.total_kwh" names."""
    report, _, path = path.rpartition(":")
    at = o.report(report, run_id=run) if report else o.ok(o.get("/results/summary", run_id=run))
    for key in path.split("."):
        at = at[key]
    return at


def before(*columns):
    """`after`: the run as one computed before `columns` existed."""
    def after(api, o, run):
        edit(api, lambda db: db.query(CalculationRun).filter_by(id=run).update(
            dict.fromkeys(columns)))
    return after


# --- a run that left activities out, or had none ------------------------------------------

def over(*rows, spoil=None):
    """`rows`; `spoil` = (description, what is written there that no upload takes)."""
    def setup(api):
        o = org(api, *rows)
        if spoil:
            edit(api, lambda db: db.query(ActivityRecord).filter_by(
                organisation_id=o.id, description=spoil[0]).update(spoil[1]))
        return o
    return setup


def empty(api):
    o = api.org("Refused")
    o.consolidate()
    o.p = o.period()
    o.screen(o.p)
    return o


def bind_the_grid(o, text):
    """The grid factor, to each activity the text names."""
    factor = next(a["factor_id"] for a in o.ok(o.get("/activities"))["items"]
                  if a["category"] == "electricity")
    assert "/mappings/{activity_id}/override?factor_id=" in text
    for aid in numbered(text, "activities"):
        o.ok(o.post(f"/mappings/{aid}/override", factor_id=factor))


def declared_again(o, text, new):
    """Every declaration the text says to make again, sent as printed for the row `new` {the
    voided activity: the one uploaded in its place} has; how many there were."""
    if "declare again on each new row" not in text:
        return 0
    said_so = text.split("declare again on each new row")[1]
    found = re.findall(r"of activit(?:y|ies) ([\d, ]+) \(POST (/[\w/{}-]+)\?([\w=&.%-]*)"
                       r"(?:, with the JSON body (\[.*?\]))?\)", said_so)
    assert found and "=&" not in "".join(q.replace("activity_ids=", "") for _, _, q, _ in found)
    for old, path, query, body in found:
        for aid in old.split(", "):
            params = dict(parse_qsl(query))
            if "{activity_id}" in path:
                path = path.replace("{activity_id}", str(new[int(aid)]))
            else:
                params["activity_ids"] = new[int(aid)]
            o.ok(o.post(path, json.loads(body) if body else None, **params))
    return len(found)


def upload(*rows):
    def act(o, text):
        assert "POST /activities/upload_csv" in text
        o.upload(list(rows), name="put_right.csv")
    return act


def void_and_upload(*rows):
    def act(o, text):
        assert "POST /activities/{activity_id}/void" in text
        for aid in numbered(text, "activities"):
            o.ok(o.post(f"/activities/{aid}/void", {"reason": WHY}))
        upload(*rows)(o, text)
    return act


def state_the_days(o, text):
    assert "POST /activities/coverage_window?activity_ids=&coverage_start=&coverage_end=" in text
    o.ok(o.post("/activities/coverage_window", coverage_start="2025-04-01",
                coverage_end="2025-04-30",
                activity_ids=",".join(map(str, numbered(text, "activities")))))


def operator(o, text, **values):
    """Every call to load reference data the text prints, its blanks filled from `values`."""
    printed = re.findall(r"(/reference/\w+)\?([\w=&.%-]*)", text)
    assert printed, text
    for path, query in printed:
        asked = dict(parse_qsl(query, keep_blank_values=True))
        blank = {k: values[k] for k, v in asked.items() if not v}
        r = o.c.post(path, headers={"X-Admin-Key": ADMIN}, params={**asked, **blank})
        assert r.status_code == 200, r.text


def load_the_series(o, text):
    """110 in 2025 against 100 in 2021, then 0.8 pounds to the dollar."""
    assert text.count("/reference/") == 3, text
    for year, index in ((2025, 110), (2021, 100)):
        assert f"price_indices?currency=USD&year={year}&index_value=" in text
        text = text.replace(f"year={year}&index_value=", f"year={year}&index_value={index}")
    operator(o, text, rate=0.8)


def in_dollars(api):
    """10,000 dollars of professional services, on the seeded factor of 0.045 kg per pound of
    2021: neither the dollar's price index nor its rate is on file."""
    o = org(api, POWER, ("2025-04-15", "spend", "professional_services", "Fees", 10000, "USD",
                         "GB"))
    with api.Session() as db:
        fees = db.query(EmissionFactor.id).filter_by(subcategory="professional_services").first()
    (row,) = [a["id"] for a in o.ok(o.get("/activities"))["items"] if a["category"] == "spend"]
    o.ok(o.post(f"/mappings/{row}/override", factor_id=fees[0]))
    o.ok(o.post("/activities/ghgp-categories", ghgp_category=1, activity_ids=row))
    return o


ZERO = ("2025-02-15", "electricity", "", "HQ", 0, "kWh", "GB")

INTEGRITY = {
    # 10,000 + 500 kWh.
    "no factor": Case(over(POWER, UNKNOWN), "removals", "run is PARTIAL", bind_the_grid,
                      {"total_co2e": lambda g: 10500 * g}),
    # The row of -5 was read off a bill for 9,000 kWh: 10,000 + 9,000.
    "a negative quantity": Case(
        over(POWER, ODD, spoil=("Annex", {"quantity": -5.0})), "removals", "run is PARTIAL",
        void_and_upload(ODD), {"total_co2e": lambda g: 19000 * g}),
    "a unit the factor does not take": Case(
        over(POWER, ODD, spoil=("Annex", {"unit": "furlong"})), "removals", "run is PARTIAL",
        void_and_upload(ODD), {"total_co2e": lambda g: 19000 * g}),
    "no day": Case(
        over(POWER, ODD, spoil=("Annex", {"date": None})), "removals", "run is PARTIAL",
        state_the_days, {"total_co2e": lambda g: 19000 * g}),
    # 10,000 dollars x 100/110 x 0.8 = 7,272.7273 pounds of 2021, x 0.045 kg.
    "a currency with no series": Case(
        in_dollars, "removals", "run is PARTIAL", load_the_series,
        {"total_co2e": lambda g: 10000 * g + 10000 / 1.1 * 0.8 * 0.045},
        gwp_sets=("AR6", "AR6")),       # the seeded factor is a total under AR6
    "no activity": Case(empty, "removals", "over ZERO activities", upload(POWER),
                        {"total_co2e": lambda g: 10000 * g}),
    "every quantity zero": Case(over(ZERO), "removals", "recorded a ZERO",
                                void_and_upload(POWER), {"total_co2e": lambda g: 10000 * g}),
}


# --- the removals statement ----------------------------------------------------------------

REMOVAL = dict(removal_category="technological", method="DAC", scope="1",
               quantification_method="metered", monitoring_method="Metered at the well head",
               expected_durability_years=1000)


def remove(o, tonnes=5, day="2025-06-30", period=None, **stated):
    return o.ok(o.post("/removals", quantity_tco2e=tonnes, as_of_date=day,
                       reporting_period_id=period or o.p, **REMOVAL, **stated))["id"]


def removing(*days):
    """10,000 kWh, and 5 t removed on each of `days`."""
    def setup(api):
        o = org(api)
        for day in days:
            remove(o, day=day)
        return o
    return setup


def copied(api):
    """One removal stored twice, as a replayed POST /removals was before it was refused."""
    o = removing("2025-06-30")(api)

    def copy(db):
        r = db.query(RemovalRecord).filter_by(organisation_id=o.id).one()
        kept = {c.name: getattr(r, c.name) for c in RemovalRecord.__table__.columns
                if c.name not in ("id", "submission_hash")}
        db.add(RemovalRecord(**kept))
    edit(api, copy)
    return o


def carry_over(o, text):
    """What the text says to carry into the period opened in place of the frozen one."""
    if "removals of period" in text:
        source, to = re.search(r"POST /removals/carry\?from_reporting_period_id=(\d+)&"
                               r"reporting_period_id=( the new period's id|\d+)\)", text).groups()
        assert to in (" the new period's id", str(o.fresh))
        o.ok(o.post("/removals/carry", from_reporting_period_id=int(source),
                    reporting_period_id=o.fresh))


def on_a_day_in_the_period(o, text, day="2025-06-30"):
    assert re.search(r"as_of_date up to ([\d-]+)", text)[1] == "2025-12-31"
    if "record each again" in text:
        for rid in numbered(text, "oid removals"):
            o.ok(o.post(f"/removals/{rid}/void", {"reason": WHY}))
            remove(o)
        return
    # Of a filed year nothing is voided: each is entered in the new one, as what stands for it.
    assert "carry" not in text, text
    filed, theirs = re.search(r"nter record (\d+) of period \d+ there again, with the day it was "
                              r"made \(POST /removals with reporting_period_id=.*?, "
                              r"stands_for_record_id=(\d+) and", text).groups()
    assert filed == theirs
    tonnes = {r["id"]: r for r in o.ok(o.get("/removals"))["items"]}[int(filed)]["quantity_tco2e"]
    remove(o, tonnes, day, o.fresh, stands_for_record_id=filed)


def void_the_copy(o, text):
    said_of = re.search(r"POST /removals/(\d+)/void", text)
    o.ok(o.post(f"/removals/{said_of[1]}/void", {"reason": WHY}))


REMOVALS = {
    "older than the removals": Case(
        removing("2025-06-30"), "removals", "predates the GHGP Land Sector", carry_over,
        {"removals_co2e_separate": lambda g: 5000}, before("removals_lsrg_version")),
    "every removal after the period": Case(
        removing("2026-02-28"), "removals", "excluded every removal record",
        on_a_day_in_the_period, {"removals_co2e_separate": lambda g: 5000}),
    # 5 t when it was computed, 3 t recorded since.
    "a removal recorded since": Case(
        removing("2025-06-30"), "removals", "removals ledger changed", carry_over,
        {"removals_co2e_separate": lambda g: 8000}, lambda api, o, run: remove(o, 3, "2025-07-31")),
}
COPIED = Case(copied, "removals", "repeat one submission", void_the_copy,
              {"removals_co2e_separate": lambda g: 5000})

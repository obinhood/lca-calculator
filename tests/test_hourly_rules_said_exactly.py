"""What the hourly report says about its own rules is exactly what they do.

Found by the adversarial review of claude/hourly-matching-states-its-rules (ba0131c),
each reproduced there through GET /reports/hourly_scope2:
  - README, the SPA note and the report catalogue said registration order "never moves
    a figure". Two spread certificates at one rate, registered in opposite orders, put
    2,400 kWh against a different certificate in certificates.apportioned.listed. The
    scores and totals were identical; the per-certificate attribution was not.
  - A total nulled because it overflowed a double sat beside a withheld_reason of None,
    and beside coverage and pricing reasons of None. Only the top-level
    figures_not_finite said why it was null.
  - The overflow's remedy named DELETE /hourly/loads/{id}, but the report gave no id and,
    by default, no hour row to find one from. Uploading the meter-hour again replaces it.

Fixtures and helpers are the ones tests/test_hourly_states_its_rules.py defines: the
real app on the database `alembic upgrade head` builds, with rows planted as stored.
"""
import io
import pathlib
import re

import pytest

from tests.test_hourly_states_its_rules import (  # noqa: F401  (api, migrated: fixtures)
    DAY, NONE_NOT_FINITE, Org, _apportioned, _ok, _rates, api, migrated,
)


def _blocks_marked(node, path=""):
    """{path: its `not_finite` list} for every block of the payload that carries one."""
    found = {}
    if isinstance(node, dict):
        if "not_finite" in node:
            found[path] = node["not_finite"]
        for k, v in node.items():
            found.update(_blocks_marked(v, f"{path}.{k}" if path else k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found.update(_blocks_marked(v, f"{path}[{i}]"))
    return found


# --- registration order moves no score or total, and the report says what it does move --

def test_equal_intensity_attribution_follows_the_id_and_every_claim_says_so(api):
    """The review's r_tie. Load 100 kWh in every hour of the day, residual 0.3. DAY:
    2,400 kWh over the day, 100 an hour. WEEK: 16,800 kWh over the 168 hours from the
    day's start, 100 an hour. Both at 0 kg/kWh, both spread. Each hour holds 200 kWh for
    a load of 100, so it is fully matched (CFE 100%, 0 kg), all from spread certificates
    (2,400 kWh). Their energy in the day is 2,400 + 24 x 100 = 4,800 kWh. Without them
    nothing is matched: 2,400 x 0.3 = 720 kg. At equal intensity and both spread, the
    lowest id is drawn first, so the certificate registered first takes all 2,400 kWh.
    The scores and totals are the same in either order; which certificate the match is
    attributed to is not, so a claim that registration order moves no figure is false."""
    _rates(api, residual=0.3)
    seen = {}
    for name, kinds in (("DayFirst", ("DAY", "WEEK")), ("WeekFirst", ("WEEK", "DAY"))):
        org = Org(api, name)
        p = org.period()
        org.load(100.0)
        for kind in kinds:
            if kind == "DAY":
                org.cert(f"DAY-{name}", DAY[0], DAY[24], 2400.0)
            else:
                org.cert(f"WEEK-{name}", DAY[0], "2027-01-08T00:00:00", 16800.0)
        body = _ok(org.report(p))
        a = _apportioned(body)
        seen[name] = {
            "scores": (body["cfe"]["cfe_score_pct"], body["cfe"]["matched_kwh"],
                       body["emissions"]["hourly_market_based_kg_co2e"],
                       a["kwh_in_period"], a["matched_kwh"],
                       a["without_apportioned_matching"]["hourly_market_based_kg_co2e"]),
            "listed": {x["certificate"].split("-")[0].split("/")[1]: x["matched_kwh"]
                       for x in a["listed"]},
        }
        allocation_note = body["cfe"]["allocation"]["note"]
        listed_note = a["note"]
    assert seen["DayFirst"]["scores"] == seen["WeekFirst"]["scores"] == (
        100.0, 2400.0, 0.0, 4800.0, 2400.0, 720.0)
    # The first registered (the lower id) is drawn first: the attribution follows it.
    assert seen["DayFirst"]["listed"] == {"DAY": 2400.0, "WEEK": 0.0}
    assert seen["WeekFirst"]["listed"] == {"DAY": 0.0, "WEEK": 2400.0}

    # So every place that states the rule claims the scores and totals, not every figure,
    # and the payload says what the id decides.
    from app.reports.framework_guidance import FRAMEWORKS
    readme = " ".join(pathlib.Path("README.md").read_text().split())
    ts = pathlib.Path("frontend/src/frameworks.ts").read_text()
    spa = ts[ts.index('key: "hourly_scope2"'):]
    spa = spa[:spa.index("params:")]
    said = " ".join(FRAMEWORKS["ghg_protocol_scope2"]["key_points"])
    for where, text in (("README", readme), ("SPA", spa), ("catalogue", said)):
        assert "registration order never moves a figure" not in text, where
        assert ("so registration order never moves a score or total; between "
                "certificates of equal intensity, which one a match is attributed to "
                "follows the lowest certificate id") in text, where
    assert "publish the same figures" not in allocation_note
    assert "publish the same scores and totals" in allocation_note
    assert ("each one's matched_kwh in certificates.apportioned.listed, follows the "
            "certificate id") in allocation_note
    assert "the lower certificate id is drawn first" in listed_note


# --- a figure nulled for overflow says so where it stands --------------------------------

@pytest.mark.parametrize("rate, coverage", [
    (1e308, "complete"),     # the review's r_flags
    (1e308, "incomplete"),   # the cause varied: the total is withheld for coverage
    (0.5, "complete"),       # the magnitude varied: nothing overflows
])
def test_a_total_nulled_for_overflow_says_so_beside_it(api, rate, coverage):
    """Load 10 kWh an hour, residual 0.3 throughout. RATE: 10 kWh in hour 00. SPREAD:
    20 kWh over 01-03, 10 an hour. Both at `rate` kg/kWh.

    1e308, complete: 30 kWh matched of 240 (12.5%); 30 x 1e308 is past a double, so the
    total and matched_kg_co2e are null. Without SPREAD 10 is matched (4.1667%) and 10 x
    1e308 still overflows. Each block that lost a figure lists it under `not_finite`,
    and the comparison's withheld_reason says why, instead of None. The coverage and
    pricing reasons stay None: coverage is complete and every hour priced.

    1e308, incomplete: hour 23 has no load, so 230 kWh of 23 hours; matched still 30
    (12.5% becomes 30/230 = 13.0435%). The totals are withheld for coverage, not
    overflow: they are not marked, and the comparison keeps its coverage reason. Only
    matched_kg_co2e, over the load that exists, overflowed.

    0.5, complete: 30 x 0.5 + 210 x 0.3 = 15 + 63 = 78 kg; without SPREAD 10 x 0.5 +
    230 x 0.3 = 5 + 69 = 74 kg. Nothing is marked anywhere."""
    _rates(api, residual=0.3)
    org = Org(api, f"Flags-{rate}-{coverage}")
    p = org.period()
    org.load(10.0, hours=DAY[:24] if coverage == "complete" else DAY[:23])
    org.cert("RATE", DAY[0], DAY[1], 10.0, rate=rate)
    org.cert("SPREAD", DAY[1], DAY[3], 20.0, rate=rate)
    body = _ok(org.report(p))
    e, a = body["emissions"], _apportioned(body)
    without = a["without_apportioned_matching"]
    marked = _blocks_marked(body)
    if rate == 0.5:
        assert (e["hourly_market_based_kg_co2e"],
                without["hourly_market_based_kg_co2e"]) == (78.0, 74.0)
        assert marked == {} and without["withheld_reason"] is None
        assert body["figures_not_finite"] == NONE_NOT_FINITE
        return
    assert (e["hourly_market_based_kg_co2e"], e["hours_with_load_data"]["matched_kg_co2e"],
            without["hourly_market_based_kg_co2e"]) == (None, None, None)
    assert marked.get("emissions.hours_with_load_data") == ["matched_kg_co2e"]
    if coverage == "complete":
        assert body["cfe"]["cfe_score_pct"] == 12.5 and without["cfe_score_pct"] == 4.1667
        assert (e["coverage_reason"], e["unpriced_reason"]) == (None, None)
        assert marked == {
            "emissions": ["hourly_market_based_kg_co2e"],
            "emissions.hours_with_load_data": ["matched_kg_co2e"],
            "certificates.apportioned.with_apportioned_matching": [
                "hourly_market_based_kg_co2e"],
            "certificates.apportioned.without_apportioned_matching": [
                "hourly_market_based_kg_co2e"],
        }
        reason = without["withheld_reason"] or ""
        assert "too large for a double" in reason and "figures_not_finite" in reason
    else:
        assert body["cfe"]["cfe_score_pct"] == 13.0435
        assert marked == {"emissions.hours_with_load_data": ["matched_kg_co2e"]}
        assert "hour coverage is incomplete" in (without["withheld_reason"] or "")
        assert e["coverage_reason"]


def test_a_reason_already_given_is_kept_beside_a_figure_nulled_for_overflow(api):
    """m1 has 10 kWh in hours 00-22 except 1.5e308 in hour 05, and m2 has only 1.5e308 in
    hour 05: their sum there is past a double, so the load and every CFE score over it
    are null. SPREAD (20 kWh over 01-03, 0 kg/kWh) makes the comparison run. The day is
    incomplete (hour 23, and m2 everywhere but 05), so the comparison's total was already
    withheld for coverage: its reason stays that one, and its score is marked."""
    _rates(api, residual=0.3)
    org = Org(api, "Kept")
    p = org.period()
    org.load([10.0] * 5 + [1.5e308] + [10.0] * 17, hours=DAY[:23], point="m1")
    org.load(1.5e308, hours=[DAY[5]], point="m2")
    org.cert("SPREAD", DAY[1], DAY[3], 20.0)
    body = _ok(org.report(p))
    without = _apportioned(body)["without_apportioned_matching"]
    assert (body["cfe"]["total_load_kwh"], without["cfe_score_pct"],
            without["hourly_market_based_kg_co2e"]) == (None, None, None)
    assert without.get("not_finite") == ["cfe_score_pct"]
    assert "hour coverage is incomplete" in (without["withheld_reason"] or "")


# --- the overflow's remedy is one the API accepts, and the report says where to apply it -

_ROUTE = re.compile(r"\b(GET|POST|DELETE|PUT|PATCH) (/[\w/{}]+)")


def test_the_overflow_remedy_names_the_hour_and_routes_the_api_accepts(api):
    """The verifier's v09 (a) and the review's r_remedy: meters m1 and m2 each store
    1.5e308 kWh in hour 03, which sums past a double (about 1.797e308). The report is
    asked for as the SPA asks for it, without hour rows, so the hour must be named in
    figures_not_finite itself. Every route its reason names is one the app serves, and
    following it clears the report: the export gives each row's id, deleting m2's row by
    id leaves m1's 1.5e308 (finite), and uploading m1's hour again with its correct
    value, 2.5 kWh, replaces it: the day's load is then 2.5 kWh."""
    from app import main as main_mod
    org = Org(api, "Remedy")
    p = org.period()
    org.load(1.5e308, hours=[DAY[3]], point="m1")
    org.load(1.5e308, hours=[DAY[3]], point="m2")
    client = api["client"]

    def report():
        return _ok(client.get("/reports/hourly_scope2", headers=org.hdr,
                              params={"reporting_period_id": p}))

    nf = report()["figures_not_finite"]
    assert nf["hour_rows"] == 1
    assert nf.get("hours") == [{"hour": DAY[3], "grid_region": "GB",
                            "figures": ["load_kwh", "unmatched_kwh"]}]
    named = set(_ROUTE.findall(nf["reason"]))
    assert {("POST", "/hourly/loads"), ("DELETE", "/hourly/loads/{id}"),
            ("GET", "/organisations/export")} <= named, nf["reason"]
    served = {(m, re.sub(r"{\w+}", "{id}", r.path))
              for r in main_mod.app.routes for m in getattr(r, "methods", ())}
    assert named <= served, named - served

    rows = _ok(client.get("/organisations/export", headers=org.hdr))["data"]["hourly_loads"]
    at_03 = {r["metering_point"]: r["id"] for r in rows if r["hour_start"] == DAY[3]}
    assert set(at_03) == {"m1", "m2"}
    gone = client.delete(f"/hourly/loads/{at_03['m2']}", headers=org.hdr)
    assert gone.status_code == 200, gone.text
    body = report()
    assert (body["cfe"]["total_load_kwh"], body["figures_not_finite"]) == (
        1.5e308, NONE_NOT_FINITE)
    upload = client.post("/hourly/loads", headers=org.hdr, files={"file": (
        "fix.csv", io.BytesIO(b"hour_start,kwh,grid_region,metering_point\n"
                              b"2027-01-01T03:00:00,2.5,GB,m1\n"), "text/csv")})
    assert (_ok(upload)["accepted"], upload.json()["replaced"]) == (1, 1)
    body = report()
    assert (body["cfe"]["total_load_kwh"], body["figures_not_finite"]) == (
        2.5, NONE_NOT_FINITE)

"""POST /removals, /targets and /credits store only numbers a statement can use, and a value
stored before that rule was kept is read back as null with the reason, never as a 500.

`uncertainty_pct=inf` was stored, and from then on GET /removals and the tenant export
were 500s (JSON carries no infinity); a buffer of -300% and a durability of -1,000 years
read as a ready removals statement with no warning; a year of 10**20 overflowed the
INTEGER column, a 500 for a target, a credit and a removal alike, and a credit's vintage
could be the year 3000; a finite 1e306 t was stored and the run over it was a 500; and
`as_of_date` '20250615' and '2025-W24-7' were accepted (Python reads both as dates) and
stored raw, so the string comparison against the run's as-of dropped the removal and the
statement read a false zero.

The ranges: a quantity is finite, above 0 and at most 10**12 tCO2e; a percentage is a
finite 0 to 100; a span of years is 0 to 2,147,483,647 (the widest a PostgreSQL INTEGER
column holds, so both engines refuse alike); a vintage is a year from 1990 to this one;
a target's base and target years run from 1990 to 2100, the range every other year this
API takes is held to (the residual-mix year). `as_of_date` is one day written YYYY-MM-DD.
An integer past the INTEGER column is refused before the route, at the request boundary,
with the 422 naming the field that every integer parameter past its column gets
(services.request_boundary); the route refuses the rest with a 400 naming the range.
"""
from datetime import datetime, timezone

import pytest

from app.services.request_boundary import INT4
from tests.credit_register_util import (  # noqa: F401  (api and its template are fixtures)
    api, credit, inventory, message, org, register_template, removal, report, run, sql)

YEAR = datetime.now(timezone.utc).year
REMOVAL = {"removal_category": "technological", "method": "dac", "scope": "1",
           "quantity_tco2e": 5.0, "quantification_method": "metered"}


def _past_the_column(value) -> bool:
    """An integer no INTEGER column holds: the boundary's 422, never the route's 400."""
    return isinstance(value, int) and not INT4[0] <= value <= INT4[1]


def _count(api, hdr, path):
    return api.c.get(path, headers=hdr).json()["total_matched"]


@pytest.mark.parametrize("field,value", [
    ("uncertainty_pct", "inf"), ("uncertainty_pct", "nan"), ("uncertainty_pct", -1),
    ("uncertainty_pct", 100.5), ("buffer_pct", "-Infinity"), ("buffer_pct", -300),
    ("buffer_pct", 101), ("expected_durability_years", -1000),
    ("expected_durability_years", 2 ** 31), ("expected_durability_years", 10 ** 20),
    ("monitoring_period_years", -5), ("monitoring_period_years", 10 ** 20),
    ("vintage_year", 1989), ("vintage_year", YEAR + 1), ("vintage_year", 10 ** 20),
    ("as_of_date", "20250615"), ("as_of_date", "2025-W24-7"),
    ("as_of_date", "2025-06-15T00:00:00"), ("as_of_date", "2025-06-31"),
])
def test_post_removals_refuses_a_number_no_statement_can_use(api, field, value):
    a = org(api, "Alpha")
    r = api.c.post("/removals", headers=a, params={**REMOVAL, field: value})
    expected = 422 if _past_the_column(value) else 400
    assert r.status_code == expected, (field, value, r.status_code, r.text[:200])
    assert field in message(r), message(r)
    assert _count(api, a, "/removals") == 0


def test_post_removals_takes_each_value_at_the_edge_of_its_range(api):
    a = org(api, "Alpha")
    edges = [("uncertainty_pct", 0), ("uncertainty_pct", 100), ("buffer_pct", 0),
             ("buffer_pct", 100), ("expected_durability_years", 0),
             ("expected_durability_years", 2 ** 31 - 1), ("monitoring_period_years", 0),
             ("vintage_year", 1990), ("vintage_year", YEAR)]
    for i, (field, value) in enumerate(edges):
        removal(api, a, quantity_tco2e=1.0 + i, **{field: value})     # each its own removal
    assert _count(api, a, "/removals") == len(edges)


@pytest.mark.parametrize("path,params", [
    ("/removals", REMOVAL),
    ("/credits", {"registry": "puro", "credit_type": "removal", "serial_number": "BIG-1"})])
def test_a_quantity_too_large_to_count_in_kilograms_is_refused(api, path, params):
    """A finite 1e306 t passed `finite > 0`; the run's x 1,000 to kg was then an infinity
    and a 500, and two credits of 1e308 t summed to one in neutrality."""
    a = org(api, "Alpha")
    for qty in (1e306, 1.0000001e12):
        r = api.c.post(path, headers=a, params={**params, "quantity_tco2e": qty})
        assert r.status_code == 400, (qty, r.status_code, r.text[:200])
        assert "quantity_tco2e" in message(r) and "1,000,000,000,000" in message(r)
    assert _count(api, a, path) == 0
    r = api.c.post(path, headers=a, params={**params, "quantity_tco2e": 1e12})
    assert r.status_code == 200, r.text[:200]


def test_a_credit_vintage_is_a_year_from_1990_to_this_one(api):
    a = org(api, "Alpha")
    for v in (YEAR + 1, 3000, 10 ** 20, 1989, -(10 ** 20)):
        r = api.c.post("/credits", headers=a, params={
            "registry": "puro", "quantity_tco2e": 1.0, "credit_type": "removal",
            "vintage_year": v, "serial_number": f"S-{v}"})
        if _past_the_column(v):
            assert r.status_code == 422 and "vintage_year" in message(r), (v, r.text[:200])
            continue
        assert r.status_code == 400, (v, r.status_code, r.text[:200])
        assert "vintage_year" in message(r) and f"1990 to {YEAR}" in message(r), message(r)
    assert _count(api, a, "/credits") == 0
    for v in (1990, YEAR):
        credit(api, a, vintage_year=v, serial_number=f"S-{v}")
    assert sorted(c["vintage_year"] for c in api.c.get("/credits", headers=a).json()[
        "items"]) == [1990, YEAR]


@pytest.mark.parametrize("field,value", [
    ("target_year", 10 ** 20), ("target_year", 2101), ("base_year", 1989),
    ("base_year", -(10 ** 20))])
def test_post_targets_refuses_a_year_outside_1990_to_2100(api, field, value):
    a = org(api, "Alpha")
    base_run = run(api, a, inventory(api, a))
    params = {"name": "near term", "target_type": "near_term", "base_run_id": base_run,
              "base_year": 2025, "target_year": 2030, "target_reduction_pct": 0.42}
    r = api.c.post("/targets", headers=a, params={**params, field: value})
    if _past_the_column(value):
        assert r.status_code == 422 and field in message(r), (field, value, r.text[:200])
    else:
        assert r.status_code == 400, (field, value, r.status_code, r.text[:200])
        assert field in message(r) and "1990 to 2100" in message(r), message(r)
    assert _count(api, a, "/targets") == 0
    # The control: the edges of the range are a target.
    for base, target in ((1990, 2100), (2025, 2030)):
        r = api.c.post("/targets", headers=a,
                       params={**params, "base_year": base, "target_year": target})
        assert r.status_code == 200, r.text[:200]


def test_a_removal_as_of_date_is_one_day_written_yyyy_mm_dd_and_is_counted_in_its_period(api):
    a = org(api, "Alpha")
    period = inventory(api, a, start="2025-01-01", end="2025-06-30", day="2025-03-01")
    for spelling in ("20250615", "2025-W24-7"):
        r = api.c.post("/removals", headers=a,
                       params={**REMOVAL, "reporting_period_id": period, "as_of_date": spelling})
        assert r.status_code == 400 and "YYYY-MM-DD" in message(r), (spelling, r.text[:200])
    removal(api, a, reporting_period_id=period, as_of_date=" 2025-06-15 ")
    assert [i["as_of_date"] for i in api.c.get("/removals", headers=a).json()["items"]] == [
        "2025-06-15"]
    rep = report(api, a, "removals", run_id=run(api, a, period))
    assert rep["inventory_removals_kg"] == 5000.0                    # 5.0 t x 1000


def _h1_with_two_removals(api, a):
    """An H1 period holding a 5 t removal of 15 June, a 3 t one of 15 July and a 2 t one of
    10 June: the period id and the first two records' ids."""
    period = inventory(api, a, start="2025-01-01", end="2025-06-30", day="2025-03-01")
    june = removal(api, a, reporting_period_id=period, quantity_tco2e=5.0,
                   as_of_date="2025-06-15")
    july = removal(api, a, reporting_period_id=period, quantity_tco2e=3.0,
                   as_of_date="2025-07-15")
    removal(api, a, reporting_period_id=period, quantity_tco2e=2.0, as_of_date="2025-06-10")
    return period, june["id"], july["id"]


def test_a_removal_day_stored_in_another_iso_spelling_is_counted_by_its_day(api):
    """POST /removals stored '20250615' as sent until it normalised the day, and no migration
    rewrites such a row: rewritten, it would move the rm-v1 removals fingerprint of every run
    that counted it, and block a run whose figure is right. The window compared the TEXT,
    and as text '20250615' sorts after '2025-06-30', so the 5 t removal of 15 June left the
    H1 run beside the 2 t one of 10 June: 2,000 kg, and ready. Read as days, 15 June is in
    H1 and 15 July, spelt the same way, is not."""
    a = org(api, "Alpha")
    period, june, july = _h1_with_two_removals(api, a)
    for rid, day in ((june, "20250615"), (july, "20250715")):
        sql(api, "UPDATE removal_records SET as_of_date = ? WHERE id = ?", (day, rid))
    rep = report(api, a, "removals", run_id=run(api, a, period))
    assert rep["inventory_removals_kg"] == 7000.0                    # (5 + 2) t x 1000
    assert rep["blockers"] == [] and rep["disclosure_ready"] is True


def test_a_period_end_stored_in_another_iso_spelling_bounds_the_removals_by_its_day(api):
    """The cutoff side of the same comparison: as text, '2025-07-15' sorts BEFORE '20250630',
    so a removal of 15 July was counted in a period ending 30 June."""
    a = org(api, "Alpha")
    period, _, _ = _h1_with_two_removals(api, a)
    sql(api, "UPDATE reporting_periods SET end_date = '20250630' WHERE id = ?", (period,))
    rep = report(api, a, "removals", run_id=run(api, a, period))
    assert rep["inventory_removals_kg"] == 7000.0                    # (5 + 2) t x 1000


def test_a_removal_whose_day_cannot_be_read_blocks_the_statement_instead_of_leaving_it(api):
    """Whether a day that cannot be read falls on or before the as-of cannot be determined:
    the record is not counted, and the statement says so rather than reading 7,000 kg (or
    2,000 kg, as text 'mid-June' sorts after every year) as ready."""
    a = org(api, "Alpha")
    period, june, _ = _h1_with_two_removals(api, a)
    sql(api, "UPDATE removal_records SET as_of_date = 'mid-June' WHERE id = ?", (june,))
    rep = report(api, a, "removals", run_id=run(api, a, period))
    assert rep["disclosure_ready"] is False
    assert any(f"removal record {june}" in b and "'mid-June'" in b and "cannot be determined"
               in b for b in rep["blockers"]), rep["blockers"]
    assert rep["inventory_removals_kg"] == 2000.0                    # the 2 t of 10 June


def test_a_stored_infinity_is_read_back_as_null_with_the_reason(api):
    """SQLite keeps an infinity (and stores a NaN as NULL); PostgreSQL keeps both."""
    a = org(api, "Alpha")
    rec = removal(api, a, uncertainty_pct=5.0, buffer_pct=10.0)
    sql(api, "UPDATE removal_records SET uncertainty_pct = ?, buffer_pct = ? WHERE id = ?",
        (float("inf"), float("-inf"), rec["id"]))
    r = api.c.get("/removals", headers=a)
    assert r.status_code == 200, r.text[:200]
    item = r.json()["items"][0]
    assert (item["uncertainty_pct"], item["buffer_pct"]) == (None, None)
    reasons = item.get("null_reasons") or {}
    assert sorted(reasons) == ["buffer_pct", "uncertainty_pct"], item
    assert "inf" in reasons["uncertainty_pct"] and "-inf" in reasons["buffer_pct"]
    exported = api.c.get("/organisations/export", headers=a)
    assert exported.status_code == 200, exported.text[:200]
    body = exported.json()
    row = body["data"]["removal_records"][0]
    assert (row["uncertainty_pct"], row["buffer_pct"]) == (None, None)
    said = [n for n in body["notes"] if "removal_records" in n and f"id {rec['id']}" in n]
    assert said and "uncertainty_pct" in said[0] and "buffer_pct" in said[0], body["notes"]
    # The control: a finite value is served as it is stored.
    sql(api, "UPDATE removal_records SET uncertainty_pct = 7.5, buffer_pct = NULL")
    item = api.c.get("/removals", headers=a).json()["items"][0]
    assert (item["uncertainty_pct"], item["buffer_pct"], item.get("null_reasons")) == (
        7.5, None, None)

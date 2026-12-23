"""A figure computed from finite inputs that overflows is never committed.

Finite, accepted inputs overflowed: 1e308 L of diesel at 2.5 kg/L is 2.5e308 kg, past the
largest float (1.797e308). POST /calculate/run then answered 500, yet the run was already
committed as 'complete' with total_co2e=inf, and from then on GET /runs and every read
of the run answered 500 while the exports printed 'inf'. Now the run is refused with a 422
naming the activity, position or Scope 3 category whose figure is not finite, or the
largest lines of a pool that overflows, and nothing of it is committed
(services/finite.guard_run, registered by calc.compute_co2e).
"""
import math

from sqlalchemy import text

from tests.finite_util import (  # noqa: F401  (fixtures)
    activity, body, detail, factor, fenv, fenv_both, finite_migrated, period, stored)
from tests.postgres_util import postgres_engine, postgres_templates  # noqa: F401

FLOAT_MAX = 1.7976931348623157e308


def _run(e, pid):
    return e.c.post("/calculate/run", headers=e.hdr, params={"reporting_period_id": pid})


def _nothing_committed(e):
    assert stored(e, "select count(*) from calculation_runs") == [(0,)]
    assert stored(e, "select count(*) from emission_line_items") == [(0,)]


def test_a_line_that_overflows_refuses_the_run_naming_its_activity(fenv_both):
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    big = activity(e, f, 1e308)
    assert math.isinf(1e308 * 2.5)                     # 2.5e308 kg > FLOAT_MAX
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    assert f"activity {big}: co2e inf" in detail(r), detail(r)
    _nothing_committed(e)


def test_a_finite_line_is_computed_and_committed(fenv_both):
    """The control: 5 L at 2.5 kg/L is 12.5 kg, committed and listed."""
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    assert _run(e, pid).status_code == 200
    runs = body(e.c.get("/runs", headers=e.hdr))["runs"]
    assert [(x["status"], x["total_co2e"]) for x in runs] == [("complete", 12.5)]


def test_a_pool_that_overflows_though_each_line_is_finite_names_its_largest_lines(fenv_both):
    """9e307 L at 1.0 kg/L is a finite 9e307 kg line; two of them total 1.8e308 kg."""
    e = fenv_both
    pid, f = period(e), factor(e, value=1.0)
    first, second = activity(e, f, 9e307), activity(e, f, 9e307)
    assert 9e307 < FLOAT_MAX and math.isinf(9e307 + 9e307)
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    said = detail(r)
    assert "the run: total_co2e inf" in said, said
    assert f"activity {first} (9e+307 kg)" in said and f"activity {second} (9e+307 kg)" in said
    _nothing_committed(e)


def test_a_financed_line_that_overflows_refuses_the_run_naming_its_position(fenv_both):
    """1.797693134862316e305 outstanding over 100 attributes 1.797693134862316e303 of the
    investee; at 100 t that is 1.797693134862316e305 t, and 1.797693134862316e308 kg."""
    e = fenv_both
    outstanding = 1.797693134862316e305
    assert math.isinf(outstanding / 100 * 100 * 1000.0)
    made = e.c.post("/finance/positions", headers=e.hdr, params={
        "investee_name": "Big", "asset_class": "listed_equity", "currency": "EUR",
        "outstanding_amount": outstanding, "attribution_denominator": 100,
        "investee_scope1_tco2e": 100, "as_of_date": "2025-06-30"})
    assert made.status_code == 200, made.text
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    assert f"financed position {made.json()['id']}: co2e inf" in detail(r), detail(r)
    _nothing_committed(e)


def test_a_stored_scope3_screen_holding_nan_refuses_the_run_naming_its_category(fenv_both):
    """A declaration stored before the write refused NaN: the run freezes its criteria,
    and a frozen NaN is not a figure the run may commit."""
    e = fenv_both
    pid, f = period(e), factor(e, value=2.5)
    activity(e, f, 5.0)
    made = e.c.post("/scope3/declarations", headers=e.hdr, params={
        "reporting_period_id": pid, "category": 1, "status": "included",
        "criteria_json": '{"size": 1}'},
        json={"method_description": "spend-based EEIO over the year's supplier invoices"})
    assert made.status_code == 200, made.text
    with e.Session() as s:                        # the legacy row, past the write gate
        s.execute(text("update scope3_category_declarations set criteria = :c"),
                  {"c": '{"size": NaN}'})
        s.commit()
    r = _run(e, pid)
    assert r.status_code == 422, r.text
    assert "Scope 3 category 1: criteria.size" in detail(r), detail(r)
    _nothing_committed(e)

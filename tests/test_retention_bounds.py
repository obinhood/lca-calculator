"""A retention period is a number of days preview and apply can compute a cutoff from.

POST /organisations/retention stored any retention_days >= 1 (10**9, 2**31, 2**63 - 1),
and POST /retention/preview then answered 500: "days=1000000000; must have magnitude <=
999999999", "Python int too large to convert to C int", or, from 739973 days on (today
2026-12-23), "date value out of range". as_of=0001-01-01 was a 500 as well. The period
is now 1..36500 days (100 years) at every surface that takes or reads it, and a cutoff
before 0001-01-01 is a 400 naming the inputs. A value past the INTEGER column is refused
before the route, at the request boundary, with its 422 naming the field.
"""
from app.services.request_boundary import INT4
from tests.finite_util import (  # noqa: F401  (fixtures)
    body, detail, fenv, finite_migrated, stored)

MAX = 36500


def _set(e, days):
    return e.c.post("/organisations/retention", headers=e.hdr,
                    params={"retention_days": days})


def _preview(e, **params):
    return e.c.post("/retention/preview", headers=e.hdr, params=params)


def test_a_retention_period_outside_1_to_36500_days_is_refused_at_write(fenv):
    assert _set(fenv, 3650).status_code == 200
    for days in (MAX + 1, 739973, 10 ** 9, 2 ** 31, 2 ** 63 - 1, 0, -5):
        r = _set(fenv, days)
        past_the_column = not INT4[0] <= days <= INT4[1]
        assert (r.status_code, "retention_days" in detail(r)) == (
            422 if past_the_column else 400, True), (days, r.text)
    # Nothing was stored by a refusal: the period set before them still stands.
    assert stored(fenv, "select retention_days from organisations where id=:i",
                  i=fenv.org_id) == [(3650,)]
    assert _set(fenv, MAX).status_code == 200          # the boundary itself is accepted


def test_preview_computes_the_cutoff_by_hand_and_refuses_what_it_cannot_compute(fenv):
    # 2025-01-01 minus 365 days: 2024 is a leap year (366 days), so 2024-01-02.
    ok = _preview(fenv, retention_days=365, as_of="2025-01-01")
    assert ok.status_code == 200, ok.text
    assert (body(ok) or {}).get("cutoff_date") == "2024-01-02"
    for params in ({"retention_days": 739973, "as_of": "2026-12-23"},
                   {"retention_days": MAX + 1, "as_of": "2025-01-01"},
                   {"retention_days": 10 ** 9, "as_of": "2025-01-01"}):
        r = _preview(fenv, **params)
        assert (r.status_code, "retention_days" in detail(r)) == (
            400, True), (params, r.text)
    # An in-range period whose cutoff falls before 0001-01-01: 100 years before the
    # year 100 is year 0, which no date can hold.
    for params in ({"retention_days": MAX, "as_of": "0100-01-01"},
                   {"retention_days": 1, "as_of": "0001-01-01"}):
        r = _preview(fenv, **params)
        assert (r.status_code, "as_of" in detail(r)) == (400, True), (
            params, r.text)
        n = params["retention_days"]
        assert f"minus {n} day{'' if n == 1 else 's'} is before" in detail(r), detail(r)


def test_a_period_stored_before_the_bound_is_refused_with_a_remedy_the_api_accepts(fenv):
    """A legacy row: written straight to the database, past the write gate."""
    from sqlalchemy import text
    with fenv.Session() as s:
        s.execute(text("update organisations set retention_days = :d where id = :i"),
                  {"d": 10 ** 9, "i": fenv.org_id})
        s.commit()
    pv = _preview(fenv, as_of="2025-01-01")
    ap = fenv.c.post("/retention/apply", headers=fenv.hdr,
                     params={"confirm": "true", "as_of": "2025-01-01"})
    for r in (pv, ap):
        assert r.status_code == 400, r.text
        assert "POST /organisations/retention" in detail(r), r.text
    # The remedy it prints is one the API accepts, after which preview answers.
    assert _set(fenv, 3650).status_code == 200
    assert _preview(fenv, as_of="2025-01-01").status_code == 200

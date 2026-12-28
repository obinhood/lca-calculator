"""Revision 91a6b71f09e4: stored dates rewritten as the YYYY-MM-DD they name, except where a
filed run has read their text.

The database is built by the real chain to head and stamped at the revision before: the
app's models are head's, so a later revision's column (removal_records.submission_hash)
made a database built only to the revision before a 500 for the app. The app writes
through its API, legacy values are planted as the old writers stored them (the API no
longer accepts them), then `alembic upgrade` to this revision runs this revision alone.
It reads and writes reporting_periods, financed_positions, scope3_category_declarations
and calculation_runs, which no later revision changes. Each row left as it was has a twin, written
alike, that differs only in whether a run read it: the twin is rewritten, so what keeps
a row is the run, not its spelling.
"""
import itertools
import os
import pathlib
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import main as main_mod
from app.database import _make_engine
from app.models import EmissionFactor
from tests.postgres_util import BACKENDS

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Upgraded TO, never to head: a later revision is head in its turn.
MIGRATION, PREVIOUS = "91a6b71f09e4", "3f311891de35"
EXCLUSION = ("The group grants no franchises anywhere, so category 14 has no emissions "
             "source to report.")
_N = itertools.count(1)


def _alembic(url, *args) -> list:
    """Run the chain; the migration's log lines, without alembic's prefix."""
    run = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT,
                         env={**os.environ, "DATABASE_URL": url},
                         capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-3000:]
    return [ln.split("] ", 1)[1] for ln in run.stderr.splitlines()
            if "[alembic.runtime.migration]" in ln]


@pytest.fixture(params=BACKENDS)
def database_url(request, tmp_path):
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'dates.db'}"
    return request.getfixturevalue("empty_postgres_url")


class Env:
    pass


@pytest.fixture
def env(database_url):
    _alembic(database_url, "upgrade", "head")
    _alembic(database_url, "stamp", PREVIOUS)
    e = Env()
    e.url, e.engine = database_url, _make_engine(database_url)
    e.Session = sessionmaker(autocommit=False, autoflush=False, bind=e.engine)
    s = e.Session()
    s.add(EmissionFactor(source="T", version="1", geography="GB", year=2025,
                         category="electricity", subcategory="", unit="kWh",
                         gwp_set="AR6", value=0.2))
    s.commit()
    s.close()

    def override():
        d = e.Session()
        try:
            yield d
        finally:
            d.close()

    saved = main_mod.app.dependency_overrides.get(main_mod.get_db)
    main_mod.app.dependency_overrides[main_mod.get_db] = override
    e.c = TestClient(main_mod.app)
    e.h = {"X-API-Key": e.c.post("/organisations", params={"name": f"M{next(_N)}"}
                                 ).json()["api_key"]}
    try:
        yield e
    finally:
        main_mod.app.dependency_overrides.pop(main_mod.get_db, None)
        if saved is not None:
            main_mod.app.dependency_overrides[main_mod.get_db] = saved
        e.engine.dispose()


def _sql(e, sql, **params):
    with e.engine.begin() as conn:
        return conn.execute(text(sql), params).fetchall()


def _plant(e, table, rid, **values):
    """Store values as the writers before this revision did."""
    sets = ", ".join(f"{k} = :{k}" for k in values)
    with e.engine.begin() as conn:
        conn.execute(text(f"UPDATE {table} SET {sets} WHERE id = :rid"),
                     {"rid": rid, **values})


def _stored(e, table, rid, *cols):
    [row] = _sql(e, f"SELECT {', '.join(cols)} FROM {table} WHERE id = :i", i=rid)
    return tuple(row)


def _period(e, label, start, end):
    r = e.c.post("/reporting_periods", headers=e.h,
                 params={"label": label, "start_date": start, "end_date": end})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _position(e, name, as_of_date):
    """outstanding 50 / denominator 100 = attribution 0.5 of the investee's 100 t."""
    r = e.c.post("/finance/positions", headers=e.h, params=dict(
        investee_name=name, asset_class="listed_equity", currency="EUR",
        outstanding_amount=50, attribution_denominator=100, investee_scope1_tco2e=100,
        investee_scope2_tco2e=0, as_of_date=as_of_date))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _declaration(e, pid):
    r = e.c.post("/scope3/declarations", headers=e.h, params={
        "reporting_period_id": pid, "category": 14, "status": "not_applicable",
        "screened_at": "2025-01-01"}, json={"justification": EXCLUSION})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _filed(e, run):
    """What a filed run's integrity rests on: its pack's hash and the edit blockers."""
    pack = e.c.get("/assurance/evidence_pack", headers=e.h, params={
        "run_id": run, "uncertainty_iterations": 1000}).json()["pack"]
    inv = e.c.get("/reports/scope3_inventory", headers=e.h, params={"run_id": run}).json()
    return pack["content_hash"], [b for b in inv["blockers"]
                                  if "EDITED" in b or "changed since" in b]


def _hourly_reason(e, pid):
    return str(e.c.get("/reports/hourly_scope2", headers=e.h,
                       params={"reporting_period_id": pid}).json().get("reason"))


def _line(log, prefix):
    [line] = [m for m in log if m.startswith(prefix)]
    return line


def test_dates_no_run_has_read_are_rewritten_and_filed_ones_keep_their_text(env):
    e = env
    body = ("date,category,subcategory,description,quantity,unit,geo\n"
            "2025-06-01,electricity,,June power,1000,kWh,GB\n")
    assert e.c.post("/activities/upload_csv", headers=e.h, files={
        "file": ("p.csv", body.encode(), "text/csv")}).status_code == 200

    # FY25 is filed: a run is scoped to it, after the old writers stored its dates, its
    # screen's date and a position's date in forms they no longer accept.
    filed = _period(e, "FY25", "2025-01-01", "2025-12-31")
    _plant(e, "reporting_periods", filed, start_date="20250101", end_date="20251231")
    d_filed = _declaration(e, filed)
    _plant(e, "scope3_category_declarations", d_filed, screened_at="20250630")
    p_filed = _position(e, "Filed", "2025-03-31")
    _plant(e, "financed_positions", p_filed, as_of_date="20250331")
    run = e.c.post("/calculate/run", headers=e.h,
                   params={"reporting_period_id": filed}).json()
    assert run["financed_co2e"] == pytest.approx(0.5 * 100 * 1000)       # 50,000 kg
    run = run["run"]["id"]

    # Their twins, written alike after the run, which no run has read. 2026-W53-4 is the
    # Thursday of ISO week 53 of 2026 (1 January 2026 was a Thursday): 31 December.
    open_ = _period(e, "FY26", "2026-01-01", "2026-12-31")
    _plant(e, "reporting_periods", open_, start_date="20260101", end_date="2026-W53-4")
    d_open = _declaration(e, open_)
    _plant(e, "scope3_category_declarations", d_open, screened_at=" 2026-01-15")
    p_open = _position(e, "Open", "2026-03-31")      # after FY25's cutoff: not in the run
    _plant(e, "financed_positions", p_open, as_of_date="20260331")
    # A frozen period no run read; values that name no date; a period of six years.
    frozen = _period(e, "FY24", "2024-01-01", "2024-12-31")
    _plant(e, "reporting_periods", frozen, start_date="20240101", frozen=True)
    bad = _period(e, "Bad", "2023-01-01", "2023-12-31")
    _plant(e, "reporting_periods", bad, start_date="2023-02-30")
    p_bad = _position(e, "Bad", "2026-04-01")
    _plant(e, "financed_positions", p_bad, as_of_date="nan")
    long_ = _period(e, "Long", "2018-01-01", "2018-12-31")
    _plant(e, "reporting_periods", long_, end_date="2023-12-31")   # 2018-23: 2,191 days

    # The hourly report reads a legacy date as the day it names, migrated or not; one that
    # names no day it refuses, before and after.
    assert "no usable start/end date" not in _hourly_reason(e, open_)
    assert "no usable start/end date" in _hourly_reason(e, bad)
    before = _filed(e, run)
    assert before[1] == []

    e.engine.dispose()
    log = _alembic(e.url, "upgrade", MIGRATION)

    P = ("start_date", "end_date")
    assert _stored(e, "reporting_periods", open_, *P) == ("2026-01-01", "2026-12-31")
    assert _stored(e, "financed_positions", p_open, "as_of_date") == ("2026-03-31",)
    assert _stored(e, "scope3_category_declarations", d_open, "screened_at") == (
        "2026-01-15",)
    assert _stored(e, "reporting_periods", filed, *P) == ("20250101", "20251231")
    assert _stored(e, "reporting_periods", frozen, *P) == ("20240101", "2024-12-31")
    assert _stored(e, "reporting_periods", bad, *P) == ("2023-02-30", "2023-12-31")
    assert _stored(e, "reporting_periods", long_, *P) == ("2018-01-01", "2023-12-31")
    assert _stored(e, "financed_positions", p_filed, "as_of_date") == ("20250331",)
    assert _stored(e, "financed_positions", p_bad, "as_of_date") == ("nan",)
    assert _stored(e, "scope3_category_declarations", d_filed, "screened_at") == (
        "20250630",)

    # The filed run's hash and edit gates did not move, and the hourly report still reads
    # the same periods: the filed one too, whose text stays.
    assert _filed(e, run) == before
    for pid in (open_, filed, frozen):
        assert "no usable start/end date" not in _hourly_reason(e, pid)
    assert "no usable start/end date" in _hourly_reason(e, bad)

    assert _line(log, "reporting_periods.start_date:") == (
        f"reporting_periods.start_date: 1 value(s) rewritten as YYYY-MM-DD [{open_}]; "
        f"2 left as stored because the period is frozen or a run is scoped to it "
        f"{sorted([filed, frozen])}; 1 left unchanged because they name no date [{bad}]")
    assert _line(log, "reporting_periods.end_date:") == (
        f"reporting_periods.end_date: 1 value(s) rewritten as YYYY-MM-DD [{open_}]; "
        f"1 left as stored because the period is frozen or a run is scoped to it "
        f"[{filed}]; 0 left unchanged because they name no date []")
    assert _line(log, "financed_positions.as_of_date:") == (
        f"financed_positions.as_of_date: 1 value(s) rewritten as YYYY-MM-DD [{p_open}]; "
        f"1 left as stored because a run froze the position [{p_filed}]; "
        f"1 left unchanged because they name no date [{p_bad}]")
    assert _line(log, "scope3_category_declarations.screened_at:") == (
        f"scope3_category_declarations.screened_at: 1 value(s) rewritten as YYYY-MM-DD "
        f"[{d_open}]; 1 left as stored because a run froze the declaration "
        f"[{d_filed}]; 0 left unchanged because they name no date []")
    assert _line(log, "reporting_periods: ") == (
        f"reporting_periods: 1 period(s) cover more than 731 days, which the API now "
        f"refuses; left as stored [{long_}]")

    # The downgrade changes nothing; upgrading again rewrites nothing and reports the
    # same rows left.
    assert _alembic(e.url, "downgrade", PREVIOUS)[-1].startswith("Running downgrade")
    assert _stored(e, "reporting_periods", open_, *P) == ("2026-01-01", "2026-12-31")
    again = _alembic(e.url, "upgrade", MIGRATION)
    rewritten = [m for m in again if "rewritten" in m]
    assert len(rewritten) == 4 and all(": 0 value(s) rewritten" in m for m in rewritten)
    assert _line(again, "financed_positions.as_of_date:").endswith(
        f"1 left as stored because a run froze the position [{p_filed}]; "
        f"1 left unchanged because they name no date [{p_bad}]")
    assert _stored(e, "reporting_periods", filed, *P) == ("20250101", "20251231")
    assert _filed(e, run) == before


def test_the_plan_names_what_it_rewrites_and_what_it_leaves():
    import importlib.util
    path = next((ROOT / "migrations/versions").glob(f"{MIGRATION}_*.py"))
    spec = importlib.util.spec_from_file_location(f"m{MIGRATION}", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    rows = [(1, "20250101", False), (2, "2025-W01-3", False), (3, " 2025-01-01", True),
            (4, "2025-01-01", False), (5, "2025-02-30", False), (6, None, False),
            (7, "", False), (8, 20250101, False)]
    updates, counts = m.plan(rows)
    # 2025-W01-3 is the Wednesday of ISO week 1 of 2025, whose Monday is 30 Dec 2024.
    assert updates == [(1, "2025-01-01"), (2, "2025-01-01"), (8, "2025-01-01")]
    assert counts == {"rewritten": [1, 2, 8], "left_read": [3], "unreadable": [5, 7]}
    # 2024-01-01..2025-12-31 is 366 + 365 = 731 days, the longest allowed.
    assert m.too_long([(1, "2024-01-01", "2025-12-31"), (2, "2024-01-01", "2026-01-01"),
                       (3, "bad", "2026-01-01"), (4, None, None)]) == [2]

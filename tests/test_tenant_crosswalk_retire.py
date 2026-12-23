"""A tenant's own crosswalk table can be retired.

An unpinned chart-of-accounts hop resolves against the organisation's NEWEST table for the
pair, and tables are add-only, so a version registered by mistake answered every unpinned
chain from then on. `POST /crosswalks/own/{id}/retire` withdraws it: unpinned hops take the
newest LIVE version, a hop pinned to the retired one is unresolved naming the retirement,
and an organisation with every version retired gets unresolved, never a platform table.
Frozen runs do not move. Written to FAIL on a tree without it (new keys read with .get()).
"""
import json
import os
import pathlib
import subprocess
import sys

from sqlalchemy import create_engine, text

from app.models import Crosswalk, CrosswalkMapping, EmissionLineItem
from tests.test_tenant_crosswalks import (  # noqa: F401  (env is a fixture)
    PREPARER, _add, _hop, _line, _platform, _register, _resolve, _run_line, env)

WHY = "fy27 was loaded from the wrong ledger extract"


def _table(e, hdr, version, rows):
    xw = _register(e, hdr, version=version)["id"]
    _add(e, hdr, xw, [{"from_code": f, "to_code": t} for f, t in rows])
    return xw


def _retire(e, hdr, xw, reason=WHY, expect=200):
    body = None if reason is None else {"reason": reason}
    r = e.c.post(f"/crosswalks/own/{xw}/retire", headers=hdr, json=body)
    assert r.status_code == expect, r.text
    return r.json()


def _view(e, xw):
    return e.c.get(f"/crosswalks/own/{xw}", headers=e.hdr_a).json()


def test_a_mistaken_newest_version_is_retired_and_unpinned_hops_take_the_newest_live(env):
    fy26 = _table(env, env.preparer, "fy26", [("6100", "U1")])
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U3")])     # the mistake
    assert _resolve(env, env.hdr_a)["candidates"] == ["U3"]
    out = _retire(env, env.preparer, fy27)
    assert out.get("retired") is True
    assert out.get("unpinned_hops_now_resolve_against") == {"id": fy26,
                                                            "table_version": "fy26"}
    r = _resolve(env, env.hdr_a)
    assert (r["resolved"], r.get("table_id"), r["candidates"]) == (True, fy26, ["U1"])


def test_a_hop_pinned_to_a_retired_version_is_unresolved_and_nothing_is_substituted(env):
    _platform(env)                                   # p1: 6100 -> P1
    _table(env, env.preparer, "fy26", [("6100", "U1")])
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U3")])
    _retire(env, env.preparer, fy27)
    pinned = _resolve(env, env.hdr_a, version="fy27")
    assert pinned["resolved"] is False and pinned["candidates"] == []
    assert pinned.get("table_owner") == "organisation" and pinned.get("table_id") is None
    assert "retired" in pinned["reason"] and WHY in pinned["reason"]
    assert f"user:{PREPARER}" in pinned["reason"]
    _, _, details = _run_line(env, env.a, env.hdr_a, _hop("fy27"))
    hop = json.loads(details)["crosswalk"]["hops"][0]
    assert WHY in (hop.get("unresolved_reason") or "")


def test_every_version_retired_is_unresolved_never_the_platform(env):
    _platform(env)                                   # p1: 6100 -> P1
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    out = _retire(env, env.preparer, fy27)
    assert out.get("unpinned_hops_now_resolve_against", "absent") is None
    assert "every version" in (out.get("unpinned_hops_now_unresolved_because") or "")
    r = _resolve(env, env.hdr_a)
    assert r["resolved"] is False and r["candidates"] == []
    assert r.get("table_owner") == "organisation" and "never substituted" in r["reason"]
    # Another tenant's lookups are untouched by A's retirement.
    assert _resolve(env, env.hdr_b)["candidates"] == ["P1"]


def test_a_frozen_run_does_not_move_when_its_table_is_retired(env):
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1"), ("6100", "U2")])
    run_id, line_id, before = _run_line(env, env.a, env.hdr_a, _hop())
    params = {"iterations": 2000, "include_crosswalk": True}
    band = env.c.get(f"/runs/{run_id}/uncertainty", headers=env.hdr_a, params=params).json()
    _retire(env, env.preparer, fy27)
    s = env.Session()
    assert s.get(EmissionLineItem, line_id).details == before
    s.close()
    again = env.c.get(f"/runs/{run_id}/uncertainty", headers=env.hdr_a, params=params).json()
    assert again["interval"] == band["interval"]
    later = env.c.post("/calculate/run", headers=env.hdr_a).json()["run"]["id"]
    assert json.loads(_line(env, later).details)["crosswalk"]["unresolved_hops"] == \
        ["CHART_OF_ACCOUNTS->UNSPSC"]


def test_who_when_and_why_are_recorded_and_a_second_retirement_changes_nothing(env):
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    first = _retire(env, env.preparer, fy27)["crosswalk"]
    assert first.get("retired_actor") == f"user:{PREPARER}"
    assert first.get("retired_actor_user_id") == env.user.id
    assert first.get("retirement_reason") == WHY and first.get("retired_at")
    again = _retire(env, env.hdr_a, fy27, reason="a different reason")
    assert (again.get("retired"), again.get("idempotent")) == (False, True)
    assert again["crosswalk"] == first
    assert _view(env, fy27)["crosswalk"] == first
    listed = env.c.get("/crosswalks/own", headers=env.hdr_a).json()
    assert [r.get("retirement_reason") for r in listed["items"] if r["id"] == fy27] == [WHY]


def test_of_two_concurrent_retirements_the_first_is_kept(env):
    """The second reads the table live (it is loaded in its session) and still must not
    overwrite who retired it, or why."""
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    stale = env.Session()
    assert stale.get(Crosswalk, fy27).retired_at is None      # loaded before the first
    _retire(env, env.preparer, fy27)
    from app.services.crosswalk_tenant import retire_own
    out = retire_own(stale, env.a.id, fy27, reason="second", actor="org_key",
                     actor_user_id=None, now="2099-01-01T00:00:00+00:00")
    stale.close()
    assert out["retired"] is False
    assert (out["crosswalk"]["retired_actor"], out["crosswalk"]["retirement_reason"]) == \
        (f"user:{PREPARER}", WHY)


def test_a_reason_is_required_and_a_refused_retirement_changes_nothing(env):
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    for reason in (None, "", "   ", "x" * 2001):
        _retire(env, env.preparer, fy27, reason=reason, expect=400)
    assert _view(env, fy27)["crosswalk"].get("retired_at", "absent") is None
    assert _resolve(env, env.hdr_a)["candidates"] == ["U1"]


def test_the_reason_is_narrative_so_the_url_never_carries_it(env):
    """The access log keeps URLs verbatim. A `reason` in the query string is refused,
    not read and not ignored, and a misspelt body key is refused too."""
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    url = f"/crosswalks/own/{fy27}/retire"
    r = env.c.post(url, headers=env.preparer, params={"reason": WHY})
    assert r.status_code == 400 and "request body" in r.json()["detail"], r.text
    r = env.c.post(url, headers=env.preparer, params={"reason": WHY}, json={"reason": WHY})
    assert r.status_code == 400, r.text
    r = env.c.post(url, headers=env.preparer, json={"reasn": WHY})
    assert r.status_code == 422, r.text
    assert _view(env, fy27)["crosswalk"].get("retired_at", "absent") is None


def test_a_retired_table_takes_no_rows_and_its_version_is_not_registered_again(env):
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    _retire(env, env.preparer, fy27)
    r = env.c.post(f"/crosswalks/own/{fy27}/mappings", headers=env.preparer,
                   json=[{"from_code": "6200", "to_code": "U2"}])
    assert r.status_code == 409 and "nothing was added" in r.json()["detail"]
    assert _view(env, fy27)["total_matched"] == 1
    r = env.c.post("/crosswalks/own", headers=env.preparer, params={
        "from_scheme": "CHART_OF_ACCOUNTS", "to_scheme": "UNSPSC", "table_version": "fy27"},
        json={"source": "x"})
    assert r.status_code == 409 and "retired" in r.json()["detail"]
    fy28 = _register(env, env.preparer, version="fy28")
    assert fy28.get("registered") is True                     # a new version is the way


def test_another_tenants_or_a_platform_table_is_404_and_a_reader_is_403(env):
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U1")])
    pid = _platform(env)
    _retire(env, env.hdr_b, fy27, expect=404)
    _retire(env, env.hdr_a, pid, expect=404)
    for hdr in (env.reader, env.auditor):
        _retire(env, hdr, fy27, expect=403)
    assert _view(env, fy27)["crosswalk"].get("retired_at", "absent") is None
    s = env.Session()
    assert s.get(Crosswalk, pid).retired_at is None
    s.close()


def test_the_downgrade_deletes_retired_tables_so_none_answers_again(tmp_path):
    db = tmp_path / "m.db"
    environ = {**os.environ, "DATABASE_URL": f"sqlite:///{db}",
               "PYTHONPATH": str(pathlib.Path.cwd())}

    def alembic(*args):
        done = subprocess.run([sys.executable, "-m", "alembic", *args], env=environ,
                              capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stderr[-2000:]
    alembic("upgrade", "head")
    eng = create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        c.execute(text("INSERT INTO organisations (id, name) VALUES (1, 'A')"))
        for i, retired in ((1, None), (2, "2026-12-22T00:00:00+00:00")):
            c.execute(text(
                "INSERT INTO crosswalks (id, organisation_id, from_scheme, to_scheme, "
                "source, table_version, uncitable, retired_at) VALUES (:i, 1, "
                "'CHART_OF_ACCOUNTS', 'UNSPSC', 'gl', :v, 0, :r)"),
                {"i": i, "v": f"v{i}", "r": retired})
            c.execute(text("INSERT INTO crosswalk_mappings (crosswalk_id, from_code, "
                           "to_code, partial) VALUES (:i, '6100', 'U1', 0)"), {"i": i})
    eng.dispose()
    alembic("downgrade", "5c7ed663d18f")
    eng = create_engine(f"sqlite:///{db}")
    with eng.connect() as c:
        assert c.execute(text("SELECT id FROM crosswalks")).scalars().all() == [1]
        assert c.execute(text("SELECT crosswalk_id FROM crosswalk_mappings"))\
            .scalars().all() == [1]
        cols = [r[1] for r in c.execute(text("PRAGMA table_info(crosswalks)"))]
    eng.dispose()
    assert not [c for c in cols if "retire" in c]
    alembic("upgrade", "head")

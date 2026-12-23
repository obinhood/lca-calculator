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

import pytest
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
    # Who retired it is the tenant's to read, in its key; never in the reason's prose.
    assert pinned.get("retired_actor") == f"user:{PREPARER}"
    assert PREPARER not in pinned["reason"]
    _, _, details = _run_line(env, env.a, env.hdr_a, _hop("fy27"))
    hop = json.loads(details)["crosswalk"]["hops"][0]
    assert WHY in (hop.get("unresolved_reason") or "")


# --- who retired it: the tenant reads the person, the external assuror a role ----------------
#
# #150 wrote "... retired at <when> by user:<email>: <why> ..." as the reason, and the run froze
# it as the hop's `unresolved_reason`. The assuror's lineage reduces actor KEYS to a role and
# leaves prose alone, so the retiring person's email reached the external assuror on every
# line pinned to the version (the product owner's decision of 9 December: role only).

RETIRED_KEYS = ("retired_at", "retired_actor", "retired_actor_user_id", "retirement_reason")
# The tenant's reason holds a ':' and an address that is no user of the tenant: its text,
# which the assuror reads as typed.
WHY_150 = "loaded from the wrong extract: ask user:cfo@elsewhere.test"
A = "X-Assurance-Token"


def test_who_retired_a_pinned_version_is_frozen_in_keys_under_a_new_stamp(env):
    fy27 = _table(env, env.preparer, "fy27", [("6100", "U3")])
    _retire(env, env.preparer, fy27)
    table = _view(env, fy27)["crosswalk"]
    want = {k: table.get(k) for k in RETIRED_KEYS}
    assert (want["retired_actor"], want["retired_actor_user_id"]) == (
        f"user:{PREPARER}", env.user.id)
    pinned = _resolve(env, env.hdr_a, version="fy27")
    chained = env.c.post("/crosswalks/chain", headers=env.hdr_a, json=_hop("fy27")).json()
    for hop in (pinned, chained["hops"][0]):
        assert f"was retired at {want['retired_at']}: {WHY}." in hop["reason"], hop["reason"]
        assert "user:" not in hop["reason"]
        assert {k: hop.get(k) for k in RETIRED_KEYS} == want
    _, _, details = _run_line(env, env.a, env.hdr_a, _hop("fy27"))
    frozen = json.loads(details)["crosswalk"]
    hop = frozen["hops"][0]
    assert hop["unresolved_reason"] == pinned["reason"]
    assert {k: hop.get(k) for k in RETIRED_KEYS} == want
    # A changed frozen shape is a new stamp: xw-v3 is the one that wrote who into prose.
    assert frozen["version"] != "xw-v3"
    # A hop that resolved, or failed for another reason, carries no retirement at all.
    _table(env, env.preparer, "fy28", [("6100", "U1")])
    for hop in (_resolve(env, env.hdr_a), _resolve(env, env.hdr_a, version="fy99")):
        assert not set(hop) & set(RETIRED_KEYS), hop


def _engagement_lineage(e, run_id, hdr):
    eid = e.c.post("/assurance/engagements", headers=e.hdr_a, params={
        "run_id": run_id, "standard": "ISSA_5000", "level": "limited"}).json()["id"]
    if hdr is None:
        hdr = {A: e.c.post(f"/assurance/engagements/{eid}/grant_access",
                           headers=e.hdr_a).json()["assurance_token"]}
    r = e.c.get(f"/assurance/engagements/{eid}/lineage", headers=hdr)
    assert r.status_code == 200 and r.json()["page"]["has_more"] is False, r.text
    hops = [h for li in r.json()["line_items"]
            for h in ((li["detail"].get("crosswalk") or {}).get("hops") or [])]
    assert hops, r.text
    return r.text, hops


def _as_frozen_by_150(e, run_id, xw, pin):
    """The run's lines as #150 froze them for a chain pinned with `pin`: who retired the
    version INSIDE the reason, and no retirement keys, under crosswalk xw-v3."""
    s = e.Session()
    for li in s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id):
        d = json.loads(li.details)
        if not d.get("crosswalk"):
            continue
        d["crosswalk"]["version"] = "xw-v3"
        for hop in d["crosswalk"]["hops"]:
            for k in RETIRED_KEYS:
                hop.pop(k, None)
            hop["unresolved_reason"] = (
                f"version {pin!r} of this organisation's own "
                f"{xw['from_scheme']} -> {xw['to_scheme']} table was retired at "
                f"{xw['retired_at']} by {xw['retired_actor']}: {xw['retirement_reason']}. "
                f"A retired table answers no new lookup and no other table is substituted: "
                f"pin a live version")
        li.details = json.dumps(d)
    s.commit(); s.close()


# #150 took a hop's pin from the chain's JSON as it came and wrote it as its repr(): quoted
# only for a string. On SQLite a JSON number or boolean pin matched the version holding its
# text (True as '1'), so a retired one froze it bare: "version 2027 of this ...".
PINS_150 = [("fy27", "fy27"), ("2027", 2027), ("2027.5", 2027.5), ("1", True)]


@pytest.mark.parametrize("version,pin", PINS_150, ids=["string", "int", "float", "bool"])
def test_the_assuror_reads_who_retired_it_as_a_role_on_lines_frozen_before_and_after(
        env, version, pin):
    """A line frozen now carries who in `retired_actor`, which the assuror reads as a role.
    A line #150 froze keeps the email in its bytes: the assuror is shown the role in its
    place and the tenant's own words around it exactly. The tenant reads both as stored."""
    fy = _table(env, env.preparer, version, [("6100", "U3")])
    _retire(env, env.preparer, fy, reason=WHY_150)
    xw = _view(env, fy)["crosswalk"]
    now_run, _, _ = _run_line(env, env.a, env.hdr_a, _hop(version))
    old_run = env.c.post("/calculate/run", headers=env.hdr_a).json()["run"]["id"]
    _as_frozen_by_150(env, old_run, xw, pin)

    def stored():
        s = env.Session()
        try:
            return [li.details for li in s.query(EmissionLineItem).order_by(EmissionLineItem.id)]
        finally:
            s.close()
    before = stored()

    text, (hop,) = _engagement_lineage(env, now_run, None)
    assert PREPARER not in text and "retired_actor_user_id" not in hop
    assert (hop.get("retired_actor"), hop.get("retirement_reason")) == ("tenant member",
                                                                        WHY_150)
    own_text, (own,) = _engagement_lineage(env, now_run, env.hdr_a)
    assert (own.get("retired_actor"), own.get("retired_actor_user_id")) == (
        f"user:{PREPARER}", env.user.id)
    assert hop["unresolved_reason"] == own["unresolved_reason"]

    text, (hop,) = _engagement_lineage(env, old_run, None)
    own_text, (own,) = _engagement_lineage(env, old_run, env.hdr_a)
    slot = f" by user:{PREPARER}: "
    assert slot in own["unresolved_reason"] and PREPARER in own_text       # as stored
    assert PREPARER not in text, hop["unresolved_reason"]
    assert hop["unresolved_reason"] == own["unresolved_reason"].replace(
        slot, " by tenant member: ")
    assert stored() == before                                    # read, never rewritten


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

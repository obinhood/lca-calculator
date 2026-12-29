"""Every activity declaration that takes explicit `activity_ids` is ALL OR NOTHING.

/activities/scope, /activities/series_key and /activities/crosswalk_chain filtered the
named ids by organisation and updated what remained. An id that was not the caller's —
another tenant's, or one that exists nowhere — was dropped without a word: a preparer who
typed one wrong id got a 200 and believed every listed row was declared. An empty list
beside a category was read as "no ids" and widened to the whole category, and an id the
category excluded was a 200 over nothing. #129 made /activities/coverage_window refuse
all of these; the four endpoints now share its check (`_named_activity_ids`), so they
answer identically:

- 404 "activity not found for this organisation: [...] — nothing was updated", the same
  for another tenant's id and a missing one, so the answer is no existence oracle;
- 400 for ids that are not comma-separated decimal integers, for a list that names
  nothing, and for an id of ours that the category/source_file also given excludes;
- and in every refusal NOTHING is written: not the declaration, not its decider.

Bulk selection by category and source_file is unchanged, and a declaration that succeeds
still records its decider (#129). Those positive controls pass on the code before this
change too, and read only what that code wrote.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app.models import ActivityRecord
from tests.resolver_util import live, live_both, migrated  # noqa: F401  (fixtures)
from tests.test_judgement_attribution import (  # noqa: F401  (client, env, other: fixtures)
    PERSON, _own, client, env, other,
)

CHAIN = [{"from_scheme": "GL", "from_code": "6100", "to_scheme": "UNSPSC"}]

# endpoint -> (the request, the column it declares, the value a success writes there).
ENDPOINTS = {
    "scope": (lambda e, who, p: e.c.post("/activities/scope", headers=who,
                                         params={"scope": "2", **p}),
              "scope", "2"),
    "series_key": (lambda e, who, p: e.c.post("/activities/series_key", headers=who,
                                              params={"series_key": "hq-meter", **p}),
                   "series_key", "hq-meter"),
    "crosswalk_chain": (lambda e, who, p: e.c.post("/activities/crosswalk_chain",
                                                   headers=who, params=p, json=CHAIN),
                        "crosswalk_chain", None),          # stored as JSON text
    "coverage_window": (lambda e, who, p: e.c.post(
        "/activities/coverage_window", headers=who,
        params={"coverage_start": "2025-01-01", "coverage_end": "2025-01-31", **p}),
        "coverage_window", "2025-01-01"),
}
# the column holding the declared value, where it is not named after the declaration
VALUE_COL = {"coverage_window": "coverage_start"}

NOWHERE = 987654321                     # an id that exists in no tenant


def _declare(endpoint, e, who=None, **params):
    return ENDPOINTS[endpoint][0](e, who or e.person, params)


def _state(e, ids, endpoint):
    """What the endpoint writes on each row: the value, and its decider."""
    decl = ENDPOINTS[endpoint][1]
    col = VALUE_COL.get(endpoint, decl)
    s = e.Session()
    try:
        return {i: (getattr(s.get(ActivityRecord, i), col),
                    getattr(s.get(ActivityRecord, i), f"{decl}_actor"),
                    getattr(s.get(ActivityRecord, i), f"{decl}_declared_at"))
                for i in ids}
    finally:
        s.close()


UNTOUCHED = (None, None, None)


def _declared(endpoint, state):
    value, actor, at = state
    want = ENDPOINTS[endpoint][2]
    return (value is not None and (want is None or value == want)
            and actor == f"user:{PERSON}" and bool(at))


# --- refused whole: an id that is not this organisation's ------------------------------

@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("named", ["{mine},{theirs}", "{mine},{nowhere}", "{theirs}",
                                   "{nowhere}"])
def test_an_id_that_is_not_ours_refuses_the_whole_request(endpoint, named, env, other):
    mine = env.act
    ids = named.format(mine=mine, theirs=other.act, nowhere=NOWHERE)
    before_theirs = _state(other, [other.act], endpoint)
    r = _declare(endpoint, env, activity_ids=ids)
    assert r.status_code == 404, (r.status_code, r.text)
    assert r.json()["detail"].endswith("— nothing was updated"), r.text
    ctx = r.json()["error"]["context"]
    assert mine not in ctx["activity_ids"] and ctx["not_found"] == 1, ctx
    assert _state(env, [mine], endpoint) == {mine: UNTOUCHED}
    assert _state(other, [other.act], endpoint) == before_theirs


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_another_tenants_id_and_a_missing_one_get_the_same_answer(endpoint, env, other):
    """No existence oracle: substitute the one id, and the two refusals are identical."""
    def answer(foreign):
        r = _declare(endpoint, env, activity_ids=f"{env.act},{foreign}")
        return r.status_code, r.json()

    expected = lambda x: (404, {  # noqa: E731
        "detail": f"activity not found for this organisation: [{x}] — nothing was updated",
        "error": {"status": 404, "code": "not_found",
                  "message": f"activity not found for this organisation: [{x}] — "
                             f"nothing was updated",
                  "context": {"message": f"activity not found for this organisation: "
                                         f"[{x}] — nothing was updated",
                              "activity_ids": [x], "not_found": 1}}})
    assert answer(other.act) == expected(other.act)
    assert answer(NOWHERE) == expected(NOWHERE)
    assert _state(env, [env.act], endpoint) == {env.act: UNTOUCHED}


# --- refused whole: malformed, and empty ------------------------------------------------

@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("ids", [
    "{mine},x",                          # not an integer
    "{mine},1_0",                        # int() reads "1_0" as 10: a typo, not an id
    "{mine},-1",
    "{mine},+{mine}",
    "{mine},１",                         # a full-width digit: int() reads it as 1
    "{mine},99999999999999999999",       # past the column's range: was a 500
    "{mine},9223372036854775808",        # 2**63, nineteen digits: past it too
    pytest.param("{mine}," + "9" * 5000, id="5000-digits"),   # past int()'s digit limit
])
def test_a_malformed_id_refuses_the_whole_request(endpoint, ids, env):
    r = _declare(endpoint, env, activity_ids=ids.format(mine=env.act))
    assert r.status_code == 400, (r.status_code, r.text[:200])
    assert r.json()["detail"] == "activity_ids must be comma-separated integers"
    assert _state(env, [env.act], endpoint) == {env.act: UNTOUCHED}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_widest_id_the_column_holds_is_well_formed_and_not_found(endpoint, env):
    """The control for the range bound: 2**63 - 1 is an id, so it is 404, not 400."""
    r = _declare(endpoint, env, activity_ids=f"{env.act},{2 ** 63 - 1}")
    assert r.status_code == 404, (r.status_code, r.text)
    assert r.json()["error"]["context"]["activity_ids"] == [2 ** 63 - 1]
    assert _state(env, [env.act], endpoint) == {env.act: UNTOUCHED}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("ids", ["", " , ", ","])
def test_an_empty_list_never_widens_to_the_category_beside_it(endpoint, ids, env):
    """Read as "no ids", an empty list beside a category declared the whole category."""
    r = _declare(endpoint, env, activity_ids=ids, category="electricity")
    assert r.status_code == 400, (r.status_code, r.text)
    assert r.json()["detail"].startswith("activity_ids names no activity"), r.text
    assert _state(env, [env.act, env.bad], endpoint) == {env.act: UNTOUCHED,
                                                         env.bad: UNTOUCHED}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_list_that_names_nothing_is_refused_on_its_own(endpoint, env):
    r = _declare(endpoint, env, activity_ids=" , ")
    assert r.status_code == 400, (r.status_code, r.text)
    assert _state(env, [env.act, env.bad], endpoint) == {env.act: UNTOUCHED,
                                                         env.bad: UNTOUCHED}


# --- refused whole: an id of ours that the other selectors exclude ----------------------

@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("selector", [{"category": "freight"},
                                      {"source_file": "attributed.csv"}])
def test_an_id_the_other_selectors_exclude_refuses_the_whole_request(endpoint, selector,
                                                                     env):
    """`selected` is ours and matches the selector; `env.act` is ours and does not. The
    request names both, so it is refused — and `selected` is not declared either."""
    selected = _own(env, **selector)
    r = _declare(endpoint, env, activity_ids=f"{selected},{env.act}", **selector)
    assert r.status_code == 400, (r.status_code, r.text)
    ctx = r.json()["error"]["context"]
    assert (ctx["activity_ids"], ctx["excluded"]) == ([env.act], 1), ctx
    assert "nothing was updated" in r.json()["detail"]
    assert _state(env, [selected, env.act], endpoint) == {selected: UNTOUCHED,
                                                          env.act: UNTOUCHED}


# --- positive controls: unchanged, and the decider still recorded -----------------------

@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_ids_that_are_all_ours_declare_exactly_those_and_record_the_decider(endpoint, env,
                                                                            other):
    r = _declare(endpoint, env, activity_ids=f" {env.bad},{env.act}, {env.act}")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["activity_ids"]) == sorted([env.act, env.bad])
    assert r.json()["declared_by"] == f"user:{PERSON}"
    for aid, st in _state(env, [env.act, env.bad], endpoint).items():
        assert _declared(endpoint, st), (aid, st)
    col = f"{ENDPOINTS[endpoint][1]}_actor_user_id"
    s = env.Session()
    try:
        assert {getattr(s.get(ActivityRecord, i), col)
                for i in (env.act, env.bad)} == {env.person_uid}
    finally:
        s.close()
    assert _state(other, [other.act], endpoint) == {other.act: UNTOUCHED}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_ids_and_a_selector_that_selects_them_all_declare_exactly_those(endpoint, env):
    selected = _own(env, category="freight")
    r = _declare(endpoint, env, activity_ids=str(selected), category="freight")
    assert r.status_code == 200, r.text
    assert r.json()["activity_ids"] == [selected]
    st = _state(env, [selected, env.act], endpoint)
    assert _declared(endpoint, st[selected]) and st[env.act] == UNTOUCHED, st


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("selector", [{"category": "electricity"},
                                      {"source_file": "attributed.csv"}])
def test_bulk_selection_is_unchanged(endpoint, selector, env, other):
    """Every row of ours the selector matches, none it does not, and none of theirs —
    including another tenant's row that the same selector would match."""
    if "source_file" in selector:
        rows, rest = [_own(env, **selector)], [env.act, env.bad]
        theirs = _own(other, **selector)
    else:
        marked = _own(env, source_file="attributed.csv")     # electricity too
        rows, rest = [env.act, env.bad, marked], [_own(env, category="freight")]
        theirs = other.act
    r = _declare(endpoint, env, **selector)
    assert r.status_code == 200, r.text
    assert sorted(r.json()["activity_ids"]) == sorted(rows)
    for aid, st in _state(env, rows, endpoint).items():
        assert _declared(endpoint, st), (aid, st)
    assert set(_state(env, rest, endpoint).values()) == {UNTOUCHED}
    assert _state(other, [theirs], endpoint) == {theirs: UNTOUCHED}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_the_queries_of_a_bulk_declaration_do_not_grow_with_its_lines(endpoint, live_both):  # noqa: F811
    """5 lines and 60. Listing `activity_ids` after the commit read every line back, one
    query a line, to learn ids the route already had: 55 queries more for the 60."""
    hdr, _ = live_both.org("Bulk")
    engine, seen, sent = live_both.Session.kw["bind"], [], {}

    def count(conn, cursor, statement, params, context, executemany):
        seen.append(statement)
    for category, n in (("few", 5), ("many", 60)):
        live_both.upload(hdr, *[f"2025-03-01,{category},row {i},10,kWh,GB" for i in range(n)],
                         header="date,category,description,quantity,unit,geo")
        seen.clear()
        event.listen(engine, "before_cursor_execute", count)
        try:
            r = _declare(endpoint, SimpleNamespace(c=live_both.client), who=hdr, category=category)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert r.status_code == 200, r.text
        with live_both.Session() as s:
            rows = s.query(ActivityRecord).filter(ActivityRecord.category == category).all()
            col = VALUE_COL.get(ENDPOINTS[endpoint][1], ENDPOINTS[endpoint][1])
            assert len(rows) == n and all(getattr(a, col) for a in rows)
            assert sorted(r.json()["activity_ids"]) == sorted(a.id for a in rows)
        sent[n] = len(seen)
    assert sent[60] == sent[5], sent

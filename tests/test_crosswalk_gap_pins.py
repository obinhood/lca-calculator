"""A hop pinned to a version no table can answer at is named by its pin and marked.

Reproduced on bd6ba7c. The organisation's own table held fy25, mapping GL 6100 -> U1, and a
person pinned a chain through 6100 to 'fy26' followed by a zero-width space, to 'fy', a
right-to-left override and '26', and to a version 300 characters long. Each was declared
and each hop was unresolved, and the gap named all three "(the organisation's own table, no
version of which answered it; 1 activity)": the pin unnamed, the hop unmarked, and
hops_no_row_can_answer_as_declared 0, so the remedy, register that version, read as one that
closes them. Registering each is refused (400), and a version the organisation retired
takes no rows and is not registered again (409): only re-declaring the chain closes them.

The line freezes no pin. It is read from the hop's own unresolved_reason, in the words
crosswalk_tenant.select_table gives each case, and judged by the rule register_own applies
(crosswalk_tenant.version_text). Each test performs the remedy over HTTP and reads the next
run's pack; each control pins a version the organisation can register.

Each test fails by assertion on the tree before the change.
"""
import json

import pytest

from app.models import EmissionLineItem
from tests.test_crosswalk_gap_hop_names import MARKED, NO_ROW, _decoded
from tests.test_crosswalk_row_attribution import COA, UNSPSC, _add, _table
from tests.test_judgement_attribution import (  # noqa: F401  (client, env: fixtures)
    _gap, _pack, _run, client, env,
)


def _declare(e, version=None, code="6100"):
    hop = {"from_scheme": COA, "from_code": code, "to_scheme": UNSPSC}
    if version is not None:
        hop["table_version"] = version
    r = e.c.post("/activities/crosswalk_chain", headers=e.person,
                 params={"activity_ids": str(e.act)}, json=[hop])
    assert r.status_code == 200, r.text


def _register(e, version):
    return e.c.post("/crosswalks/own", headers=e.admin, json={"source": "our ledger"},
                    params={"from_scheme": COA, "to_scheme": UNSPSC, "table_version": version})


def _hop(gap) -> dict:
    listed = gap.get("unresolved_chart_of_accounts_hops") or {}
    hop, = listed.get("hops") or [{}]
    return {**hop, "count": listed.get("hops_no_row_can_answer_as_declared")}


# The pin declared, the pin as the gap names it, and as it lists it (cut to 64).
PINS = {
    "a pasted zero-width space": ("fy26\u200b", "fy26\\u200b", "fy26\u200b"),
    "a right-to-left override": ("fy\u202e26", "fy\\u202e26", "fy\u202e26"),
    "longer than a version takes": ("v" * 300, "v" * 61 + "...", "v" * 64),
    "the control, a version it can register": ("fy99", "fy99", "fy99"),
}


@pytest.mark.parametrize("case", list(PINS))
def test_a_pin_the_organisation_has_no_version_of_is_named_and_judged(env, case):
    pin, named, listed = PINS[case]
    refused = pin != "fy99"
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, pin)
    gap = _gap(_pack(env, _run(env)))
    why = gap["why_absent"]
    assert why.startswith("OPEN"), why
    assert (f"{COA} 6100 -> {UNSPSC} (the organisation's own table, which has no live "
            f"version {named}; 1 activity{MARKED if refused else ')'}") in why, why
    assert named.endswith("...") or _decoded(named) == pin
    assert all(ch.isprintable() for ch in why), [c for c in why if not c.isprintable()]
    hop = _hop(gap)
    assert (hop.get("pinned_version"), hop.get("no_row_can_answer_as_declared"),
            hop["count"]) == (listed, refused, int(refused)), hop
    assert (f"{NO_ROW} 1 of these hops as declared" in gap["what_would_close_it"]) is refused
    r = _register(env, pin)                         # the remedy's step, asked of the API
    assert r.status_code == (400 if refused else 200), r.text
    if refused:
        assert _gap(_pack(env, _run(env)))["why_absent"].startswith("OPEN")
        _declare(env, "fy25")                       # only re-declaring closes it
    else:
        _add(env, env.person, r.json()["id"], ("6100", "U1"))
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


def test_a_pin_to_a_retired_version_is_named_by_its_pin_and_marked(env):
    """A retired version takes no rows and is not registered again, so no row can answer
    a hop pinned to it as declared: both are asked of the API. Re-declared against a new
    version that maps the code, it closes."""
    xw = _table(env, "fy25")
    _add(env, env.person, xw, ("6100", "U1"))
    _declare(env, "fy25")
    r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.person,
                   json={"reason": "superseded by the FY26 ledger"})
    assert r.status_code == 200, r.text
    gap = _gap(_pack(env, _run(env)))
    hop = _hop(gap)
    assert hop.get("retired_at"), hop
    assert (f"{COA} 6100 -> {UNSPSC} (the organisation's own table, pinned to version fy25, "
            f"which the organisation retired at {hop['retired_at']}; 1 activity{MARKED}") \
        in gap["why_absent"], gap["why_absent"]
    assert (hop.get("pinned_version"), hop.get("no_row_can_answer_as_declared"),
            hop["count"]) == ("fy25", True, 1), hop
    assert _register(env, "fy25").status_code == 409
    assert env.c.post(f"/crosswalks/own/{xw}/mappings", headers=env.person,
                      json=[{"from_code": "6101", "to_code": "U1"}]).status_code == 409
    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))
    _declare(env, "fy26")
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


@pytest.mark.parametrize("pin", ["fy26\u200b", "fy26"], ids=["refused", "control"])
def test_with_no_table_a_pinned_hop_is_named_by_its_pin(env, pin):
    """No table at all: the hop is named with the version it was pinned to, and judged by
    whether the organisation can register a table at that version."""
    refused = pin != "fy26"
    _declare(env, pin)
    gap = _gap(_pack(env, _run(env)))
    named = "fy26\\u200b" if refused else "fy26"
    assert (f"{COA} 6100 -> {UNSPSC} (no table at version {named}; 1 activity"
            f"{MARKED if refused else ')'}") in gap["why_absent"], gap["why_absent"]
    hop = _hop(gap)
    assert (hop.get("pinned_version"), hop.get("no_row_can_answer_as_declared")) == (
        pin, refused), hop
    r = _register(env, pin)
    assert r.status_code == (400 if refused else 200), r.text
    if not refused:
        _add(env, env.person, r.json()["id"], ("6100", "U1"))
        assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


@pytest.mark.parametrize("table", ["every version retired", "none"])
def test_an_unpinned_hop_names_no_pin_and_a_new_version_can_answer_it(env, table):
    """Unpinned, the hop resolves through the newest live version, so registering one
    answers it: no pin is named, and no row can answer it is not said."""
    if table == "every version retired":
        xw = _table(env, "fy25")
        r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.person,
                       json={"reason": "superseded"})
        assert r.status_code == 200, r.text
    _declare(env)
    gap = _gap(_pack(env, _run(env)))
    hop = _hop(gap)
    assert ("pinned_version" in hop, hop.get("pinned_version"),
            hop.get("no_row_can_answer_as_declared"), hop["count"]) == (True, None, False, 0), hop
    assert MARKED not in gap["why_absent"], gap["why_absent"]
    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


def test_a_pin_to_a_retired_version_on_a_line_frozen_before_retirements_were_keyed(env):
    """xw-v3 and xw-v4 froze a retirement in the reason alone, naming who retired it, and
    no retired_at. The pin is still read from that reason, named, and marked; who retired
    it is never echoed."""
    xw = _table(env, "fy25")
    _add(env, env.person, xw, ("6100", "U1"))
    _declare(env, "fy25")
    r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.person,
                   json={"reason": "superseded by the FY26 ledger"})
    assert r.status_code == 200, r.text
    run_id = _run(env)
    s = env.Session()
    for li in s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id):
        d = json.loads(li.details)
        for h in (d.get("crosswalk") or {}).get("hops") or []:
            at = h.pop("retired_at", None)
            for k in ("retired_actor", "retired_actor_user_id", "retirement_reason"):
                h.pop(k, None)
            if at:
                h["unresolved_reason"] = (
                    f"version 'fy25' of this organisation's own {COA} -> {UNSPSC} table was "
                    f"retired at {at} by user:preparer@a.test: superseded by the FY26 "
                    f"ledger. A retired table answers no new lookup and no other table is "
                    f"substituted: pin a live version")
        li.details = json.dumps(d)
    s.commit(); s.close()
    gap = _gap(_pack(env, run_id))
    why = gap["why_absent"]
    assert (f"{COA} 6100 -> {UNSPSC} (the organisation's own table, which has no live "
            f"version fy25; 1 activity{MARKED}") in why, why
    assert "preparer@a.test" not in why and "superseded" not in why, why
    hop = _hop(gap)
    assert (hop.get("pinned_version"), hop.get("no_row_can_answer_as_declared"),
            hop["count"]) == ("fy25", True, 1), hop

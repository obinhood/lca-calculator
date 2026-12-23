"""The reviewer-identity gap never reads CLOSED over a chart-of-accounts hop no row answered.

Reproduced on 9671389: a person added GL 6100 -> U1 to the organisation's own table and
declared a chain through GL 6999, which no row maps. The hop was unresolved, the run's
frozen statement counted it (`activities_with_an_unresolved_chart_of_accounts_hop: 1`), and
the pack's gap read "CLOSED, and measured on this run: all 1 judgements it rests on ... name
the INDIVIDUAL", with "Already closed." as its remedy: a gate passing over an absent row.

Now it reads OPEN, names each such hop and says what closes it, and each test below that
follows the remedy performs every step it names, as the tenant would, and reads the pack of
the next run. A line frozen before hops named why they failed (xw-v1), a statement frozen
before crosswalk rows were counted (attr-v3) and a declared chain that could not be read
are not read as resolved either. The words are inside the pack's content_hash, so they ship
under a new PACK_VERSION; a run on no such hop renders exactly as it did.

Written to FAIL by assertion on the tree before the change: the gap's new key is read with
`.get()`, and nothing new is imported at the top.
"""
import hashlib
import json

import pytest

from app.models import ActivityRecord, EmissionLineItem
from app.services import attribution_crosswalk
from app.services.attribution_crosswalk import gap_clauses
from app.services.evidence_pack import PACK_VERSION, _identity_gap
from tests.test_crosswalk_row_attribution import (
    COA, UNSPSC, XW, _add, _hops, _rec, _refreeze_as_before, _statement, _table,
)
from tests.test_judgement_attribution import (  # noqa: F401  (client, env: fixtures)
    PERSON, _gap, _own, _pack, _run, client, env,
)

# Each step a tenant must take, as the remedy names it.
STEPS = ("under their own credential", "add the row it needs",
         "register one holding every row the chains need",
         "re-declare any chain pinned to another version against it, or unpin it",
         "re-declare the chain naming a code and version that table maps", "recompute")


def _declare(e, who, aid, code, version=None):
    hop = {"from_scheme": COA, "from_code": code, "to_scheme": UNSPSC}
    if version:
        hop["table_version"] = version
    r = e.c.post("/activities/crosswalk_chain", headers=who,
                 params={"activity_ids": str(aid)}, json=[hop])
    assert r.status_code == 200, r.text


def _unresolved(e, code="6999", version=None):
    """A person's row for GL 6100 and a person's chain through `code`: every judgement the
    run rests on is a person's, so the hop alone decides the gap. Returns the table."""
    xw = _table(e, "fy25")
    _add(e, e.person, xw, ("6100", "U1"))
    _declare(e, e.person, e.act, code, version)
    return xw


def _listed(gap) -> dict:
    return gap.get("unresolved_chart_of_accounts_hops") or {}


def _reasons(e, run_id, aid):
    return [h.get("unresolved_reason") for h in _hops(e, run_id, aid)]


# --- the gap: open, naming the hop ------------------------------------------------------------

def test_a_hop_no_row_answered_keeps_the_gap_open_and_names_it(env):
    xw = _unresolved(env)
    run_id = _run(env)
    assert "has no entry" in (_reasons(env, run_id, env.act)[0] or "")      # the setup
    gap = _gap(_pack(env, run_id))
    why = gap["why_absent"]
    assert why.startswith("OPEN"), why
    assert (f"{COA} 6999 -> {UNSPSC} (the organisation's own table {xw}, version fy25; "
            f"1 activity)") in why, why
    assert "resolved to no row" in why and "an absent row is not an attributed one" in why
    assert [s for s in STEPS if s not in gap["what_would_close_it"]] == [], \
        gap["what_would_close_it"]
    listed = _listed(gap)
    assert (listed.get("activities"), listed.get("hop_count")) == (1, 1), listed
    assert [(h.get("from_code"), h.get("table_id"), h.get("activities"))
            for h in listed.get("hops") or []] == [("6999", xw, 1)]
    # The gap and the run's frozen statement count the same activities.
    assert (_rec(_statement(env, run_id)) or {}).get(
        "activities_with_an_unresolved_chart_of_accounts_hop") == listed["activities"]


def test_the_control_the_same_run_through_a_code_the_table_maps_is_closed(env):
    """Only the declared code differs from the run above: its hop resolves, and the gap
    reads CLOSED, with nothing about unresolved hops."""
    _unresolved(env, code="6100")
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    assert "unresolved_chart_of_accounts_hops" not in gap
    assert "resolved to no row" not in gap["why_absent"]


def test_hops_are_named_once_each_with_the_activities_resting_on_them(env, monkeypatch):
    """Two activities on one unresolved hop are one hop on two activities; past the cap,
    the rest are counted, never dropped."""
    monkeypatch.setattr(attribution_crosswalk, "MAX_NAMED_UNRESOLVED_HOPS", 1, raising=False)
    _unresolved(env)
    second, third = _own(env, source_file="second.csv"), _own(env, source_file="third.csv")
    _declare(env, env.person, second, "6999")
    _declare(env, env.person, third, "6998")
    gap = _gap(_pack(env, _run(env)))
    listed = _listed(gap)
    assert (listed.get("activities"), listed.get("hop_count")) == (3, 2), listed
    assert [(h["from_code"], h["activities"]) for h in listed.get("hops") or []] == [
        ("6999", 2)]
    assert "3 activities in this run rest on" in gap["why_absent"], gap["why_absent"]
    assert "2 activities); and 1 more hop" in gap["why_absent"], gap["why_absent"]


def test_the_control_an_unresolved_platform_hop_is_no_judgement_of_the_tenants(env):
    """The cause varied: the hop no row answered is a platform concordance's, not the
    chart of accounts', so no judgement of the tenant's is missing and the gap closes."""
    r = env.c.post("/activities/crosswalk_chain", headers=env.person,
                   params={"activity_ids": str(env.act)},
                   json=[{"from_scheme": "ISIC", "from_code": "9999", "to_scheme": "NAICS"}])
    assert r.status_code == 200, r.text
    run_id = _run(env)
    assert _reasons(env, run_id, env.act)[0]                                # the setup
    gap = _gap(_pack(env, run_id))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    assert "unresolved_chart_of_accounts_hops" not in gap


# --- the remedy, performed ---------------------------------------------------------------------

@pytest.mark.parametrize("step", ["add the row", "re-declare a mapped code", "nothing"])
def test_following_the_remedy_closes_the_gap_and_doing_nothing_does_not(env, step):
    xw = _unresolved(env)
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("OPEN")
    if step == "add the row":
        _add(env, env.person, xw, ("6999", "U2"))       # to the version it resolves against
    elif step == "re-declare a mapped code":
        _declare(env, env.person, env.act, "6100")
    run_id = _run(env)                                  # recomputed
    gap = _gap(_pack(env, run_id))
    expect = "OPEN" if step == "nothing" else "CLOSED"
    assert gap["why_absent"].startswith(expect), gap["why_absent"]
    reason, = _reasons(env, run_id, env.act)
    assert (reason is None) is (step != "nothing"), reason


@pytest.mark.parametrize("re_declare", [True, False], ids=["every-step", "control"])
def test_a_chain_pinned_to_a_retired_version_closes_only_once_re_declared(env, re_declare):
    """A retired version takes no rows: register one holding every row the chains need,
    and re-declare the pinned chain against it. The control registers it and stops."""
    old = _unresolved(env, code="6100", version="fy25")
    r = env.c.post(f"/crosswalks/own/{old}/retire", headers=env.person,
                   json={"reason": "superseded by the FY26 ledger"})
    assert r.status_code == 200, r.text
    run_id = _run(env)
    assert "was retired" in (_reasons(env, run_id, env.act)[0] or "")
    assert _gap(_pack(env, run_id))["why_absent"].startswith("OPEN")
    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))
    if re_declare:
        _declare(env, env.person, env.act, "6100", "fy26")
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("CLOSED" if re_declare else "OPEN"), \
        gap["why_absent"]


@pytest.mark.parametrize("pin", ["retired", "control-missing"])
def test_a_pin_to_a_retired_version_is_named_so_never_as_a_mapping_never_made(env, pin):
    """A person mapped GL 6100 in fy25 and pinned the chain to it; then fy25 was retired.
    The mapping was made, in a version that answers no new lookup, and the line froze the
    retirement: the gap names the hop as pinned to that version, which the organisation
    retired, and says no judgement was applied, never that none was made. The control pins
    a version that does not exist, which froze no retirement."""
    xw = _unresolved(env, code="6100", version="fy25" if pin == "retired" else "fy99")
    if pin == "retired":
        r = env.c.post(f"/crosswalks/own/{xw}/retire", headers=env.person,
                       json={"reason": "superseded by the FY26 ledger"})
        assert r.status_code == 200, r.text
    gap = _gap(_pack(env, _run(env)))
    why, retired = gap["why_absent"], "pinned to version fy25, which the organisation retired at "
    assert why.startswith("OPEN"), why
    assert "never made" not in why and "was applied to it" in why, why
    hop, = _listed(gap).get("hops") or [{}]
    if pin == "retired":
        assert f"{COA} 6100 -> {UNSPSC} (the organisation's own table, {retired}" in why, why
        assert hop.get("retired_at") and hop["retired_at"] in why, hop
        assert "superseded" not in why, why          # the reason is narrative: never echoed
    else:
        assert retired not in why and hop.get("retired_at", "absent") is None, (why, hop)
        assert (f"{COA} 6100 -> {UNSPSC} (the organisation's own table, which has no live "
                f"version fy99; 1 activity)") in why, why


def test_with_no_table_at_all_registering_one_with_the_row_closes_it(env):
    _declare(env, env.person, env.act, "6100")
    run_id = _run(env)
    gap = _gap(_pack(env, run_id))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert f"{COA} 6100 -> {UNSPSC} (no table; 1 activity)" in gap["why_absent"]
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


def test_a_filed_run_keeps_its_verdict_and_stamp_after_the_remedy(env):
    """What the gap says is read from what the run froze: adding the row afterwards leaves
    the filed run's gap and content_hash alone, and the NEXT run closes."""
    xw = _unresolved(env)
    run_id = _run(env)
    before = _pack(env, run_id)
    _add(env, env.person, xw, ("6999", "U2"))
    after = _pack(env, run_id)
    assert _gap(after) == _gap(before)
    assert _gap(after)["why_absent"].startswith("OPEN"), _gap(after)["why_absent"]
    assert after["pack"]["content_hash"] == before["pack"]["content_hash"]
    assert _gap(_pack(env, _run(env)))["why_absent"].startswith("CLOSED")


# --- lines and statements frozen before ------------------------------------------------------

def test_a_statement_frozen_before_rows_were_counted_is_not_closed_over_the_hop(env):
    """attr-v3 carries no crosswalk record, so the count is read from the run's lines."""
    _unresolved(env)
    run_id = _run(env)
    _refreeze_as_before(env, run_id)
    assert _rec(_statement(env, run_id)) is None
    gap = _gap(_pack(env, run_id))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert _listed(gap).get("activities") == 1


def _as_xw_v1(e, run_id):
    """A line as crosswalk xw-v1 froze it: no owner, table id or unresolved_reason on a
    hop, and an unresolved hop's schemes and code frozen as null; the chain listed each
    unresolved hop's schemes, in order, under `unresolved_hops`."""
    s = e.Session()
    for li in s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id):
        d = json.loads(li.details)
        xw = d.get("crosswalk")
        if not xw:
            continue
        xw["version"] = "xw-v1"
        for h in xw["hops"]:
            for k in ("table_owner", "table_id", "answering_rows", "answering_rows_cut",
                      "answering_rows_note"):
                h.pop(k, None)
            if h.pop("unresolved_reason") is not None:
                h.update(from_scheme=None, from_code=None, to_scheme=None, cardinality=0)
        li.details = json.dumps(d)
    s.commit(); s.close()


@pytest.mark.parametrize("chain", ["unresolved", "control-resolved", "control-platform"])
def test_a_line_frozen_before_hops_said_why_they_failed_is_not_read_as_resolved(env, chain):
    """Its hop carries no unresolved_reason at all; only its frozen cardinality, 0, and
    the chain's own list say it failed. One control is the same rewrite of a hop that
    resolved (cardinality 1); the other, of an unresolved platform hop (ISIC -> NAICS),
    whose schemes, frozen as null, only the chain's list still names. Both close."""
    _unresolved(env, code="6100" if chain == "control-resolved" else "6999")
    if chain == "control-platform":
        r = env.c.post("/activities/crosswalk_chain", headers=env.person,
                       params={"activity_ids": str(env.act)},
                       json=[{"from_scheme": "ISIC", "from_code": "9999", "to_scheme": "NAICS"}])
        assert r.status_code == 200, r.text
    run_id = _run(env)
    _refreeze_as_before(env, run_id)
    _as_xw_v1(env, run_id)
    assert all("unresolved_reason" not in h for h in _hops(env, run_id, env.act))
    gap = _gap(_pack(env, run_id))
    if chain != "unresolved":
        assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
        return
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert f"{COA} -> {UNSPSC} (version fy25; 1 activity)" in gap["why_absent"], \
        gap["why_absent"]
    # Its code was frozen as null and its pin is named nowhere: whether a row can answer
    # it is unknown, which is not read as "a row can", and so is the count of such hops.
    listed = _listed(gap)
    hop, = listed.get("hops") or [{}]
    assert ("no_row_can_answer_as_declared" in hop,
            hop.get("no_row_can_answer_as_declared")) == (True, None), hop
    assert ("hops_no_row_can_answer_as_declared" in listed,
            listed.get("hops_no_row_can_answer_as_declared"),
            listed.get("hops_known_no_row_can_answer_as_declared")) == (True, None, 0), listed
    unknown = "Whether a row can answer 1 of these hops as declared cannot be determined"
    assert unknown in (listed.get("hops_no_row_can_answer_as_declared_unknown_reason") or ""), \
        listed
    assert unknown in gap["why_absent"], gap["why_absent"]
    assert "No row can answer" not in gap["what_would_close_it"], gap["what_would_close_it"]


def _store_as_the_person(e, chain, aid=None):
    """A chain stored before declaration checked it, declared by the person."""
    s = e.Session()
    a = s.get(ActivityRecord, aid or e.act)
    a.crosswalk_chain = json.dumps(chain)
    a.crosswalk_chain_actor, a.crosswalk_chain_actor_user_id = f"user:{PERSON}", e.person_uid
    a.crosswalk_chain_declared_at = "2026-12-01T00:00:00"
    s.commit(); s.close()


@pytest.mark.parametrize("readable", [False, True], ids=["unreadable", "control-readable"])
def test_a_declared_chain_that_could_not_be_read_is_not_read_as_resolved(env, readable):
    """The hop sent as a JSON number, as before declarations were checked: the line can
    say only that the chain could not be read, so whether it rests on a chart-of-accounts
    hop no row answered is unknown — never a no. The control stores it readable."""
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"))
    code = "6100" if readable else 6100
    _store_as_the_person(env, [{"from_scheme": COA, "from_code": code, "to_scheme": UNSPSC}])
    gap = _gap(_pack(env, _run(env)))
    if readable:
        assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
        return
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "could not be read" in gap["why_absent"], gap["why_absent"]
    assert _listed(gap).get("activities_whose_chain_could_not_be_read") == 1
    assert "re-declare each chain that could not be read" in gap["what_would_close_it"]


def test_the_lines_never_count_fewer_hops_no_row_answered_than_the_statement_froze(env):
    """Statement and lines are frozen together from the same lines, so they agree; were
    they to disagree, the larger count is read. Here the line's hop is rewritten as
    resolved after the statement counted it, and another line's chain could not be read,
    so the lines alone would say that no activity rests on a hop no row answered."""
    _unresolved(env)
    _store_as_the_person(env, [{"from_scheme": COA, "from_code": 6100, "to_scheme": UNSPSC}],
                         _own(env, source_file="second.csv"))
    run_id = _run(env)
    s = env.Session()
    lines = s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id,
                                             EmissionLineItem.activity_id == env.act).all()
    for li in lines:                                    # each of the activity's lines
        d = json.loads(li.details)
        d["crosswalk"]["hops"][0].update(unresolved_reason=None, cardinality=1)
        li.details = json.dumps(d)
    s.commit(); s.close()
    assert lines and _reasons(env, run_id, env.act) == [None]
    gap = _gap(_pack(env, run_id))
    assert "1 activity in this run rests on a chart-of-accounts hop" in gap["why_absent"], \
        gap["why_absent"]
    assert _listed(gap).get("activities") == 1


# --- the statement alone, as frozen ------------------------------------------------------------

def test_the_frozen_statement_alone_never_reads_closed_or_not_applicable_over_the_count(env):
    """Rendered from the statement with no lines to read, the count it froze keeps the
    gap open; with no other judgement counted, it is not 'nothing to attribute' either."""
    _unresolved(env)
    st = _statement(env, _run(env))
    gap = _identity_gap(st)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "1 activity in this run rests on a chart-of-accounts hop" in gap["why_absent"]
    bare = {**st, "judgements": 0, "by_a_named_person": 0, "attributed": 0,
            "by_record": [r for r in st["by_record"] if r["record"] == XW]}
    assert _identity_gap(bare)["why_absent"].startswith("OPEN")


# --- the pack's stamp --------------------------------------------------------------------------

def test_the_gap_over_an_unresolved_hop_ships_under_a_new_pack_version(env):
    _unresolved(env)
    body = _pack(env, _run(env))
    assert body["pack"]["pack_version"] == PACK_VERSION
    assert PACK_VERSION not in ("evp-v9", "evp-v10"), PACK_VERSION


# The words the gap gives unresolved hops and unreadable chains, under the PACK_VERSION that
# ships them. A change to them is a new stamp and a new line here. (evp-v11's line changed
# before it shipped: retired pins, escaped and cut text, hops no row can answer, the pin
# each such hop names, and a count no line says is null.)
_UNRESOLVED_CLAUSES_BY_PACK_VERSION = {
    "evp-v11": "f2f87e3bc756c6cc3187905e24852c265f4ecaeea2b9d7ca48c9b8640ffc59af",
    # evp-v12 moved section 8 (the pedigree compilation of its bands), not these words.
    "evp-v12": "f2f87e3bc756c6cc3187905e24852c265f4ecaeea2b9d7ca48c9b8640ffc59af",
    # Unchanged: evp-v13 moved the Scope 3 and boundary gates, not these words.
    "evp-v13": "f2f87e3bc756c6cc3187905e24852c265f4ecaeea2b9d7ca48c9b8640ffc59af",
}


def _listed_hop(code, to=UNSPSC, owner=None, table_id=None, version=None, retired=None,
                pinned=None, **extra):
    return {"from_code": code, "to_scheme": to, "table_owner": owner, "table_id": table_id,
            "table_version": version, "retired_at": retired, "pinned_version": pinned,
            "activities": 1, "no_row_can_answer_as_declared": False, **extra}


def test_the_unresolved_clauses_of_the_gap_change_only_with_the_pack_version():
    from app.services.crosswalk_answerable import counted   # the count, as the gap takes it
    lines = {"activities": 6, "hop_count": 7, "activities_whose_chain_could_not_be_read": 1,
             **counted([False, None, True, True, True, True, False]),
             "hops": [_listed_hop("6999", owner="organisation", table_id=3, version="fy25"),
                      _listed_hop(None, no_row_can_answer_as_declared=None),
                      _listed_hop("6100", owner="organisation", retired="2026-12-01T00:00:00",
                                  pinned="fy25", no_row_can_answer_as_declared=True),
                      _listed_hop("6100\u200b" + "7" * 59, to="UNSPSCX",
                                  cut={"from_code": 5000}, no_row_can_answer_as_declared=True),
                      _listed_hop("6100", owner="organisation", pinned="fy26\u200b",
                                  no_row_can_answer_as_declared=True),
                      _listed_hop("6100", pinned="v" * 64, cut={"pinned_version": 300},
                                  no_row_can_answer_as_declared=True)]}
    rec = {"record": XW, "judgements": 0, "by_a_named_person": 0,
           "activities_with_an_unresolved_chart_of_accounts_hop": 1}
    alone = gap_clauses({"by_record": [rec]}, None)
    assert "rests on a chart-of-accounts hop" in alone["why"], alone
    rendered = [alone, gap_clauses({"by_record": [rec]}, None, lines)]
    digest = hashlib.sha256(json.dumps(rendered, sort_keys=True).encode()).hexdigest()
    assert _UNRESOLVED_CLAUSES_BY_PACK_VERSION.get(PACK_VERSION) == digest, (
        PACK_VERSION, digest, rendered)

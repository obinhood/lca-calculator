"""The remedy the reviewer-identity gap gives for crosswalk rows naming no person, performed.

Reproduced on 06516aa, where it read "Add those chart-of-accounts mappings again under a
person's own credential, as a new version of the table (rows are add-only), and recompute":

  * a chain PINNED to the old version still resolves through the shared key's row, so
    doing exactly that leaves the gap OPEN;
  * with two unpinned chains, only one resting on the shared key's rows, adding "those"
    rows alone to a new version leaves the other chain unresolved: unpinned hops take the
    newest version, which lacks its row.

The remedy now names every step, and each test below performs every step it names, as
the tenant would, and reads the pack the next run gives. Its words are inside the pack's
content_hash, as is the NOT MEASURED reading #149 gave a statement frozen before rows were
counted (attr-v3) over the organisation's own rows, which moved the hash of an unchanged
run under the same evp-v9 stamp: both ship under a new PACK_VERSION.
"""
import hashlib
import json
import re

import pytest

from app.models import CalculationRun
from app.services.attribution import freeze_statement
from app.services.attribution_crosswalk import gap_clauses
from app.services.evidence_pack import PACK_VERSION, _identity_gap
from tests.test_crosswalk_row_attribution import (
    COA, UNSPSC, XW, _add, _hops, _rec, _refreeze_as_before, _statement, _strip_row_authors,
    _table,
)
from tests.test_judgement_attribution import (  # noqa: F401  (client, env: fixtures)
    _gap, _own, _pack, _run, client, env,
)

# Each step a tenant must take, as the remedy names it.
STEPS = ("Register a new version of the table", "under a person's own credential",
         "every row the chains need", "re-declare any chain pinned to the old version",
         "or unpin it", "recompute")


def _declare(e, who, aid, code, version=None):
    hop = {"from_scheme": COA, "from_code": code, "to_scheme": UNSPSC}
    if version:
        hop["table_version"] = version
    r = e.c.post("/activities/crosswalk_chain", headers=who,
                 params={"activity_ids": str(aid)}, json=[hop])
    assert r.status_code == 200, r.text


def _read(e, run_id, aids):
    """The run's reviewer-identity gap, and why each activity's hop is unresolved (None)."""
    return _gap(_pack(e, run_id)), {
        aid: [h.get("unresolved_reason") for h in _hops(e, run_id, aid)] for aid in aids}


def _open_naming_every_step(e, aids):
    gap, reasons = _read(e, _run(e), aids)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert all(r == [None] for r in reasons.values()), reasons
    remedy = gap["what_would_close_it"]
    assert [s for s in STEPS if s not in remedy] == [], remedy
    return remedy


# --- (a) a chain pinned to the version the shared key's row is in -----------------------------

@pytest.mark.parametrize("pin", ["fy26", None], ids=["re-pinned", "unpinned"])
def test_every_step_of_the_remedy_closes_a_chain_pinned_to_the_old_version(env, pin):
    _add(env, env.admin, _table(env, "fy25"), ("6100", "U1"))      # the shared key's row
    _declare(env, env.person, env.act, "6100", "fy25")             # a person's pinned chain
    _open_naming_every_step(env, [env.act])

    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))     # new version, a person
    _declare(env, env.person, env.act, "6100", pin)                # re-declared, or unpinned
    gap, reasons = _read(env, _run(env), [env.act])                # recomputed
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    assert reasons == {env.act: [None]}


def test_without_re_declaring_it_the_pinned_chain_keeps_the_shared_keys_row(env):
    """The control: every step but re-declaring, which is all the remedy used to name. The
    hop still resolves through fy25, the shared key's row, and the run stays OPEN."""
    _add(env, env.admin, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, env.person, env.act, "6100", "fy25")
    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))
    run_id = _run(env)
    gap, reasons = _read(env, run_id, [env.act])
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert reasons == {env.act: [None]} and _hops(env, run_id, env.act)[0][
        "table_version"] == "fy25"


# --- (b) two unpinned chains, only one resting on the shared key's rows ----------------------

def _two_unpinned(e):
    old = _table(e, "fy25")
    _add(e, e.admin, old, ("6100", "U1"))                          # the shared key's row
    _add(e, e.person, old, ("6200", "U3"))                         # a person's
    second = _own(e, source_file="second.csv")
    _declare(e, e.person, e.act, "6100")
    _declare(e, e.person, second, "6200")
    return [e.act, second]


def test_every_step_of_the_remedy_closes_two_unpinned_chains_and_leaves_none_unresolved(env):
    aids = _two_unpinned(env)
    _open_naming_every_step(env, aids)

    # Every row the chains need, by a person, in a new version; no chain is pinned.
    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"), ("6200", "U3"))
    run_id = _run(env)
    gap, reasons = _read(env, run_id, aids)
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    assert reasons == {aid: [None] for aid in aids}
    assert (_rec(_statement(env, run_id)) or {}).get(
        "activities_with_an_unresolved_chart_of_accounts_hop") == 0


def test_re_adding_only_the_shared_keys_rows_leaves_the_other_chain_unresolved(env):
    """The control, the old remedy taken at its word: only "those" rows again, by a person,
    as a new version. The unpinned 6200 hop now takes fy26, which has no row for it."""
    aids = _two_unpinned(env)
    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))
    run_id = _run(env)
    _, reasons = _read(env, run_id, aids)
    assert reasons[aids[0]] == [None] and "has no entry" in (reasons[aids[1]][0] or "")
    assert (_rec(_statement(env, run_id)) or {}).get(
        "activities_with_an_unresolved_chart_of_accounts_hop") == 1


# --- (c) the sibling: a hop cut at the frozen cap, its chain pinned ------------------------

CUT_STEPS = ("a new version of the table", "every account code the chains need",
             "at most 1 codes", "under a person's own credential",
             "any chain pinned to the old version re-declared against the new version",
             "or unpinned", "recompute")


@pytest.mark.parametrize("re_declare", [True, False], ids=["every-step", "control"])
def test_every_step_of_the_cut_remedy_closes_a_pinned_chain(env, monkeypatch, re_declare):
    """Every row a person's, but more per code than a run freezes (the cap, 1 here): the
    rows beyond it name no one. No recompute can close that, and nor can a new version a
    chain pinned to the old one never reaches. The control skips re-declaring it."""
    from app.services import attribution_crosswalk
    monkeypatch.setattr(attribution_crosswalk, "MAX_FROZEN_ROWS_PER_HOP", 1)
    _add(env, env.person, _table(env, "fy25"), ("6100", "U1"), ("6100", "U2"))
    _declare(env, env.person, env.act, "6100", "fy25")
    gap, _ = _read(env, _run(env), [env.act])
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    remedy = gap["what_would_close_it"]
    assert [s for s in CUT_STEPS if s not in remedy] == [], remedy

    _add(env, env.person, _table(env, "fy26"), ("6100", "U1"))
    if re_declare:
        _declare(env, env.person, env.act, "6100", "fy26")
    gap, reasons = _read(env, _run(env), [env.act])
    assert gap["why_absent"].startswith("CLOSED" if re_declare else "OPEN"), \
        gap["why_absent"]
    assert reasons == {env.act: [None]}


# --- (d) what a recompute freezes: who added each row, up to the cap per hop -----------------
#
# Three remedies promised the next run "freezes who added each row", while the cut remedy
# printed beside one of them said a run freezes no more than the cap per hop: followed
# alone over a hop answered by more, the gap stayed OPEN. A fourth, for a run with no
# frozen statement, promised it "freezes who made each judgement". Each claim states the
# cap, and the cap it states is the one the run applies (1 here).

def _impersonal_and_cut(e):
    xw = _table(e, "fy25")
    _add(e, e.admin, xw, ("6100", "U1"))                          # the shared key's row
    _add(e, e.person, xw, ("6100", "U2"))                         # a person's
    _declare(e, e.person, e.act, "6100", "fy25")
    return _run(e)


def _frozen_before_row_authors(e):
    """Its statement frozen over lines that predate row authors."""
    _add(e, e.person, _table(e, "fy25"), ("6100", "U1"), ("6100", "U2"))
    _declare(e, e.person, e.act, "6100")
    run_id = _run(e)
    _strip_row_authors(e, run_id)
    s = e.Session()
    run = s.get(CalculationRun, run_id)
    run.attribution_statement = json.dumps(freeze_statement(s, run, "2026-12-22T00:00:00"))
    s.commit(); s.close()
    return run_id


def _not_measured(e):
    """An attr-v3 statement over the shared key's own-table rows."""
    _add(e, e.admin, _table(e, "fy25"), ("6100", "U1"), ("6100", "U2"))
    _declare(e, e.person, e.act, "6100")
    run_id = _run(e)
    _refreeze_as_before(e, run_id)
    return run_id


def _no_statement(e):
    """A run computed before the judgements it rests on were frozen onto it."""
    _add(e, e.person, _table(e, "fy25"), ("6100", "U1"), ("6100", "U2"))
    _declare(e, e.person, e.act, "6100")
    run_id = _run(e)
    s = e.Session()
    s.get(CalculationRun, run_id).attribution_statement = None
    s.commit(); s.close()
    return run_id


@pytest.mark.parametrize("make", [_impersonal_and_cut, _frozen_before_row_authors,
                                  _not_measured, _no_statement],
                         ids=["impersonal", "before", "not-measured", "no-statement"])
def test_each_remedy_that_says_a_recompute_freezes_who_added_each_row_states_the_cap(
        env, monkeypatch, make):
    from app.services import attribution_crosswalk
    monkeypatch.setattr(attribution_crosswalk, "MAX_FROZEN_ROWS_PER_HOP", 1)
    remedy = _gap(_pack(env, make(env)))["what_would_close_it"]
    claims = re.findall(r"freezes who (?:added|made) each[^.]*\.", remedy)
    assert len(claims) == 1, remedy
    assert [c for c in claims if not re.search(r"up to 1 per hop\)?\.$", c)] == [], remedy
    # What the claim says is what a recompute does: of the two rows answering the hop, it
    # freezes who added one, the cap, and says it cut the other.
    hop, = _hops(env, _run(env), env.act)
    assert (len(hop["answering_rows"]), hop["cardinality"], hop["answering_rows_cut"]) == (
        1, 2, True)


# --- the pack's stamp ------------------------------------------------------------------------

def test_a_statement_frozen_before_rows_were_counted_reads_not_measured_under_a_new_stamp(
        env):
    """#149's reading of an attr-v3 statement over the shared key's own-table rows, served
    by the pack: NOT MEASURED, where the statement alone reads CLOSED. That is inside the
    content_hash of a run nobody changed, so the stamp that hash is filed under moved."""
    _add(env, env.admin, _table(env, "fy25"), ("6100", "U1"))
    _declare(env, env.person, env.act, "6100")
    run_id = _run(env)
    _refreeze_as_before(env, run_id)
    body = _pack(env, run_id)
    gap = _gap(body)
    assert "NOT MEASURED for this run" in gap["why_absent"], gap["why_absent"]
    assert body["pack"]["pack_version"] == PACK_VERSION
    assert PACK_VERSION != "evp-v9"


# The words gap_clauses gives fixed records, and the remedy for a run with no frozen
# statement, under the PACK_VERSION that ships them. They are inside the content_hash of an
# unchanged run, so a change to them is a new stamp and a new line here, never an edit to
# the line of a stamp that has shipped.
_CLAUSES_BY_PACK_VERSION = {
    "evp-v10": "0453ab3ad9f5422a05e57c14da50a1cb72b1186c5bd12674f648750c810f7768",
    # Unchanged: none of these inputs rests on a hop no row answered.
    "evp-v11": "0453ab3ad9f5422a05e57c14da50a1cb72b1186c5bd12674f648750c810f7768",
    # evp-v12 moved section 8 (the pedigree compilation of its bands), not these words.
    "evp-v12": "0453ab3ad9f5422a05e57c14da50a1cb72b1186c5bd12674f648750c810f7768",
    # Unchanged: evp-v13 moved the Scope 3 and boundary gates, not these words.
    "evp-v13": "0453ab3ad9f5422a05e57c14da50a1cb72b1186c5bd12674f648750c810f7768",
}


def test_the_crosswalk_clauses_of_the_gap_change_only_with_the_pack_version():
    def rec(**counts):
        return {"record": XW, "judgements": 4, "by_a_named_person": 1, **counts}
    rendered = [
        gap_clauses({"by_record": [rec(by_an_impersonal_credential=2, by_the_engine=1)]},
                    None),
        gap_clauses({"by_record": [rec(no_actor_recorded=3, rows_without_a_frozen_author=3,
                                       rows_beyond_the_frozen_cap=1,
                                       rows_without_a_frozen_author_why="w")]}, None),
        gap_clauses({"by_record": []}, {"record": XW, "hops": 1, "rows": 2, "why": "nm"}),
        _identity_gap(None)["what_would_close_it"],
    ]
    digest = hashlib.sha256(json.dumps(rendered, sort_keys=True).encode()).hexdigest()
    assert _CLAUSES_BY_PACK_VERSION.get(PACK_VERSION) == digest, (PACK_VERSION, rendered)

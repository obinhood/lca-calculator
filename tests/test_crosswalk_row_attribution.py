"""Who added the rows of a tenant's own chart-of-accounts crosswalk: counted, frozen, reported.

#145 let an organisation register its own CHART_OF_ACCOUNTS -> UNSPSC table, and each row
records who added it: a preparer judgement ("GL 6100 maps to UNSPSC 44121600"). A declared
chain's chart-of-accounts hop resolves through those rows and the line froze which TABLE
answered, but the reviewer-identity measure counted none of the rows. A run whose line
rested on a row the shared organisation key added therefore read CLOSED, "all 1
judgements it rests on ... name the INDIVIDUAL", and the live measure said nothing either.

Each row is now a judgement (`crosswalk_mapping`): live, every row of the organisation's
own tables; on a run, the rows that answered its lines' hops, frozen onto those hops at
calculation and read back from the lines. Platform tables are reference data and never
count; another tenant's rows never reach a run or a count.

Written to FAIL on a tree without the change, not to error: new keys and the new record
are read with `.get()`, and the new module is imported only inside the test that needs it.
"""
import json

import pytest

from app.models import CalculationRun, CrosswalkMapping, EmissionLineItem
from app.services.attribution import (
    RECORDS, freeze_statement, judgement_attribution, run_statement,
)
from app.services.crosswalk import add_mappings, register
from app.services.evidence_pack import _identity_gap
from tests.test_judgement_attribution import (  # noqa: F401  (client, env, other: fixtures)
    PERSON, _gap, _pack, _run, client, env, other,
)

XW = "crosswalk_mapping"
COA, UNSPSC = "CHART_OF_ACCOUNTS", "UNSPSC"
LABEL = "rows of the organisation's own chart-of-accounts crosswalks"
KINDS = ("judgements", "by_a_named_person", "by_an_impersonal_credential", "by_the_engine",
         "no_actor_recorded")


# --- helpers -------------------------------------------------------------------------------

def _table(e, version="fy25"):
    """The organisation's own table, registered with its key: a table is not a row."""
    r = e.c.post("/crosswalks/own", headers=e.admin, params={
        "from_scheme": COA, "to_scheme": UNSPSC, "table_version": version},
        json={"source": "our ledger"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _add(e, who, xw, *pairs):
    r = e.c.post(f"/crosswalks/own/{xw}/mappings", headers=who,
                 json=[{"from_code": f, "to_code": t} for f, t in pairs])
    assert r.status_code == 200 and r.json()["added"] == len(pairs), r.text


def _chain(e, who, aid, code="6100", frm=COA, to=UNSPSC):
    r = e.c.post("/activities/crosswalk_chain", headers=who, params={"activity_ids": str(aid)},
                 json=[{"from_scheme": frm, "from_code": code, "to_scheme": to}])
    assert r.status_code == 200, r.text


def _rec(att):
    """The crosswalk-row record of a statement, or None where it is not counted."""
    return {r["record"]: r for r in (att or {}).get("by_record") or []}.get(XW)


def _counts(rec):
    return tuple((rec or {}).get(k) for k in KINDS)


def _statement(e, run_id):
    s = e.Session()
    try:
        return run_statement(s.get(CalculationRun, run_id))
    finally:
        s.close()


def _hops(e, run_id, aid):
    s = e.Session()
    try:
        li = s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id,
                                              EmissionLineItem.activity_id == aid).first()
        return json.loads(li.details)["crosswalk"]["hops"]
    finally:
        s.close()


def _another_activity(e, source_file):
    from tests.test_judgement_attribution import _own
    return _own(e, source_file=source_file)


def _mixed(e):
    """GL 6100 -> U1 added by the shared key, -> U2 by the person; 6200 -> U3 by the person
    but on no chain. The person declares the FY25 activity's chain through 6100."""
    xw = _table(e)
    _add(e, e.admin, xw, ("6100", "U1"))
    _add(e, e.person, xw, ("6100", "U2"), ("6200", "U3"))
    _chain(e, e.person, e.act)
    return xw


# --- the record ----------------------------------------------------------------------------

def test_the_record_says_platform_concordances_are_never_counted():
    label, table = RECORDS.get(XW, ("", ""))
    assert label.startswith(LABEL) and "never counted" in label, label
    assert table == "crosswalk_mappings"


def test_the_live_measure_counts_every_row_of_the_organisations_own_tables(env):
    """Person, shared key and a firm's token, one row each. A platform table — rows with
    no actor at all — would add three 'no actor recorded' if it were counted."""
    xw = _table(env)
    _add(env, env.person, xw, ("6100", "U1"))
    _add(env, env.admin, xw, ("6100", "U2"))
    _add(env, env.firm, xw, ("6200", "U3"))
    s = env.Session()
    pid = register(s, from_scheme=COA, to_scheme=UNSPSC, source="operator",
                   table_version="p1")["id"]
    add_mappings(s, pid, [{"from_code": c, "to_code": "P1"} for c in ("6100", "6200", "6300")])
    live = judgement_attribution(s, env.org_id)
    s.close()
    assert _counts(_rec(live)) == (3, 1, 2, 0, 0), _rec(live)


def test_another_organisations_rows_are_never_counted(env, other):
    """B's table has the same scheme, version and code as A's, its rows by B's shared key,
    and B's run rests on them. A's live and run counts see only A's one row."""
    _add(env, env.person, _table(env), ("6100", "U1"))
    _chain(env, env.person, env.act)
    _add(other, other.admin, _table(other), ("6100", "U1"), ("6100", "U2"))
    _chain(other, other.admin, other.act)
    a_run, b_run = _run(env), _run(other)
    assert _counts(_rec(_statement(env, a_run))) == (1, 1, 0, 0, 0)
    assert _counts(_rec(_statement(other, b_run))) == (2, 0, 2, 0, 0)       # control
    s = env.Session()
    try:
        assert _counts(_rec(judgement_attribution(s, env.org_id))) == (1, 1, 0, 0, 0)
        assert _counts(_rec(judgement_attribution(s, other.org_id))) == (2, 0, 2, 0, 0)
    finally:
        s.close()


# --- the run: frozen onto its lines ----------------------------------------------------------

def test_the_frozen_hop_names_each_answering_row_and_who_added_it(env):
    xw = _mixed(env)
    run_id = _run(env)
    hop, = _hops(env, run_id, env.act)
    assert (hop.get("table_owner"), hop.get("table_id"), hop.get("cardinality")) == \
        ("organisation", xw, 2)
    rows = hop.get("answering_rows") or []
    assert [(r.get("to_code"), r.get("actor"), r.get("actor_user_id")) for r in rows] == [
        ("U1", "org_key", None), ("U2", f"user:{PERSON}", env.person_uid)], rows
    s = env.Session()
    ids = [m.id for m in s.query(CrosswalkMapping).filter(
        CrosswalkMapping.crosswalk_id == xw, CrosswalkMapping.from_code == "6100")
        .order_by(CrosswalkMapping.id)]
    s.close()
    assert [r.get("id") for r in rows] == ids and all(r.get("at") for r in rows)
    assert hop.get("answering_rows_cut") is False and "answering_rows_note" not in hop


def test_a_run_counts_the_rows_its_hops_rested_on_and_names_the_shared_keys(env):
    """Two rows answered the hop: the shared key's and the person's. The 6200 row is on no
    chain and is not something this run rests on."""
    _mixed(env)
    body = _pack(env, _run(env))
    assert _counts(_rec(body["judgement_attribution"])) == (2, 1, 1, 0, 0)
    gap = _gap(body)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert (f"the {LABEL} — 1 of 2 name no person (1 by a credential naming no person)"
            in gap["why_absent"]), gap["why_absent"]
    assert "Register a new version of the table" in gap["what_would_close_it"]


@pytest.mark.parametrize("cred", ["person", "org_key", "firm"])
def test_rows_added_by_a_person_close_the_run_and_a_credential_naming_nobody_does_not(
        cred, env):
    """The chain is the person's either way, so the rows alone decide the verdict."""
    xw = _table(env)
    _add(env, env.creds[cred], xw, ("6100", "U1"), ("6100", "U2"))
    _chain(env, env.person, env.act)
    gap = _gap(_pack(env, _run(env)))
    rec = {r["record"]: r for r in gap["judgements_by_record"]}.get(XW)
    named = 2 if cred == "person" else 0
    assert (rec or {}).get("judgements") == 2 and rec.get("by_a_named_person") == named, rec
    assert gap["why_absent"].startswith("CLOSED" if cred == "person" else "OPEN"), \
        gap["why_absent"]


def test_one_row_answering_many_lines_is_one_judgement(env):
    """Two activities declare the same chain: the two rows that answered both are two
    judgements, not four."""
    xw = _table(env)
    _add(env, env.person, xw, ("6100", "U1"), ("6100", "U2"))
    second = _another_activity(env, "second.csv")
    _chain(env, env.person, env.act)
    _chain(env, env.person, second)
    st = _statement(env, _run(env))
    assert _counts(_rec(st)) == (2, 2, 0, 0, 0), _rec(st)
    assert (_rec(st) or {}).get("hops_answered_by_own_table") == 1


def test_a_row_added_after_the_run_does_not_change_its_statement(env):
    """Rows are add-only, and the run froze the rows that answered. The shared key adding a
    third row afterwards leaves the run's statement, its pack and its content_hash alone;
    the NEXT run rests on three rows, and names the shared key's."""
    xw = _table(env)
    _add(env, env.person, xw, ("6100", "U1"), ("6100", "U2"))
    _chain(env, env.person, env.act)
    r1 = _run(env)
    before = _pack(env, r1)
    assert _counts(_rec(before["judgement_attribution"])) == (2, 2, 0, 0, 0)
    assert _gap(before)["why_absent"].startswith("CLOSED"), _gap(before)["why_absent"]

    _add(env, env.admin, xw, ("6100", "U3"))
    after = _pack(env, r1)
    assert after["judgement_attribution"] == before["judgement_attribution"]
    assert _gap(after) == _gap(before)
    assert after["pack"]["content_hash"] == before["pack"]["content_hash"]
    assert len(_hops(env, r1, env.act)[0].get("answering_rows") or []) == 2
    later = _statement(env, _run(env))
    assert _counts(_rec(later)) == (3, 2, 1, 0, 0), _rec(later)
    # The live measure moves, as it should: it is the table as it stands now.
    assert _counts(_rec(after["current_state"]["judgement_attribution"])) == (3, 2, 1, 0, 0)


def test_a_platform_table_hop_contributes_nothing(env):
    """The organisation has no table of its own, so the operator's CHART_OF_ACCOUNTS table
    answers; an ISIC -> NAICS hop is platform data too. Neither is this tenant's judgement:
    the record is present and counts zero, and the person's chain alone closes the run."""
    s = env.Session()
    for frm, to, code, version in ((COA, UNSPSC, "6100", "p1"), ("ISIC", "NAICS", "2394", "r4")):
        pid = register(s, from_scheme=frm, to_scheme=to, source="operator",
                       table_version=version)["id"]
        add_mappings(s, pid, [{"from_code": code, "to_code": "P1"},
                              {"from_code": code, "to_code": "P2"}])
    s.close()
    r = env.c.post("/activities/crosswalk_chain", headers=env.person,
                   params={"activity_ids": str(env.act)},
                   json=[{"from_scheme": COA, "from_code": "6100", "to_scheme": UNSPSC},
                         {"from_scheme": "ISIC", "from_code": "2394", "to_scheme": "NAICS"}])
    assert r.status_code == 200, r.text
    run_id = _run(env)
    hops = _hops(env, run_id, env.act)
    assert [h.get("table_owner") for h in hops] == ["platform", "platform"]
    assert not any("answering_rows" in h for h in hops)
    rec = _rec(_statement(env, run_id))
    assert rec is not None and _counts(rec) == (0, 0, 0, 0, 0), rec
    gap = _gap(_pack(env, run_id))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]


def test_an_unresolved_chart_of_accounts_hop_adds_no_row_and_is_not_no_judgement(env):
    """The organisation's table has no row for 6999, so the hop is unresolved: no row of
    its answered, and none is counted. The chain that declares it still is, so the run is
    not 'no judgement to attribute', and the record discloses the activity carrying it."""
    _add(env, env.person, _table(env), ("6100", "U1"))
    _chain(env, env.person, env.act, code="6999")
    run_id = _run(env)
    hop, = _hops(env, run_id, env.act)
    assert hop.get("table_owner") == "organisation" and hop.get("unresolved_reason")
    st = _statement(env, run_id)
    rec = _rec(st)
    assert rec is not None and rec["judgements"] == 0, rec
    assert rec.get("activities_with_an_unresolved_chart_of_accounts_hop") == 1, rec
    assert "not a hop that needed no judgement" in (
        rec.get("unresolved_chart_of_accounts_hops_why") or "")
    chain = {r["record"]: r for r in st["by_record"]}["activity_crosswalk_chain"]
    assert (chain["judgements"], chain["by_a_named_person"]) == (1, 1)
    assert not _gap(_pack(env, run_id))["why_absent"].startswith("NOT APPLICABLE")


# --- lines and statements frozen before this change -------------------------------------------

def _strip_row_authors(e, run_id):
    """What a line frozen before this change looks like: its organisation-owned hop names
    the table and its cardinality, but not who added the rows."""
    s = e.Session()
    for li in s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id):
        d = json.loads(li.details)
        for hop in (d.get("crosswalk") or {}).get("hops") or []:
            for k in ("answering_rows", "answering_rows_cut", "answering_rows_note"):
                hop.pop(k, None)
        li.details = json.dumps(d)
    s.commit(); s.close()


def test_a_line_frozen_before_row_authors_counts_its_rows_unknown_with_a_reason(env):
    """Never zero, never a person's, never read back from the table today: the two rows the
    hop's frozen cardinality says answered it count with no actor recorded, and why is
    said. The control is the same run frozen with its authors: both the person's."""
    xw = _table(env)
    _add(env, env.person, xw, ("6100", "U1"), ("6100", "U2"))
    _chain(env, env.person, env.act)
    run_id = _run(env)
    s = env.Session()
    control = freeze_statement(s, s.get(CalculationRun, run_id), "2026-12-22T00:00:00")
    s.close()
    assert _counts(_rec(control)) == (2, 2, 0, 0, 0)                          # control
    _strip_row_authors(env, run_id)
    s = env.Session()
    st = freeze_statement(s, s.get(CalculationRun, run_id), "2026-12-22T00:00:00")
    s.close()
    rec = _rec(st)
    assert _counts(rec) == (2, 0, 0, 0, 2), rec
    why = (rec or {}).get("rows_without_a_frozen_author_why") or ""
    assert (rec or {}).get("rows_without_a_frozen_author") == 2 and "not read back" in why
    gap = _identity_gap(st)
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert why.rstrip(".") in gap["why_absent"]
    assert "made before the platform captured" not in gap["why_absent"]
    assert "Recompute the run" in gap["what_would_close_it"]


def _as_frozen_before(st):
    """A statement as frozen before this change: no crosswalk record, totals without it."""
    old = json.loads(json.dumps(st))
    rec = _rec(old) or {k: 0 for k in KINDS}
    old["by_record"] = [r for r in old["by_record"] if r["record"] != XW]
    for k in KINDS:
        old[k] -= rec[k]
    old["attributed"] = old["by_a_named_person"]
    old["unattributed"] = old["judgements"] - old["by_a_named_person"]
    old["version"] = "attr-v3"
    return old


def _refreeze_as_before(e, run_id):
    s = e.Session()
    run = s.get(CalculationRun, run_id)
    run.attribution_statement = json.dumps(_as_frozen_before(run_statement(run)))
    s.commit(); s.close()
    _strip_row_authors(e, run_id)


def test_a_statement_frozen_before_the_class_reads_not_measured_when_its_lines_rest_on_rows(
        env):
    """Its rows were the shared key's, yet a statement frozen before rows were counted
    holds only the person's chain and would read CLOSED. The run's own lines show a hop
    the organisation's table answered, so the class is NOT MEASURED for that run and
    the gap stays open — measured from the lines, never from the table today."""
    xw = _table(env)
    _add(env, env.admin, xw, ("6100", "U1"), ("6100", "U2"))
    _chain(env, env.person, env.act)
    run_id = _run(env)
    _refreeze_as_before(env, run_id)
    old = _statement(env, run_id)
    assert _identity_gap(old)["why_absent"].startswith("CLOSED")    # what it would say
    gap = _gap(_pack(env, run_id))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    assert "NOT MEASURED for this run" in gap["why_absent"], gap["why_absent"]
    nm = (gap.get("not_measured_for_this_run") or [{}])[0]
    assert (nm.get("record"), nm.get("hops"), nm.get("rows")) == (XW, 1, 2), nm
    assert "Recompute the run" in gap["what_would_close_it"]


def test_a_statement_frozen_before_the_class_over_no_own_row_renders_as_it_was(env):
    """The control: the same old statement for a run whose hop a platform table answered
    is rendered exactly as it was frozen — its content_hash holds."""
    s = env.Session()
    pid = register(s, from_scheme=COA, to_scheme=UNSPSC, source="operator",
                   table_version="p1")["id"]
    add_mappings(s, pid, [{"from_code": "6100", "to_code": "P1"}])
    s.close()
    _chain(env, env.person, env.act)
    run_id = _run(env)
    _refreeze_as_before(env, run_id)
    gap = _gap(_pack(env, run_id))
    assert gap == _identity_gap(_statement(env, run_id))
    assert gap["why_absent"].startswith("CLOSED") and "not_measured_for_this_run" not in gap


def test_a_hop_cut_at_the_cap_says_so_and_counts_the_rest_unknown(env, monkeypatch):
    """The frozen addition is bounded. Cut at the cap (1 here), the hop says so, and the
    rows it did not freeze count with no actor recorded — never as the person's they are."""
    import importlib
    import importlib.util
    from app.services import crosswalk
    assert importlib.util.find_spec("app.services.attribution_crosswalk") is not None
    mod = importlib.import_module("app.services.attribution_crosswalk")
    FROZEN_ROW_KEYS = getattr(crosswalk, "FROZEN_ROW_KEYS", ())
    monkeypatch.setattr(mod, "MAX_FROZEN_ROWS_PER_HOP", 1)
    xw = _table(env)
    _add(env, env.person, xw, ("6100", "U1"), ("6100", "U2"), ("6100", "U3"))
    _chain(env, env.person, env.act)
    run_id = _run(env)
    hop, = _hops(env, run_id, env.act)
    assert set(hop) & set(FROZEN_ROW_KEYS) == set(FROZEN_ROW_KEYS)
    assert len(hop["answering_rows"]) == 1 and hop["answering_rows_cut"] is True
    assert "1 of the 3 rows" in hop["answering_rows_note"]
    st = _statement(env, run_id)
    assert _counts(_rec(st)) == (3, 1, 0, 0, 2), _rec(st)
    assert "beyond the 1 rows frozen per hop" in _rec(st)["rows_without_a_frozen_author_why"]
    assert _rec(st).get("rows_beyond_the_frozen_cap") == 2
    gap = _identity_gap(st)
    assert gap["why_absent"].startswith("OPEN")
    # Recomputing would cut at the same cap, so it is not offered as the remedy.
    assert "Recompute the run" not in gap["what_would_close_it"]
    assert "at most 1 codes" in gap["what_would_close_it"]


# --- every renderer agrees ------------------------------------------------------------------

def test_every_renderer_of_the_statement_shows_the_same_rows(env):
    """The frozen statement on the run, the pack's copy of it, the gap's table and prose,
    the live block, and the assuror's view of the frozen hop all show the class; the
    assuror sees roles, never the person's email or id (role only, decided 9 Dec)."""
    _mixed(env)
    run_id = _run(env)
    body = _pack(env, run_id)
    stored = _statement(env, run_id)
    gap = _gap(body)
    in_gap = {r["record"]: r for r in gap["judgements_by_record"]}.get(XW)
    assert _counts(_rec(stored)) == _counts(_rec(body["judgement_attribution"])) == \
        _counts(in_gap) == (2, 1, 1, 0, 0)
    assert (gap["decisions_naming_a_person"], gap["decisions_naming_no_person"]) == \
        (stored["by_a_named_person"], stored["judgements"] - stored["by_a_named_person"])
    assert f"{stored['by_a_named_person']} of {stored['judgements']} judgements" in \
        gap["why_absent"]
    s = env.Session()
    live = judgement_attribution(s, env.org_id)
    s.close()
    assert _counts(_rec(body["current_state"]["judgement_attribution"])) == \
        _counts(_rec(live)) == (3, 2, 1, 0, 0)

    eid = env.c.post("/assurance/engagements", headers=env.admin,
                     params={"run_id": run_id, "standard": "ISSA_5000",
                             "level": "limited"}).json()["id"]
    token = env.c.post(f"/assurance/engagements/{eid}/grant_access",
                       headers=env.admin).json()["assurance_token"]
    lineage = env.c.get(f"/assurance/engagements/{eid}/lineage",
                        headers={"X-Assurance-Token": token})
    assert lineage.status_code == 200, lineage.text
    rows = [r for li in lineage.json()["line_items"]
            for h in ((li["detail"].get("crosswalk") or {}).get("hops") or [])
            for r in h.get("answering_rows") or []]
    assert len(rows) >= 2, lineage.json()["line_items"]
    assert not any("actor_user_id" in r for r in rows)
    assert PERSON not in json.dumps(rows) and "org_key" not in json.dumps(rows)

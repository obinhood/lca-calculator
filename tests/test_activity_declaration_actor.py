"""Who declared an activity's scope, GHGP category, entity, consumption window,
classification chain and screening series: recorded, frozen onto the run, reported.

Every other human judgement named its decider (#114-#117), but an activity's declarations
recorded nobody. The evidence pack therefore kept "Reviewer identity" OPEN for any run
that carried one, even when a named person had made every declaration in it. Each
/activities/* declaration endpoint, and a CSV upload that carries a window, now records
the authenticated principal through `actor_fields`. compute_co2e freezes the decider of
each declaration a line rests on onto that line, and the run's statement reads it from
there. A declaration made before this has no decider and counts as "no actor recorded";
nothing back-fills one.

The endpoint-by-endpoint checks (a person, the shared key, a firm's token, a read-only
credential, another tenant) are the parametrized tests in test_judgement_attribution.py,
which now cover these record kinds too. This file holds what they do not: the freeze, a
declaration made before deciders were recorded, the engine, the upload path, per-row
window repair, and a statement frozen before attr-v3 rendering exactly as before.
"""
import hashlib
import io
import json

import pytest

from app.models import ActivityRecord, CalculationRun, EmissionLineItem
from app.services.attribution import (
    RECORDS, freeze_statement, judgement_attribution, run_statement,
)
from app.services.evidence_pack import _identity_gap
from tests.test_judgement_attribution import (  # noqa: F401  (client, env, other: fixtures)
    JUDGEMENTS, PERSON, RUN_DECLARATIONS, _gap, _own, _pack, _row, _run, client, env,
    other,
)

# record kind -> the declaration, whose decider is `<decl>_actor` on the activity.
ACTIVITY_RECORDS = {
    "activity_scope": "scope", "activity_ghgp_category": "ghgp_category",
    "activity_entity": "entity", "activity_coverage_window": "coverage_window",
    "activity_crosswalk_chain": "crosswalk_chain", "activity_series_key": "series_key",
}


def test_the_declarations_and_their_columns_are_the_ones_measured():
    from app.services import attribution
    assert attribution.ACTIVITY_RECORDS == ACTIVITY_RECORDS
    cols = set(ActivityRecord.__table__.columns.keys())
    for decl in ACTIVITY_RECORDS.values():
        assert {f"{decl}_actor", f"{decl}_actor_user_id", f"{decl}_declared_at"} <= cols

LEGACY = ("date,category,subcategory,description,quantity,unit,geo\n"
          "2025-01-05,gas,,December bill,100,kWh,GB\n"
          "2025-02-04,gas,,January bill,100,kWh,GB\n"
          "2025-03-06,gas,,February bill,100,kWh,GB\n")


def _rec(att, kind):
    return {r["record"]: r for r in att["by_record"]}[kind]


def _upload(e, who, body, name="legacy.csv"):
    return e.c.post("/activities/upload_csv", headers=who,
                    files={"file": (name, io.BytesIO(body.encode()), "text/csv")})


def _gas_rows(e):
    s = e.Session()
    try:
        return [a.id for a in s.query(ActivityRecord).filter(
            ActivityRecord.organisation_id == e.org_id,
            ActivityRecord.category == "gas").order_by(ActivityRecord.id)]
    finally:
        s.close()


def _windows(e, ids):
    s = e.Session()
    try:
        return {i: (a.coverage_start, a.coverage_end, a.coverage_window_actor)
                for i, a in ((i, s.get(ActivityRecord, i)) for i in ids)}
    finally:
        s.close()


def _window(e, who, **params):
    params.setdefault("coverage_start", "2025-01-01")
    params.setdefault("coverage_end", "2025-01-31")
    return e.c.post("/activities/coverage_window", headers=who, params=params)


# --- the freeze ---------------------------------------------------------------------------

def test_the_run_freezes_each_decider_onto_the_lines_that_rest_on_it(env):
    plain = _own(env, source_file="plain.csv")         # declares nothing: lineage unchanged
    for kind in RUN_DECLARATIONS:
        assert JUDGEMENTS[kind](env, env.person)[0].status_code == 200, kind
    run = _run(env)
    s = env.Session()
    lines = s.query(EmissionLineItem.activity_id, EmissionLineItem.details).filter(
        EmissionLineItem.run_id == run).all()
    s.close()
    frozen = {}
    for aid, details in lines:
        for decl, who in (json.loads(details).get("declared_by") or {}).items():
            frozen.setdefault(decl, set()).add((aid, who["actor"], who["actor_user_id"],
                                                bool(who["at"])))
    assert set(frozen) == {ACTIVITY_RECORDS[k] for k in RUN_DECLARATIONS}, frozen
    for decl, rows in frozen.items():
        assert len(rows) == 1, (decl, rows)
        (_aid, actor, uid, has_at), = rows
        assert (actor, uid, has_at) == (f"user:{PERSON}", env.person_uid, True), decl
    assert all("declared_by" not in json.loads(d) for a, d in lines if a == plain)

    # The shared key re-makes every one AFTER the run: the run's lines and its verdict
    # stand, and the next run is the one that says the shared key.
    for kind in RUN_DECLARATIONS:
        assert JUDGEMENTS[kind](env, env.admin)[0].status_code == 200, kind
    gap = _gap(_pack(env, run))
    assert gap["why_absent"].startswith("CLOSED"), gap["why_absent"]
    later = _gap(_pack(env, _run(env)))
    assert later["why_absent"].startswith("OPEN"), later["why_absent"]
    for kind in RUN_DECLARATIONS:
        assert RECORDS[kind][0] in later["why_absent"], kind


@pytest.mark.parametrize("kind", RUN_DECLARATIONS)
def test_a_declaration_made_before_deciders_were_recorded_is_named_and_not_back_filled(
        kind, env):
    """Made through the endpoint, then its decider NULLed: what every row declared before
    this change looks like. It counts as a judgement with no actor, named by kind — never
    as a person's, never skipped — and computing a run does not invent a decider."""
    r, _model, rid, col = JUDGEMENTS[kind](env, env.person)
    assert r.status_code == 200, r.text
    decl = ACTIVITY_RECORDS[kind]
    s = env.Session()
    a = s.get(ActivityRecord, rid)
    for suffix in ("_actor", "_actor_user_id", "_declared_at"):
        setattr(a, decl + suffix, None)
    s.commit(); s.close()
    gap = _gap(_pack(env, _run(env)))
    assert gap["why_absent"].startswith("OPEN"), gap["why_absent"]
    rec = {r["record"]: r for r in gap["judgements_by_record"]}[kind]
    assert (rec["judgements"], rec["no_actor_recorded"], rec["by_a_named_person"]) == \
        (1, 1, 0), rec
    assert (f"{RECORDS[kind][0]} — 1 of 1 name no person (1 with no actor recorded)"
            in gap["why_absent"]), gap["why_absent"]
    assert "Re-declare those activity declarations" in gap["what_would_close_it"]
    assert getattr(_row(env, ActivityRecord, rid), col) is None


def test_a_line_that_lost_its_decider_counts_as_no_actor_not_as_closed(env):
    """FAILS CLOSED. A line whose own lineage says it used a declared scope, but which
    carries no frozen decider, is counted with no actor — not dropped, which would close
    the gap over a declaration nobody can attribute. The control: the same line with its
    decider is the person's."""
    env.c.post("/activities/scope", headers=env.person,
               params={"scope": "2", "activity_ids": str(env.act)})
    run_id = _run(env)
    s = env.Session()
    run = s.get(CalculationRun, run_id)
    st = freeze_statement(s, run, "2026-12-09T00:00:00")
    assert (_rec(st, "activity_scope")["by_a_named_person"],
            _rec(st, "activity_scope")["no_actor_recorded"]) == (1, 0)           # control
    for li in s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id,
                                               EmissionLineItem.activity_id == env.act):
        d = json.loads(li.details)
        assert d["scope_source"] == "explicit" and d.pop("declared_by")
        li.details = json.dumps(d)
    s.flush()
    st = freeze_statement(s, run, "2026-12-09T00:00:00")
    s.rollback(); s.close()
    assert (_rec(st, "activity_scope")["judgements"],
            _rec(st, "activity_scope")["no_actor_recorded"]) == (1, 1), _rec(st, "activity_scope")
    assert _identity_gap(st)["why_absent"].startswith("OPEN")


def test_a_window_is_rested_on_by_every_run_it_prices(env):
    """A window decides the date its line is priced at in every run (calc.pricing_date),
    and its membership in a period-scoped one, so an organisation-wide run rests on it as
    a period-scoped run does. The shared key declares it, so resting on it shows as an
    impersonal judgement."""
    assert _window(env, env.admin, activity_ids=str(env.act)).status_code == 200
    org_wide = env.c.post("/calculate/run", headers=env.admin).json()["run"]["id"]
    s = env.Session()
    st_wide = run_statement(s.get(CalculationRun, org_wide))
    st_period = run_statement(s.get(CalculationRun, _run(env)))
    s.close()
    for st in (st_wide, st_period):
        w = _rec(st, "activity_coverage_window")
        assert (w["judgements"], w["by_an_impersonal_credential"]) == (1, 1), w


def test_a_windowed_line_that_lost_its_decider_counts_as_no_actor_not_as_closed(env):
    """FAILS CLOSED, as for a scope. The window lies wholly inside FY25, so nothing was
    prorated and `temporal_proration` cannot show the line used it; its `pricing_date`
    does. Stripped of its frozen decider, the line still counts the window, with no
    actor, rather than closing the gap. The control: with its decider it is the shared
    key's."""
    assert _window(env, env.admin, activity_ids=str(env.act)).status_code == 200
    run_id = _run(env)
    s = env.Session()
    run = s.get(CalculationRun, run_id)
    w = _rec(freeze_statement(s, run, "2026-12-23T00:00:00"), "activity_coverage_window")
    assert (w["judgements"], w["no_actor_recorded"]) == (1, 0), w                   # control
    for li in s.query(EmissionLineItem).filter(EmissionLineItem.run_id == run_id,
                                               EmissionLineItem.activity_id == env.act):
        d = json.loads(li.details)
        assert d["temporal_proration"] is None
        assert d.get("pricing_date") == {"date": "2025-01-01",
                                         "basis": "consumption_window_start"}
        assert d.pop("declared_by")
        li.details = json.dumps(d)
    s.flush()
    w = _rec(freeze_statement(s, run, "2026-12-23T00:00:00"), "activity_coverage_window")
    s.rollback(); s.close()
    assert (w["judgements"], w["no_actor_recorded"]) == (1, 1), w


# --- the engine, and the upload path ------------------------------------------------------

def test_the_demo_seeds_series_keys_as_the_engine_not_as_its_caller(client):
    c, _Session = client
    key = c.post("/organisations", params={"name": "Demo"}).json()["api_key"]
    r = c.post("/demo/seed", headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    s = _Session()
    try:
        org_id = s.query(ActivityRecord.organisation_id).first()[0]
        enrolled = s.query(ActivityRecord).filter(ActivityRecord.organisation_id == org_id,
                                                  ActivityRecord.series_key.isnot(None)).all()
        assert enrolled and {a.series_key_actor for a in enrolled} == {"engine"}
        series = _rec(judgement_attribution(s, org_id), "activity_series_key")
        assert (series["judgements"], series["by_the_engine"]) == (len(enrolled),
                                                                   len(enrolled)), series
        st = run_statement(s.get(CalculationRun, r.json()["run_id"]))
    finally:
        s.close()
    # Series enrolment is no part of a run, and the run's statement says why.
    live_only = {x["record"]: x for x in st["measured_live_only"]}
    assert "screening" in live_only["activity_series_key"]["why"]
    assert "activity_series_key" not in {x["record"] for x in st["by_record"]}


@pytest.mark.parametrize("cred", ["person", "org_key"])
def test_a_window_in_an_uploaded_file_is_the_uploaders_declaration(cred, env):
    body = ("date,category,subcategory,description,quantity,unit,geo,coverage_start,"
            "coverage_end\n"
            "2025-01-05,gas,,December gas,100,kWh,GB,2024-12-01,2024-12-31\n"
            "2025-02-04,gas,,January gas,100,kWh,GB,,\n")
    r = _upload(env, env.creds[cred], body)
    assert r.status_code == 200, r.text
    windowed, bare = _gas_rows(env)
    w = _windows(env, [windowed, bare])
    assert w[windowed] == ("2024-12-01", "2024-12-31", env.expect[cred])
    assert w[bare] == (None, None, None)
    a = _row(env, ActivityRecord, windowed)
    assert a.coverage_window_actor_user_id == (env.person_uid if cred == "person" else None)
    assert a.coverage_window_declared_at


def test_a_read_only_credential_cannot_upload(env):
    r = _upload(env, env.auditor, LEGACY)
    assert r.status_code == 403, (r.status_code, r.text)
    assert _gas_rows(env) == []


# --- POST /activities/coverage_window: per-row repair, all or nothing ------------------------

def test_a_legacy_upload_is_repaired_row_by_row(env):
    """The follow-up from #125: rows uploaded before windows were read can each be given
    their own window, by id, and the rest are left alone."""
    assert _upload(env, env.admin, LEGACY).status_code == 200
    dec, jan, feb = _gas_rows(env)
    for aid, (cs, ce) in {dec: ("2024-12-01", "2024-12-31"),
                          jan: ("2025-01-01", "2025-01-31")}.items():
        r = _window(env, env.person, activity_ids=str(aid), coverage_start=cs,
                    coverage_end=ce)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["updated"], body["activity_ids"], body["declared_by"]) == \
            (1, [aid], f"user:{PERSON}")
    assert _windows(env, [dec, jan, feb]) == {
        dec: ("2024-12-01", "2024-12-31", f"user:{PERSON}"),
        jan: ("2025-01-01", "2025-01-31", f"user:{PERSON}"),
        feb: (None, None, None)}


def test_several_ids_and_a_matching_selector_update_exactly_those(env):
    assert _upload(env, env.admin, LEGACY).status_code == 200
    dec, jan, feb = _gas_rows(env)
    r = _window(env, env.person, activity_ids=f"{feb}, {dec},{dec}", category="GAS ")
    assert r.status_code == 200, r.text
    assert (r.json()["updated"], r.json()["activity_ids"]) == (2, [dec, feb])
    assert _windows(env, [jan])[jan] == (None, None, None)


@pytest.mark.parametrize("ids, status", [
    ("{theirs}", 404),                   # another organisation's activity
    ("{mine},{theirs}", 404),            # ...beside one of ours: still nothing updated
    ("{mine},999999", 404),              # an id that exists nowhere
    ("{mine},x", 400),                   # not an integer
    ("", 400),                           # names nothing — never "no selector"
    (" , ", 400),
])
def test_an_id_that_is_not_ours_refuses_the_whole_request(ids, status, env, other):
    assert _upload(env, env.admin, LEGACY).status_code == 200
    mine = _gas_rows(env)
    ids = ids.format(mine=mine[0], theirs=other.act)
    before_other = _windows(other, [other.act])
    r = _window(env, env.person, activity_ids=ids)
    assert r.status_code == status, (r.status_code, r.text)
    if status == 404:
        ctx = r.json()["error"]["context"]
        assert mine[0] not in ctx["activity_ids"] and ctx["not_found"] >= 1, ctx
        # Same answer for another tenant's id and a missing one: existence elsewhere is
        # not disclosed.
        assert "not found for this organisation" in r.json()["detail"]
    assert set(_windows(env, mine).values()) == {(None, None, None)}
    assert _windows(other, [other.act]) == before_other


def test_an_id_the_other_selectors_exclude_refuses_the_whole_request(env):
    assert _upload(env, env.admin, LEGACY).status_code == 200
    dec, _jan, _feb = _gas_rows(env)
    r = _window(env, env.person, activity_ids=f"{dec},{env.act}", category="gas")
    assert r.status_code == 400, r.text
    assert r.json()["error"]["context"]["activity_ids"] == [env.act]
    assert _windows(env, [dec, env.act]) == {dec: (None, None, None),
                                             env.act: (None, None, None)}


# Positive controls: the bulk selectors behave exactly as before. These two pass on the
# code before this change too, and read only what that code wrote.

def _values(e, ids):
    s = e.Session()
    try:
        return {i: (s.get(ActivityRecord, i).coverage_start,
                    s.get(ActivityRecord, i).coverage_end) for i in ids}
    finally:
        s.close()


def _mine(e):
    s = e.Session()
    try:
        return [i for (i,) in s.query(ActivityRecord.id).filter(
            ActivityRecord.organisation_id == e.org_id)]
    finally:
        s.close()


def test_bulk_by_category_and_by_source_file_is_unchanged(env, other):
    assert _upload(env, env.admin, LEGACY).status_code == 200
    gas = _gas_rows(env)
    r = _window(env, env.firm, category=" Gas")
    assert r.status_code == 200 and r.json()["updated"] == len(gas) == 3, r.text
    assert set(_values(env, gas).values()) == {("2025-01-01", "2025-01-31")}
    assert _values(env, [env.act])[env.act] == (None, None)
    r = _window(env, env.person, source_file="legacy.csv", coverage_start="2025-02-01",
                coverage_end="2025-02-28")
    assert r.status_code == 200 and r.json()["updated"] == 3, r.text
    assert set(_values(env, gas).values()) == {("2025-02-01", "2025-02-28")}


def test_no_selector_still_means_every_activity_of_this_organisation(env, other):
    assert _upload(env, env.admin, LEGACY).status_code == 200
    mine = _mine(env)
    r = _window(env, env.admin)
    assert r.status_code == 200 and r.json()["updated"] == len(mine), r.text
    assert set(_values(env, mine).values()) == {("2025-01-01", "2025-01-31")}
    assert _values(other, [other.act])[other.act] == (None, None)


@pytest.mark.parametrize("selector", [{"category": "gas"}, {"source_file": "legacy.csv"},
                                      {}])
def test_a_bulk_window_records_its_decider_on_every_row_it_sets(selector, env):
    assert _upload(env, env.admin, LEGACY).status_code == 200
    rows = _gas_rows(env) if selector else _mine(env)
    r = _window(env, env.firm, **selector)
    assert r.status_code == 200 and r.json()["declared_by"] == env.expect["firm"], r.text
    assert sorted(r.json()["activity_ids"]) == sorted(rows)
    assert set(_windows(env, rows).values()) == {("2025-01-01", "2025-01-31",
                                                  env.expect["firm"])}


# --- a statement frozen before attr-v3 renders exactly as it did --------------------------
#
# The reviewer-identity gap is inside content_hash, so a filed run's pack must not change
# because the renderer learned about activity declarations. These five renderings were
# hashed with the code before this change (golden_v2 in the PR); the statements are the
# attr-v2 shape, with `not_captured` and no activity records.

_V2_LIVE_ONLY = [{"record": "assurance_finding_raised",
                  "label": "assurance findings raised, with their severity"},
                 {"record": "assurance_finding_resolution",
                  "label": "resolutions of an assuror's findings"},
                 {"record": "assurance_conclusion", "label": "assurance opinions entered"}]
_V2_RECORDS = [
    ("binding_decision", "factor bindings made by a person (approve, override, PACT bind)"),
    ("misstatement_disposition",
     "misstatement dispositions (corrected, or accepted uncorrected)"),
    ("scope3_screen", "Scope 3 category screens"),
    ("consolidation_approach", "the stated consolidation approach and its reason"),
    ("boundary_entity", "entity ownership and control assertions")]


def _v2_rec(record, label, n=0, p=0, i=0, e=0, u=0, at=None):
    return {"record": record, "label": label, "table": "t", "judgements": n,
            "by_a_named_person": p, "by_an_impersonal_credential": i, "by_the_engine": e,
            "no_actor_recorded": u, "earliest_attributed_at": at}


def _v2(by_record, uncaptured, iss=None):
    keys = ("by_a_named_person", "by_an_impersonal_credential", "by_the_engine",
            "no_actor_recorded")
    tot = {k: sum(r[k] for r in by_record) for k in keys}
    starts = [r["earliest_attributed_at"] for r in by_record if r["earliest_attributed_at"]]
    return {"version": "attr-v2", "judgements": sum(tot.values()),
            "attributed": tot["by_a_named_person"],
            "unattributed": sum(tot.values()) - tot["by_a_named_person"], **tot,
            "earliest_attributed_at": min(starts) if starts else None, "by_record": by_record,
            "not_captured": {"activities": uncaptured, "with_a_declared_scope": uncaptured,
                             "with_a_declared_ghgp_category": 0,
                             "attributed_to_an_entity": 0, "why": "w"},
            "credential_issuance": iss or {
                "named_person_judgements": tot["by_a_named_person"],
                "traced_to_a_credential_naming_no_person": 0,
                "by_hops_to_a_credential_naming_no_person": {},
                "passing_through_an_unrecorded_minter": 0},
            "run_id": 7, "frozen_at": "2026-12-01T00:00:00",
            "journal_coverage": {"bound_activities": 1, "journalled_activities": 1,
                                 "unjournalled_activities": 0, "note": "n"},
            "measured_live_only": _V2_LIVE_ONLY, "measured_on": "m"}


R = _V2_RECORDS
_V2_CASES = {
    "closed": (_v2([_v2_rec(*R[0], n=1, p=1, at="2026-11-01"),
                    _v2_rec(*R[2], n=15, p=15, at="2026-10-01"), _v2_rec(*R[1]),
                    _v2_rec(*R[3], n=1, p=1, at="2026-09-01"), _v2_rec(*R[4])], 0,
                   {"named_person_judgements": 17,
                    "traced_to_a_credential_naming_no_person": 17,
                    "by_hops_to_a_credential_naming_no_person": {"1": 2, "2": 15},
                    "passing_through_an_unrecorded_minter": 1}),
               "24b8fce11344ce2174768f6bf9dc5cb7dc983576de39f052e211d61bbb880ec2"),
    "open_all_kinds": (_v2([_v2_rec(*R[0], n=3, p=1, u=2, at="2026-11-01"),
                            _v2_rec(*R[2], n=15, e=15), _v2_rec(*R[1], n=2, i=2),
                            _v2_rec(*R[3], n=1, p=1, at="2026-09-01"),
                            _v2_rec(*R[4], n=1, i=1)], 4),
                       "93ff460db3634116b44ffdc2a02de79afd3191190dc16fbf41abae96e3be698d"),
    "open_uncaptured_only": (_v2([_v2_rec(*k) for k in R], 3),
                             "a25df2817e216150f0d76a8960b45af5c13f4c0cebeaa8415d921adb3b38f07a"),
    "not_applicable": (_v2([_v2_rec(*k) for k in R], 0),
                       "8d9a6ca5e08f21100e225dece74525cfdd89bd4b193bf16d24c6624c2f17d13d"),
    "open_impersonal_only": (_v2([_v2_rec(*R[0]), _v2_rec(*R[1]),
                                  _v2_rec(*R[2], n=1, i=1), _v2_rec(*R[3]),
                                  _v2_rec(*R[4])], 0),
                             "0a47baf0b1e8c3337bcefdc0faca271aff39a61face10c0879852cbb66487e64"),
}


@pytest.mark.parametrize("case", _V2_CASES)
def test_a_statement_frozen_before_attr_v3_renders_exactly_as_it_did(case):
    statement, golden = _V2_CASES[case]
    gap = _identity_gap(statement)
    assert hashlib.sha256(json.dumps(gap, sort_keys=True).encode()).hexdigest() == golden, \
        gap["why_absent"]

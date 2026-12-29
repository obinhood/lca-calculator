"""A reporting entity declared wrong can be corrected, and no filed run moves.

Measured on 4588278c: an associate declared at 40% that is owned at 30% could not be
changed. POST /entities under its name was a 409, and there was no other route; an entity
declared with no control facts blocked every report with "assert the missing fact", which
no call accepted.

By hand: 10,000 kWh of GB electricity is 10,000 x 0.169972 = 1,699.72 kg. The group counts
40% of it, 679.888 kg, and 30% once the share is corrected, 509.916 kg.
"""
import json

import pytest

from app.models import ReportingEntity, ReportingEntityCorrection, RunEntityBoundary
from app.services.attribution import _live_rows, _run_rows
from tests.report_gates_util import (  # noqa: F401  (fixtures)
    ELEC_KG_PER_KWH, EQUITY, api, seeded,
)
from tests.test_activity_void_races import _client, live  # noqa: F401  (fixture)
from tests.postgres_util import AtStatement, InFlight, until_it_waits

WHY = "The register of members shows 30%, not 40%."
GROSS = 10000 * ELEC_KG_PER_KWH
FACTS = dict(accounting_category="associate", equity_share_pct=40, operational_control=False,
             financial_control=False, in_consolidated_accounting_group=False)


def declared(o, name="JV", **facts):
    return o.ok(o.post("/entities", name=name, **{**FACTS, **facts}))["id"]


def correct(o, entity_id, reason=WHY, **fields):
    return o.post(f"/entities/{entity_id}/correct", {"reason": reason, **fields})


def attributed(o, entity_id):
    """10,000 kWh of the entity's own, under equity share."""
    o.consolidate("equity_share", EQUITY)
    o.upload([("2025-02-15", "electricity", "", "JV plant", 10000, "kWh", "GB")])
    o.ok(o.post("/activities/entity", entity_id=entity_id))


def total(o, run):
    return o.ok(o.get("/results/summary", run_id=run))["total_co2e"]


def pack(o, run):
    return o.ok(o.get("/assurance/evidence_pack", run_id=run))


def stored(api):  # noqa: F811
    with api.Session() as db:
        return ([{c.name: getattr(e, c.name) for c in ReportingEntity.__table__.columns}
                 for e in db.query(ReportingEntity).order_by(ReportingEntity.id)],
                db.query(ReportingEntityCorrection).count())


# --- what it is for ---------------------------------------------------------------------

def test_the_next_run_counts_the_corrected_share_and_the_filed_one_does_not_move(api):  # noqa: F811
    o = api.org("Group")
    jv = declared(o)
    attributed(o, jv)
    filed = o.run()
    assert total(o, filed) == pytest.approx(0.40 * GROSS)
    was = pack(o, filed)

    out = o.ok(correct(o, jv, equity_share_pct=30))
    assert out["entity"]["equity_share_pct"] == 30.0 and out["boundary_changed"] is True
    assert out["changes"]["equity_share_pct"] == {"before": 40.0, "after": 30.0}

    # The filed run: same figures, same stamp, and it says the boundary was edited since.
    now = pack(o, filed)
    assert total(o, filed) == pytest.approx(0.40 * GROSS)
    assert now["pack"]["content_hash"] == was["pack"]["content_hash"]
    assert was["current_state"]["boundary_drift"] is None
    assert "has been EDITED since" in now["current_state"]["boundary_drift"]
    consolidation = o.ok(o.get("/results/summary", run_id=filed))["consolidation"]
    assert any("has been EDITED since" in b for b in consolidation["blockers"])

    # Its remedy is accepted, and clears it.
    again = o.run()
    assert total(o, again) == pytest.approx(0.30 * GROSS)
    consolidation = o.ok(o.get("/results/summary", run_id=again))["consolidation"]
    assert not any("EDITED" in b for b in consolidation["blockers"])
    # What the share leaves out is measured on the run, as it was before the correction.
    assert consolidation["excluded_by_boundary_kg"] == pytest.approx(0.70 * GROSS)


def test_the_missing_fact_a_blocker_asks_for_can_be_asserted(api):  # noqa: F811
    o = api.org("Unasserted")
    o.consolidate()
    jv = o.ok(o.post("/entities", name="JV", accounting_category="associate"))["id"]

    def blockers():
        c = o.ok(o.get("/results/summary", run_id=o.run()))["consolidation"]
        return [b for b in c["blockers"] if "UNRESOLVED" in b or "no financial-statement" in b]
    o.upload([("2025-02-15", "electricity", "", "JV plant", 10000, "kWh", "GB")])
    o.ok(o.post("/activities/entity", entity_id=jv))
    assert len(blockers()) == 2
    # What the blocker sends a reader to try first now names the call that takes it.
    taken = o.post("/entities", name="JV", accounting_category="associate",
                   operational_control=True)
    assert taken.status_code == 409 and f"POST /entities/{jv}/correct" in taken.json()["detail"]
    o.ok(correct(o, jv, operational_control=True, in_consolidated_accounting_group=False))
    assert blockers() == []


def test_a_field_absent_is_untouched_and_a_null_one_is_not_asserted(api):  # noqa: F811
    o = api.org("Nulls")
    jv = declared(o, effective_from="2025-01-01")
    e = o.ok(correct(o, jv, equity_share_pct=None, effective_from=None))["entity"]
    assert (e["equity_share_pct"], e["effective_from"]) == (None, None)
    assert (e["operational_control"], e["financial_control"]) == (False, False)   # still a no
    assert e["accounting_category"] == "associate"
    # Zero is a share, and no is a judgement: neither is read as "not sent".
    e = o.ok(correct(o, jv, equity_share_pct=0))["entity"]
    assert e["equity_share_pct"] == 0.0


def test_a_name_or_a_reason_can_change_without_touching_the_boundary(api):  # noqa: F811
    o = api.org("Names")
    jv = declared(o, name="Jont Venture")
    attributed(o, jv)
    filed = o.run()
    was = pack(o, filed)["pack"]
    out = o.ok(correct(o, jv, "Misspelt.", name="Joint Venture",
                       control_rationale="The partner appoints the operator."))
    assert out["boundary_changed"] is False and "No figure depends" in out["note"]
    now = pack(o, filed)
    assert now["current_state"]["boundary_drift"] is None
    assert now["pack"]["content_hash"] == was["content_hash"]
    names = [e["entity_name"] for e in
             now["sections"]["3_organisational_boundary"]["entities"]]
    assert "Jont Venture" in names and "Joint Venture" not in names    # as the run froze it
    declared(o, name="Jont Venture")                                   # and the name is free


# --- the record of it ----------------------------------------------------------------------

def test_the_history_holds_every_value_and_the_entity_as_first_declared(api):  # noqa: F811
    o = api.org("History")
    jv = declared(o)
    first = o.ok(o.get(f"/entities/{jv}/history"))
    assert first["corrections"] == [] and first["as_declared"] == first["entity"]
    assert first["entity"]["declared_at"] is None
    o.ok(correct(o, jv, equity_share_pct=30))
    o.ok(correct(o, jv, "Renamed on completion.", name="JV Ltd", equity_share_pct=35.5))
    h = o.ok(o.get(f"/entities/{jv}/history"))
    assert h["as_declared"] == first["entity"]
    assert h["entity"]["name"] == "JV Ltd" and h["entity"]["equity_share_pct"] == 35.5
    assert [(c["reason"], c["changes"]["equity_share_pct"]) for c in h["corrections"]] == [
        (WHY, {"before": 40.0, "after": 30.0}),
        ("Renamed on completion.", {"before": 30.0, "after": 35.5})]
    assert [c["actor"] for c in h["corrections"]] == ["org_key", "org_key"]
    assert h["entity"]["declared_at"] == h["corrections"][-1]["at"]
    [listed] = o.ok(o.get("/entities"))["items"]
    assert listed["declared_at"] == h["entity"]["declared_at"]
    # The tenant's own export carries it.
    rows = o.ok(o.get("/organisations/export"))["data"]["reporting_entity_corrections"]
    assert [json.loads(r["changes"])["equity_share_pct"]["after"] for r in rows] == [30.0, 35.5]


def test_fixing_a_name_does_not_make_the_clerk_the_judge_of_the_share(api):  # noqa: F811
    """Who and when are what a run freezes as who judged the ownership and control. A clerk
    who fixed the spelling became the person who had stated the untouched 40%, and a rename
    with the shared key turned a named person's judgement into nobody's."""
    o = api.org("Clerk")
    jv = declared(o, name="Jont Venture")
    clerk = o.ok(o.post("/users", {"email": "clerk@a.test", "role": "member"}))["id"]
    key = o.ok(o.post("/tokens", {"label": "t"}, scopes="write", user_id=clerk))["api_key"]

    def by_clerk(**fields):
        return o.ok(o.c.post(f"/entities/{jv}/correct", headers={"X-API-Key": key},
                             json={"reason": "Misspelt.", **fields}))
    out = by_clerk(name="Joint Venture", entity_ref="JV-1")
    assert set(out["changes"]) == {"name", "entity_ref"}
    assert (out["entity"]["declared_actor"], out["entity"]["declared_at"]) == ("org_key", None)
    [kept] = o.ok(o.get(f"/entities/{jv}/history"))["corrections"]
    assert kept["actor"] == "user:clerk@a.test" and kept["actor_user_id"] == clerk
    # The control: stating the share, or why control is held, is a judgement.
    for facts in ({"equity_share_pct": 30}, {"control_rationale": "The partner operates it."}):
        out = by_clerk(**facts)
        assert out["entity"]["declared_actor"] == "user:clerk@a.test"
        assert out["entity"]["declared_at"] == out["changes"]["declared_at"]["after"]


# Every report over one run that rests on its boundary.
RESTS_ON_THE_BOUNDARY = {
    "gri": {}, "cdp": {}, "secr": {}, "issb_s2": {}, "tcfd": {}, "esrs_e1": {}, "sb253": {},
    "ecovadis": {}, "scope3_inventory": {}, "esos": {}, "neutrality": {}, "removals": {},
    "ets_mrv": {"scheme": "EU ETS"}, "sbti_v2": {}, "assurance_readiness": {}}


def test_the_answer_says_every_report_that_rests_on_the_boundary_refuses(api):  # noqa: F811
    """It named neutrality, removals, SBTi and ETS MRV as going on showing the run's figures,
    which they did: the group stayed neutral and its target on track."""
    o = api.org("Note")
    jv = declared(o)
    attributed(o, jv)
    filed = o.run()
    target = o.ok(o.post("/targets", name="T", base_run_id=filed, base_year=2024,
                         target_year=2030, target_reduction_pct=0.42, scopes="1+2",
                         target_type="near_term"))["id"]
    said = "boundary has been EDITED since this run froze it"

    def says():
        found = {k: said in json.dumps(o.report(k, run_id=filed, **p))
                 for k, p in RESTS_ON_THE_BOUNDARY.items()}
        found["sbti"] = said in json.dumps(o.report("sbti", target_id=target,
                                                    current_run_id=filed))
        return found
    assert not any(says().values()), says()
    note = o.ok(correct(o, jv, equity_share_pct=90))["note"]
    assert all(says().values()), says()
    for word in ("neutrality", "removals", "SBTi", "ETS MRV", "refuses disclosure"):
        assert word in note, note
    assert "ISO 14064-2 goes on, and notes it" in note
    # Back where the run froze it, the run is not edited, and the note does not say it is.
    note = o.ok(correct(o, jv, equity_share_pct=40))["note"]
    assert "over a run that froze another one than is declared now" in note
    assert not any(says().values()), says()


def test_a_run_keeps_who_stated_the_facts_it_used_and_when(api):  # noqa: F811
    """Counted from the entity's created_at, a run that rests on corrected facts dated them
    before anybody had stated them."""
    o = api.org("Who")
    jv = declared(o)
    before = o.run()
    with api.Session() as db:
        # Declared by nobody recorded, long ago; a run froze that.
        db.query(ReportingEntity).filter_by(id=jv).update(
            {"created_at": "2020-01-01T00:00:00+00:00", "declared_actor": None})
        db.query(RunEntityBoundary).filter_by(run_id=before, entity_id=jv).update(
            {"declared_actor": None, "declared_at": None})
        db.commit()
    at = o.ok(correct(o, jv, equity_share_pct=30))["entity"]["declared_at"]
    after = o.run()
    o.ok(correct(o, jv, equity_share_pct=20))
    from app.models import CalculationRun
    with api.Session() as db:
        def of(run):
            return _run_rows(db, db.get(CalculationRun, run), "boundary_entity")
        assert of(before) == [(None, "2020-01-01T00:00:00+00:00", None)]
        assert of(after) == [("org_key", at, None)]
        [(actor, stated, _)] = _live_rows(db, o.id, "boundary_entity")
        assert actor == "org_key" and stated >= at


# --- what is refused, and changes nothing -------------------------------------------------------

@pytest.mark.parametrize("fields, status, said", [
    (dict(equity_share_pct=140), 400, "equity_share_pct must be finite in [0, 100]"),
    (dict(equity_share_pct=-1), 400, "equity_share_pct must be finite in [0, 100]"),
    (dict(accounting_category="partnership"), 400, "accounting_category must be one of"),
    (dict(accounting_category=None), 400, "accounting_category must be one of"),
    (dict(name=" "), 400, "name is required"),
    (dict(name=None), 400, "name is required"),
    (dict(name="x" * 5000), 400, "name"),
    (dict(financial_control=True, joint_financial_control=True), 400, "both sole and joint"),
    (dict(effective_from="1 May"), 400, "effective_from must be an ISO date"),
    (dict(effective_from="2025-06-01", effective_to="2025-01-01"), 400, "on no day"),
    (dict(name="Other"), 409, "already exists"),
])
def test_an_entity_is_corrected_to_nothing_it_could_not_be_declared_as(  # noqa: F811
        api, fields, status, said):
    o = api.org("Refused")
    jv = declared(o)
    declared(o, name="Other")
    was = stored(api)
    r = correct(o, jv, **fields)
    assert r.status_code == status and said in r.json()["detail"], r.text[:300]
    if None not in fields.values():                 # a query string cannot say null
        r = o.post("/entities", **{"name": "New", **FACTS, **fields})
        assert r.status_code == status and said in r.json()["detail"], r.text[:300]
    assert stored(api) == was


@pytest.mark.parametrize("body, status, said", [
    ({"equity_share_pct": 30}, 400, "reason is required"),
    ({"equity_share_pct": 30, "reason": "  "}, 400, "reason is required"),
    ({"reason": WHY}, 400, "send at least one of name"),
    ({"reason": WHY, "equity_share_pct": 40}, 400, "nothing would change"),
    ({"reason": WHY, "equity_share_pct": True}, 422, "equity_share_pct"),
    ({"reason": WHY, "operational_control": "no"}, 422, "operational_control"),
    ({"reason": WHY, "equity_pct": 30}, 422, "equity_pct"),
    (None, 400, "reason is required"),
])
def test_a_request_that_does_not_say_what_and_why_changes_nothing(  # noqa: F811
        api, body, status, said):
    o = api.org("Unsaid")
    jv = declared(o)
    was = stored(api)
    r = o.post(f"/entities/{jv}/correct", body)
    assert r.status_code == status and said in r.text, r.text[:300]
    assert stored(api) == was


def test_a_fact_in_the_query_string_is_refused_rather_than_ignored(api):  # noqa: F811
    o = api.org("Query")
    jv = declared(o)
    r = o.post(f"/entities/{jv}/correct", {"reason": WHY}, equity_share_pct=30)
    assert r.status_code == 400 and "in the JSON body" in r.json()["detail"]


def test_an_entity_is_corrected_and_read_by_its_own_organisation_alone(api):  # noqa: F811
    a, b = api.org("A"), api.org("B")
    jv = declared(a)
    was = stored(api)
    for r in (correct(b, jv, equity_share_pct=30), b.get(f"/entities/{jv}/history"),
              correct(a, jv + 1, equity_share_pct=30), a.get(f"/entities/{jv + 1}/history")):
        assert r.status_code == 404 and r.json()["detail"] == \
            "entity not found for this organisation"
    reader = a.ok(a.post("/tokens", {"label": "reader"}, scopes="read"))["api_key"]
    r = a.c.post(f"/entities/{jv}/correct", headers={"X-API-Key": reader},
                 json={"reason": WHY, "equity_share_pct": 30})
    assert r.status_code == 403, r.text
    assert stored(api) == was


# --- two at once ------------------------------------------------------------------------------

LOCK = "UPDATE ORGANISATIONS SET NAME"


def _both(live, first, second, held):  # noqa: F811
    """`first` stopped at the statement `held` while `second` arrives and waits for it."""
    with AtStatement(live.engine, held, hold=True) as writing, \
            AtStatement(live.engine, LOCK, when=lambda: writing.reached.is_set()) as asks:
        a = InFlight(first)
        assert writing.reached.wait(30), f"the first never wrote: {a!r}"
        b = InFlight(second)
        waited = until_it_waits(live.engine, asks, lambda: not b.is_alive())
        writing.release()
        out = a.answered(), b.answered()
    assert waited, "the second did not wait for the first"
    return out


def test_two_corrections_at_once_are_both_kept_each_from_what_the_other_left(live):  # noqa: F811
    """Unlocked, both read 40 and the history said 40 to 30 beside 40 to 20."""
    o = live.org("Twice")
    jv = declared(o)

    def to(share):
        return lambda: _client().post(f"/entities/{jv}/correct", headers=o.h,
                                      json={"reason": WHY, "equity_share_pct": share})
    a, b = _both(live, to(30), to(20), "INSERT INTO REPORTING_ENTITY_CORRECTIONS")
    assert (a.status_code, b.status_code) == (200, 200), (a.text, b.text)
    h = o.ok(o.get(f"/entities/{jv}/history"))
    assert [c["changes"]["equity_share_pct"] for c in h["corrections"]] == [
        {"before": 40.0, "after": 30.0}, {"before": 30.0, "after": 20.0}]
    assert h["entity"]["equity_share_pct"] == 20.0
    assert h["as_declared"]["equity_share_pct"] == 40.0


def test_two_declarations_of_one_name_at_once_make_one_entity(live):  # noqa: F811
    """The second was refused by the database, a 500."""
    o = live.org("One name")

    def declare():
        return _client().post("/entities", headers=o.h, params={"name": "JV", **FACTS})
    a, b = _both(live, declare, declare, "INSERT INTO REPORTING_ENTITIES")
    assert (a.status_code, b.status_code) == (200, 409), (a.text, b.text)
    assert f"POST /entities/{a.json()['id']}/correct" in b.json()["detail"]
    assert len(o.ok(o.get("/entities"))["items"]) == 1

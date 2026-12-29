"""An entity declared by mistake can be withdrawn: it leaves the boundary, not the record.

Measured on 5033bb75: a 40% associate declared by mistake could not be removed. No route
withdrew it, its activities could be moved to another entity and never back to the
organisation itself (POST /activities/entity without an entity_id was a 422), every later
run froze it in its boundary statement, and its name was taken for good (409).

By hand: 10,000 kWh of GB electricity is 10,000 x 0.169972 = 1,699.72 kg. The group counts
40% of it while the associate holds it, 679.888 kg, and all of it once it is the
organisation's own.
"""
import json
import re

import pytest

from app.models import CalculationRun, ReportingEntity
from app.services.attribution import _live_rows
from app.services.carbon_register import RegisterRefused
from app.services.entity_corrections import attributable
from tests.report_gates_util import ELEC_KG_PER_KWH, api, seeded  # noqa: F401  (fixtures)
from tests.test_activity_void_races import _client, live  # noqa: F401  (fixture)
from tests.test_entity_correction import (
    FACTS, _both, attributed, correct, declared, pack, stored, total,
)

WHY = "The shareholding was never bought: the deal fell through."
GROSS = 10000 * ELEC_KG_PER_KWH
WITHDRAWN = ("withdrawn_at", "withdrawn_actor", "withdrawn_actor_user_id", "withdrawn_reason")
FINAL = "a withdrawal is final"
REMOVAL = dict(removal_category="technological", method="dac", scope="1", quantity_tco2e=10,
               quantification_method="metered", monitoring_method="injection meter")


def withdraw(o, entity_id, reason=WHY):
    return o.post(f"/entities/{entity_id}/withdraw", {"reason": reason})


def refused(r):
    """(the sentence, the ids and counts beside it) of a 409."""
    assert r.status_code == 409, r.text
    context = r.json()["error"]["context"]
    assert context.pop("message") == r.json()["detail"]
    return r.json()["detail"], context


def activities(o):
    return {a["id"]: a for a in o.ok(o.get("/activities", limit=200))["items"]}


def frozen(o, run):
    return [e["entity_name"] for e in
            pack(o, run)["sections"]["3_organisational_boundary"]["entities"]]


# --- what it is for --------------------------------------------------------------------------

def test_the_next_run_leaves_it_out_and_the_filed_one_does_not_move(api):  # noqa: F811
    o = api.org("Group")
    jv = declared(o)
    attributed(o, jv)
    filed = o.run()
    assert total(o, filed) == pytest.approx(0.40 * GROSS)
    was = pack(o, filed)
    o.ok(o.post("/activities/entity", from_entity_id=jv, to_organisation=True))

    out = o.ok(withdraw(o, jv))
    e = out["entity"]
    assert out["boundary_changed"] is True and "/calculate/run" in out["note"]
    assert e["withdrawn_at"] and (e["withdrawn_actor"], e["withdrawn_reason"]) == ("org_key", WHY)
    assert e["equity_share_pct"] == 40.0                             # what it stated is kept

    # The filed run: same figures, same stamp, same entity, and it says the boundary moved.
    now = pack(o, filed)
    assert total(o, filed) == pytest.approx(0.40 * GROSS)
    assert now["pack"]["content_hash"] == was["pack"]["content_hash"]
    assert was["current_state"]["boundary_drift"] is None
    assert "has been EDITED since" in now["current_state"]["boundary_drift"]
    assert "JV" in frozen(o, filed)
    assert "boundary has been EDITED since this run froze it" in json.dumps(
        o.report("gri", run_id=filed))

    # The next run: not in it, and what it held is counted whole, as the organisation's own.
    again = o.run()
    assert frozen(o, again) == ["Group"]
    assert total(o, again) == pytest.approx(GROSS)
    said = o.ok(o.get("/results/summary", run_id=again))["consolidation"]
    assert not [b for b in said["blockers"] if "EDITED" in b or "UNRESOLVED" in b]
    with api.Session() as db:
        assert _live_rows(db, o.id, "boundary_entity") == []
        assert db.get(CalculationRun, again).consolidation_fingerprint != \
            db.get(CalculationRun, filed).consolidation_fingerprint


def test_one_with_nothing_attributed_to_it_was_in_every_later_run_too(api):  # noqa: F811
    """The case a report shows: an investee listed as excluded that was never held."""
    o = api.org("Idle")
    jv = declared(o)
    declared(o, name="Kept")
    o.upload([("2025-02-15", "electricity", "", "HQ", 10000, "kWh", "GB")])
    assert frozen(o, o.run()) == ["Idle", "JV", "Kept"]
    o.ok(withdraw(o, jv))
    after = o.run()
    assert frozen(o, after) == ["Idle", "Kept"] and total(o, after) == pytest.approx(GROSS)


def test_it_stays_listed_and_its_history_ends_in_the_withdrawal(api):  # noqa: F811
    o = api.org("Kept")
    jv = declared(o)
    first = o.ok(o.get(f"/entities/{jv}/history"))
    assert first["withdrawal"] is None
    assert [first["entity"][k] for k in WITHDRAWN] == [None] * 4
    o.ok(correct(o, jv, equity_share_pct=30))
    clerk = o.ok(o.post("/users", {"email": "clerk@a.test", "role": "member"}))["id"]
    key = o.ok(o.post("/tokens", {"label": "t"}, scopes="write", user_id=clerk))["api_key"]
    e = o.ok(o.c.post(f"/entities/{jv}/withdraw", headers={"X-API-Key": key},
                      json={"reason": f"  {WHY} "}))["entity"]
    h = o.ok(o.get(f"/entities/{jv}/history"))
    assert h["withdrawal"] == {"at": e["withdrawn_at"], "actor": "user:clerk@a.test",
                               "actor_user_id": clerk, "reason": WHY}
    assert h["entity"] == e and h["as_declared"] == first["entity"]
    assert [c["changes"]["equity_share_pct"]["after"] for c in h["corrections"]] == [30.0]
    # Who withdrew it did not state its share.
    assert e["declared_actor"] == "org_key"
    [listed] = o.ok(o.get("/entities"))["items"]
    assert {k: listed[k] for k in e} == e
    # The tenant's own export carries it, and the tenant's deletion takes it.
    [row] = o.ok(o.get("/organisations/export"))["data"]["reporting_entities"]
    assert [row[k] for k in WITHDRAWN] == [e["withdrawn_at"], "user:clerk@a.test", clerk, WHY]


def test_its_name_can_be_declared_again(api):  # noqa: F811
    """Names are compared letter for letter, as they were."""
    o = api.org("Names")
    first = declared(o)
    assert o.post("/entities", name="JV", **FACTS).status_code == 409
    declared(o, name="jv")
    o.ok(withdraw(o, first))
    second = declared(o, equity_share_pct=25)
    assert second != first and o.post("/entities", name="JV", **FACTS).status_code == 409
    # Twice over, and by a correction.
    o.ok(withdraw(o, second))
    third = declared(o, name="Joint")
    o.ok(correct(o, third, "Renamed.", name="JV"))
    assert [(e["name"], bool(e["withdrawn_at"])) for e in
            sorted(o.ok(o.get("/entities"))["items"], key=lambda e: e["id"])] == [
        ("JV", True), ("jv", False), ("JV", True), ("JV", False)]
    assert frozen(o, o.run()) == ["Names", "jv", "JV"]


# --- what is attributed to it ----------------------------------------------------------------

@pytest.mark.parametrize("to, share", [("other", 0.25), ("organisation", 1.0)])
def test_the_refusal_names_what_it_holds_and_the_calls_that_move_it(api, to, share):  # noqa: F811
    """52 activities of the entity's, more than a list names, one voided, and one that is not
    its. The calls are read out of the refusal and sent as printed: they move the 51 alone."""
    o = api.org("Holds")
    jv, other = declared(o), declared(o, name="Other", equity_share_pct=25)
    attributed(o, jv)                                                # 10,000 kWh
    o.upload([("2025-02-16", "electricity", "", f"Plant {i}", 10, "kWh", "GB")
              for i in range(51)], "more.csv")                       # 510 kWh
    o.ok(o.post("/activities/entity", entity_id=jv, source_file="more.csv"))
    o.upload([("2025-02-17", "electricity", "", "HQ", 1000, "kWh", "GB")], "hq.csv")
    ids = sorted(i for i, a in activities(o).items() if a["entity_id"] == jv)
    assert len(ids) == 52
    o.ok(o.post(f"/activities/{ids[-1]}/void", {"reason": "Entered twice."}))
    was = stored(api)

    said, context = refused(withdraw(o, jv))
    assert stored(api) == was
    assert context == {"entity_id": jv, "activity_ids": ids[:50], "activities": 51}
    assert "Live activities: 51 (ids " in said and " and 1 more); " in said
    printed = dict(zip(("other", "organisation"),
                       re.findall(r"POST (/activities/entity[^\s)]*)", said)))
    target = other if to == "other" else None
    moved = o.ok(o.post(printed[to].replace("{other_id}", str(other))))
    assert (moved["updated"], moved["entity_id"]) == (51, target)
    now = activities(o)
    assert {now[i]["entity_id"] for i in ids[:-1]} == {target}
    [hq] = [a for a in now.values() if a["source_file"] == "hq.csv"]
    assert hq["entity_id"] is None and hq["entity_declared_at"] is None         # not selected
    assert now[ids[0]]["entity_actor"] == "org_key" and now[ids[0]]["entity_declared_at"]

    # A voided activity still names it, which is no reason to keep it.
    assert now[ids[-1]]["entity_id"] == jv
    o.ok(withdraw(o, jv))
    run = o.run()
    assert total(o, run) == pytest.approx((1000 + share * 10500) * ELEC_KG_PER_KWH)
    assert "JV" not in frozen(o, run)


def test_a_removal_of_its_would_have_been_counted_whole(api):  # noqa: F811
    """A run counts a removal that names an entity it does not find at 100%: 10 tCO2e of a
    40% associate's would have gone from 4,000 kg to 10,000 kg."""
    o = api.org("Removes")
    o.consolidate("equity_share")
    jv = declared(o)
    removal = o.ok(o.post("/removals", entity_id=jv, **REMOVAL))["id"]

    def removed():
        with api.Session() as db:
            return db.get(CalculationRun, o.run()).total_removals_co2e
    o.upload([("2025-02-15", "electricity", "", "HQ", 10000, "kWh", "GB")])
    assert removed() == pytest.approx(4000)
    said, context = refused(withdraw(o, jv))
    assert context == {"entity_id": jv, "removal_ids": [removal], "removals": 1}
    assert "POST /removals/{removal_id}/void" in said and "in the order" not in said
    o.ok(o.post(f"/removals/{removal}/void", {"reason": "Not the group's."}))
    o.ok(withdraw(o, jv))
    # And nothing records one of its after.
    was = o.ok(o.get("/removals"))["items"]
    r = o.post("/removals", entity_id=jv, **REMOVAL)
    assert r.status_code == 409 and FINAL in r.json()["detail"], r.text
    assert o.ok(o.get("/removals"))["items"] == was
    o.ok(o.post("/removals", **REMOVAL))
    assert removed() == pytest.approx(10000)


@pytest.mark.parametrize("where", ["its own", "elsewhere"])
def test_a_reversal_is_to_be_voided_before_the_removal_it_reverses(live, where):  # noqa: F811
    """A removal a live record reverses is not voided (409), so ids in the order they were
    made sent the reader to the refusal first. A reversal can be reversed in its turn, and
    can be attributed to another entity, where nothing of this one's names it."""
    o = live.org("Reverses")
    jv, other = declared(o), declared(o, name="Other", equity_share_pct=25)

    def record(entity=jv, tonnes=10, **reverses):
        kind = {"record_kind": "reversal"} if reverses else {}
        return o.ok(o.post("/removals", entity_id=entity, **{
            **REMOVAL, "quantity_tco2e": tonnes, **kind, **reverses}))["id"]
    first, plain = record(), record(tonnes=20)
    back = record(jv if where == "its own" else other, reverses_record_id=first)
    again = record(reverses_record_id=back)
    said, context = refused(withdraw(o, jv))
    own = [again, back, first, plain] if where == "its own" else [again, first, plain]
    assert context == {"entity_id": jv, "removal_ids": own, "removals": len(own)}
    order = [int(i) for i in re.search(r"in the order ([\d, ]+) \(", said)[1].split(",")]
    assert order == [again, back, first, plain], said
    assert (f"{back}, not attributed to this entity" in said) == (where == "elsewhere"), said
    for removal in order:
        o.ok(o.post(f"/removals/{removal}/void", {"reason": "Entered by mistake."}))
    o.ok(withdraw(o, jv))


@pytest.mark.parametrize("remedy", ["correct", "withdraw"])
def test_a_registered_meter_of_its_is_named_and_can_be_moved(api, remedy):  # noqa: F811
    o = api.org("Metered")
    jv = declared(o)
    meter = o.ok(o.post("/hourly/meters", metering_point="P-1", entity_id=jv))["id"]
    said, context = refused(withdraw(o, jv))
    assert context == {"entity_id": jv, "meter_ids": [meter], "meters": 1}
    assert f"POST /hourly/meters/{{meter_id}}/{remedy}" in said
    body = {"reason": "Not the group's.", **({"entity_id": None} if remedy == "correct" else {})}
    o.ok(o.post(f"/hourly/meters/{meter}/{remedy}", body))
    o.ok(withdraw(o, jv))
    # No meter is registered to it, or moved to it, after.
    own = o.ok(o.post("/hourly/meters", metering_point="P-2"))["id"]
    for r in (o.post("/hourly/meters", metering_point="P-3", entity_id=jv),
              o.post(f"/hourly/meters/{own}/correct", {"reason": "x", "entity_id": jv})):
        assert r.status_code == 409 and FINAL in r.json()["detail"], r.text


# --- what is refused, and changes nothing ------------------------------------------------------

def test_a_withdrawal_is_final(api):  # noqa: F811
    o = api.org("Final")
    jv = declared(o)
    o.upload([("2025-02-15", "electricity", "", "HQ", 10000, "kWh", "GB")])
    o.ok(withdraw(o, jv))
    was = stored(api)
    for r in (withdraw(o, jv, "Again."), correct(o, jv, equity_share_pct=30),
              o.post("/activities/entity", entity_id=jv)):
        assert r.status_code == 409 and FINAL in r.json()["detail"], r.text
        assert r.json()["error"]["context"]["entity_id"] == jv
    assert stored(api) == was
    [a] = activities(o).values()
    assert a["entity_id"] is None and a["entity_actor"] is None
    # What the refusal says to do instead.
    declared(o)


@pytest.mark.parametrize("body, status, said", [
    (None, 400, "reason is required, in the JSON body"),
    ({}, 400, "reason is required"),
    ({"reason": None}, 400, "reason is required"),
    ({"reason": " \n"}, 400, "reason is required"),
    ({"reason": WHY, "equity_share_pct": 30}, 422, "equity_share_pct"),
])
def test_a_request_that_does_not_say_why_changes_nothing(api, body, status, said):  # noqa: F811
    o = api.org("Unsaid")
    jv = declared(o)
    was = stored(api)
    r = o.post(f"/entities/{jv}/withdraw", body)
    assert r.status_code == status and said in r.text, r.text[:300]
    r = o.post(f"/entities/{jv}/withdraw", {"reason": WHY}, reason=WHY)
    assert r.status_code == 400 and "moved to the request body" in r.json()["detail"], r.text
    assert stored(api) == was


def test_an_entity_is_withdrawn_by_its_own_organisation_alone(api):  # noqa: F811
    a, b = api.org("A"), api.org("B")
    jv = declared(a)
    b.upload([("2025-02-15", "electricity", "", "HQ", 10000, "kWh", "GB")])
    was = stored(api)
    for r in (withdraw(b, jv), withdraw(a, jv + 1),
              b.post("/activities/entity", from_entity_id=jv, to_organisation=True)):
        assert r.status_code == 404 and r.json()["detail"] == \
            "entity not found for this organisation"
    reader = a.ok(a.post("/tokens", {"label": "reader"}, scopes="read"))["api_key"]
    r = a.c.post(f"/entities/{jv}/withdraw", headers={"X-API-Key": reader},
                 json={"reason": WHY})
    assert r.status_code == 403, r.text
    assert stored(api) == was


def test_an_attribution_names_what_it_is_to(api):  # noqa: F811
    """The organisation itself is asked for by name: a request that forgot its entity_id must
    not clear every attribution there is."""
    o = api.org("Targets")
    jv = declared(o)
    attributed(o, jv)
    [aid] = activities(o)
    for params in ({}, {"to_organisation": False}, {"from_entity_id": jv},
                   {"to_organisation": True, "entity_id": jv}):
        r = o.post("/activities/entity", **params)
        assert r.status_code == 400 and "to_organisation=true" in r.json()["detail"], r.text
    # An id another selector leaves out is named, and nothing is written.
    other = declared(o, name="Other")
    r = o.post("/activities/entity", activity_ids=str(aid), from_entity_id=other,
               to_organisation=True)
    assert r.status_code == 400 and r.json()["error"]["context"]["activity_ids"] == [aid]
    assert activities(o)[aid]["entity_id"] == jv
    out = o.ok(o.post("/activities/entity", activity_ids=str(aid), to_organisation=True))
    assert (out["updated"], out["entity_id"]) == (1, None)
    assert activities(o)[aid]["entity_id"] is None


def test_an_entity_a_request_read_earlier_is_read_again_under_the_lock(api):  # noqa: F811
    """A session gives back the row it already holds, as it was."""
    o = api.org("Held")
    jv = declared(o)
    with api.Session() as db:
        held = db.get(ReportingEntity, jv)
        o.ok(withdraw(o, jv))
        assert held.withdrawn_at is None
        with pytest.raises(RegisterRefused, match=FINAL):
            attributable(db, o.id, jv)


# --- two at once ------------------------------------------------------------------------------

ENTITY = "UPDATE REPORTING_ENTITIES SET"


def _sending(o, path, body=None, **params):
    return lambda: _client().post(path, headers=o.h, json=body, params=params)


# What meets the withdrawal, the statement it is held at when it comes first, and the
# withdrawal's status after it.
_MEETS = {
    "attribution": (lambda o, jv: _sending(o, "/activities/entity", entity_id=jv),
                    "UPDATE ACTIVITIES SET", 409),
    "removal": (lambda o, jv: _sending(o, "/removals", entity_id=jv, **REMOVAL),
                "INSERT INTO REMOVAL_RECORDS", 409),
    "meter": (lambda o, jv: _sending(o, "/hourly/meters", metering_point="P-1", entity_id=jv),
              "INSERT INTO HOURLY_METERS", 409),
    "correction": (lambda o, jv: _sending(o, f"/entities/{jv}/correct",
                                          {"reason": WHY, "equity_share_pct": 30}),
                   "INSERT INTO REPORTING_ENTITY_CORRECTIONS", 200),
    "withdrawal": (lambda o, jv: _sending(o, f"/entities/{jv}/withdraw", {"reason": "First."}),
                   ENTITY, 409),
}


@pytest.mark.parametrize("what", _MEETS)
@pytest.mark.parametrize("first", ["the withdrawal", "the other"])
def test_a_withdrawal_and_another_write_are_each_decided_on_what_the_other_left(  # noqa: F811
        live, what, first):
    """Whichever comes second waits. Unlocked, both answered 200: the activity was attributed
    to an entity that is in no run, which counts it whole."""
    o = live.org("At once")
    jv = declared(o)
    o.upload([("2025-02-15", "electricity", "", "JV plant", 10000, "kWh", "GB")])
    build, held, after_it = _MEETS[what]
    other, mine = build(o, jv), _sending(o, f"/entities/{jv}/withdraw", {"reason": WHY})
    if first == "the withdrawal":
        w, x = _both(live, mine, other, ENTITY)
        assert (w.status_code, x.status_code) == (200, 409), (w.text, x.text)
        assert FINAL in x.json()["detail"]
    else:
        x, w = _both(live, other, mine, held)
        assert (x.status_code, w.status_code) == (200, after_it), (x.text, w.text)
    e = o.ok(o.get(f"/entities/{jv}/history"))
    kept = first == "the withdrawal" or after_it == 200 or what == "withdrawal"
    assert (e["withdrawal"] is not None) == kept
    # Nothing live names a withdrawn entity, whichever came first.
    named = [a for a in activities(o).values() if a["entity_id"] == jv] + [
        r for r in o.ok(o.get("/removals"))["items"] if r["entity_id"] == jv] + [
        m for m in o.ok(o.get("/hourly/meters"))["items"] if m["entity_id"] == jv]
    assert bool(named) == (not kept)
    if what == "correction" and first == "the other":
        assert e["entity"]["equity_share_pct"] == 30.0 and len(e["corrections"]) == 1


def test_a_name_freed_as_it_is_declared_again_makes_one_live_entity(live):  # noqa: F811
    o = live.org("Freed")
    jv = declared(o)
    w, d = _both(live, _sending(o, f"/entities/{jv}/withdraw", {"reason": WHY}),
                 _sending(o, "/entities", name="JV", **FACTS), ENTITY)
    assert (w.status_code, d.status_code) == (200, 200), (w.text, d.text)
    assert frozen(o, o.run()) == ["Freed", "JV"]

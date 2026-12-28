"""A mistyped activity is voided: it stays on record, and no run counts it from then on.

A row typed 100,000 kWh for 10,000 was counted by a run, and nothing took it out of the
next one. DELETE /activities/{id}?reason=correction answered 200 and erased its text only,
because the run froze the row; no route edits a quantity; and the right row uploaded beside
it left the next run at 18,696.92 kg where 1,699.72 kg is right.

By hand, at the seeded DEFRA demo factor of 0.169972 kg/kWh for GB electricity:

    100,000 kWh  16,997.20 kg    the mistyped row, and the run that counted it
     10,000 kWh   1,699.72 kg    the right row, and every run once the other is voided
    110,000 kWh  18,696.92 kg    both, which is what the second run said

POST /activities/{id}/void, as for a removal or a credit (tests/test_register_void.py),
takes a REQUIRED reason in the JSON body. What each reader of the inventory makes of a
voided row is in tests/test_activity_void_readers.py, the races in
tests/test_activity_void_races.py.
"""
import json

import pytest

from tests.report_gates_util import (  # noqa: F401  (fixtures)
    ELEC_KG_PER_KWH, JUSTIFY, api, seeded)

WHY = "typed 100000 for 10000: the meter reads 10,000 kWh"
WRONG = ("2025-02-15", "electricity", "", "HQ February", 100000, "kWh", "GB")
RIGHT = ("2025-02-15", "electricity", "", "HQ February", 10000, "kWh", "GB")
OTHER = ("2025-03-15", "electricity", "", "HQ March", 2000, "kWh", "GB")


def rows_of(o):
    return {a["id"]: a for a in o.ok(o.get("/activities", limit=500))["items"]}


def uploaded(o, *rows, name="activities.csv"):
    """Upload `rows`; the ids they were stored under, in order."""
    before = set(rows_of(o))
    o.upload(list(rows), name=name)
    return sorted(set(rows_of(o)) - before)


def void(o, aid, reason=WHY, expect=200):
    r = o.post(f"/activities/{aid}/void", None if reason is None else {"reason": reason})
    assert r.status_code == expect, (r.status_code, r.text[:500])
    return r.json()


def said(r):
    body = r.json()
    return body["detail"] if isinstance(body["detail"], str) else json.dumps(body["detail"])


def total(o, run_id):
    return o.ok(o.get("/results/summary", run_id=run_id))["total_co2e"]


def pack(o, run_id):
    return o.ok(o.get("/assurance/evidence_pack", run_id=run_id))


# --- the correction -------------------------------------------------------------------------

def test_a_mistyped_row_is_voided_and_only_the_right_one_counts(api):
    o = api.org("Correcting")
    o.consolidate()
    p = o.period()
    (wrong,) = uploaded(o, WRONG)
    filed = o.run(p)
    assert total(o, filed) == pytest.approx(16997.20)
    # DELETE is not the correction: it keeps a row a run froze, and says what is.
    kept = o.ok(o.c.delete(f"/activities/{wrong}", headers=o.h,
                           params={"reason": "correction"}))
    assert kept["action"] == "redacted" and "Later runs still count it" in kept["note"]
    assert f"POST /activities/{wrong}/void" in kept["note"]
    out = void(o, wrong)
    assert out["voided"] is True and out["runs_that_froze_it"] == [filed]
    (right,) = uploaded(o, RIGHT, name="corrected.csv")
    after = o.run(p)
    assert total(o, after) == pytest.approx(10000 * ELEC_KG_PER_KWH) == pytest.approx(1699.72)
    # The row stays stored and listed, saying who voided it, when and why.
    rows = rows_of(o)
    assert set(rows) == {wrong, right}
    assert rows[wrong]["voided_at"] and rows[wrong]["void_reason"] == WHY
    assert (rows[wrong]["voided_actor"], rows[wrong]["quantity"]) == ("org_key", 100000.0)
    assert rows[right]["voided_at"] is None and rows[right]["void_reason"] is None
    # The run that froze it keeps its figure, and reads as stale with the usual remedy.
    s = o.ok(o.get("/results/summary", run_id=filed))
    assert s["total_co2e"] == pytest.approx(16997.20) and s["coverage"]["stale"] is True
    assert "voided" in s["coverage"]["warning"], s["coverage"]["warning"]
    assert o.ok(o.get("/results/summary", run_id=after))["coverage"]["stale"] is False


def test_a_row_no_run_has_counted_may_be_voided_and_a_voided_row_erased(api):
    o = api.org("Unfrozen")
    (wrong, other) = uploaded(o, WRONG, OTHER)
    out = void(o, wrong)
    assert out["runs_that_froze_it"] == []
    run = o.run()
    assert total(o, run) == pytest.approx(2000 * ELEC_KG_PER_KWH)
    # Erasure is a different right, and still works on it: nothing froze the row.
    gone = o.ok(o.c.delete(f"/activities/{wrong}", headers=o.h))
    assert gone["action"] == "deleted", gone
    assert set(rows_of(o)) == {other}
    assert o.ok(o.get("/results/summary", run_id=run))["coverage"]["stale"] is False


# --- the request ------------------------------------------------------------------------------

def test_a_void_says_why_in_the_body_and_is_final(api):
    o = api.org("Request")
    (aid,) = uploaded(o, WRONG)
    url = f"/activities/{aid}/void"
    for kw, status, says in (
            ({}, 400, "reason is required"),
            ({"json": {}}, 400, "reason is required"),
            ({"json": {"reason": " \n "}}, 400, "reason is required"),
            ({"json": {"reason": "x" * 2001}}, 400, "at most 2000"),
            ({"json": {"reason": "a\x07b"}}, 400, "control"),
            ({"json": {"reason": WHY}, "params": {"reason": WHY}}, 400, "request body"),
            ({"json": {"reason": WHY, "why": WHY}}, 422, "")):
        r = o.c.post(url, headers=o.h, **kw)
        assert r.status_code == status and says in r.text, (kw, r.status_code, r.text[:300])
    assert rows_of(o)[aid]["voided_at"] is None                      # nothing voided
    void(o, aid)
    first = rows_of(o)[aid]
    again = o.post(url, {"reason": "and again"})
    assert again.status_code == 409 and "final" in said(again), again.text[:300]
    assert rows_of(o)[aid] == first


def test_only_a_credential_that_may_write_voids_and_only_its_own_rows(api):
    a, b = api.org("Alpha"), api.org("Bravo")
    (aid,) = uploaded(a, WRONG)
    reader = a.ok(a.post("/tokens", {"label": "auditor"}, scopes="read"))["api_key"]
    for hdr, status in (({}, 401), ({"X-API-Key": "nope"}, 401), ({"X-API-Key": reader}, 403)):
        r = a.c.post(f"/activities/{aid}/void", headers=hdr, json={"reason": WHY})
        assert r.status_code == status, r.text[:300]
    foreign = void(b, aid, expect=404)
    assert foreign == void(b, 10 ** 9, expect=404)                   # as if it were nowhere
    assert foreign == void(b, 2 ** 63, expect=404)                   # past the widest key
    assert foreign == void(b, aid, reason=None, expect=404)          # before its own reason
    assert rows_of(a)[aid]["voided_at"] is None


def test_the_void_records_the_person_who_made_it(api):
    o = api.org("Named")
    (aid,) = uploaded(o, WRONG)
    member = o.ok(o.post("/users", {"email": "preparer@named.test"}))
    key = o.ok(o.post("/tokens", {"label": "preparer"}, scopes="write",
                      user_id=member["id"]))["api_key"]
    r = o.c.post(f"/activities/{aid}/void", headers={"X-API-Key": key}, json={"reason": WHY})
    assert r.status_code == 200, r.text[:300]
    row = rows_of(o)[aid]
    assert (row["voided_actor"], row["voided_actor_user_id"]) == (
        "user:preparer@named.test", member["id"])


# --- the file it came in ------------------------------------------------------------------------

def test_a_file_may_be_sent_again_once_every_row_of_it_is_voided(api):
    """The refusal exists so that one file is not counted twice. A file with nothing left
    that counts can be; one with a row still counted cannot."""
    o = api.org("Files")
    first, second = uploaded(o, WRONG, OTHER)
    from tests.report_gates_util import HEADER
    body = HEADER + "".join(",".join(map(str, r)) + "\n" for r in (WRONG, OTHER))

    def send():
        return o.c.post("/activities/upload_csv", headers=o.h, files={
            "file": ("activities.csv", body.encode(), "text/csv")})
    for left in (first, second):
        r = send()
        assert r.status_code == 409 and "already uploaded" in said(r), r.text[:300]
        void(o, left)
    assert send().status_code == 200
    assert total(o, o.run()) == pytest.approx(102000 * ELEC_KG_PER_KWH)      # once
    assert send().status_code == 409                                 # and live again


# --- the run that froze it ------------------------------------------------------------------------

def test_a_filed_run_keeps_every_figure_and_its_stamp_when_a_row_it_froze_is_voided(api):
    """Its evidence pack says what is true now (stale, not ready, and which activity was
    voided) and its content_hash does not move: sections 7 and 10 state staleness, so
    before this a void moved the stamp of the run that had filed the row."""
    o = api.org("Filed")
    o.consolidate()
    p = o.period()
    o.screen(p)
    wrong, _ = uploaded(o, WRONG, OTHER)
    filed = o.run(p)
    before = {k: o.report(k, run_id=filed) for k in ("secr", "esos")}
    lineage = o.ok(o.get(f"/runs/{filed}/lineage"))
    was = pack(o, filed)
    void(o, wrong)
    now = pack(o, filed)
    assert now["pack"]["content_hash"] == was["pack"]["content_hash"]
    assert now["pack"]["pack_version"] == was["pack"]["pack_version"]
    # The body is honest about it.
    assert now["sections"]["7_completeness_controls"]["stale"] is True
    assert now["sections"]["10_readiness_and_standard"]["ready"] is False
    assert [v["activity_id"] for v in now["current_state"]["activities_voided_since"]] == [wrong]
    assert any(f"activity {wrong}, which this run covers" in t
               for t in now["pack"]["changed_since_this_run"]), now["pack"]
    # And the stamp can be re-derived from it as its note says.
    assert _as_noted(now, filed) == now["pack"]["content_hash"]
    # A filed run's lines still find their activity, whole.
    for k, r in before.items():
        assert o.report(k, run_id=filed)["energy_use_kwh" if k == "secr" else
                                         "total_energy_kwh"] == \
            r["energy_use_kwh" if k == "secr" else "total_energy_kwh"], k
    source = {li["source_record"]["activity_id"]: li["source_record"]
              for li in now["sections"]["4_transaction_detail"]["lines"]}
    assert source[wrong]["voided_at"] and source[wrong]["quantity_as_recorded"] == 100000.0
    assert all("voided_at" not in v for k, v in source.items() if k != wrong)
    marked = o.ok(o.get(f"/runs/{filed}/lineage"))
    for li in marked["line_items"]:
        assert bool(li["activity"].pop("voided_at")) is (li["activity"]["id"] == wrong)
    for li in lineage["line_items"]:
        assert li["activity"].pop("voided_at") is None
    assert marked["line_items"] == lineage["line_items"]


def _as_noted(body, run_id):
    """content_hash derived from the body served, reading section 7 and section 10 as the
    pack's hash_note says to for a stale run."""
    import hashlib
    assert "This run is stale: the data under it changed" in body["pack"]["hash_note"]
    s = json.loads(json.dumps(body["sections"]))
    s["7_completeness_controls"]["stale"] = False
    ready = s["10_readiness_and_standard"]
    for c in ready["checks"]:
        if c["check"] == "reproducibility":
            c.update({"pass": True, "detail": "stale=False"})
    ready["ready"] = all(c["pass"] for c in ready["checks"])
    keys = body["pack"]["hashed_sections"]["content_hash"]
    payload = {"v": body["pack"]["pack_version"], "run": run_id,
               "sections": {k: s[k] for k in keys if k in s}}
    if body["evidence_gaps"] is not None:
        payload["evidence_gaps"] = body["evidence_gaps"]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def test_the_whole_correction_leaves_the_filed_stamp_where_it_was(api):
    """Void the wrong row, upload the right one: the second step moved the stamp of the run
    that had filed the first, since any upload after a run did."""
    o = api.org("Moved")
    (wrong,) = uploaded(o, WRONG)
    filed = o.run()
    was = pack(o, filed)["pack"]
    void(o, wrong)
    uploaded(o, RIGHT, name="corrected.csv")
    now = pack(o, filed)
    assert now["pack"]["content_hash"] == was["content_hash"] == _as_noted(now, filed)
    assert now["pack"]["current_state_hash"] != was["current_state_hash"]
    assert now["current_state"]["run_is_stale"] is True


POSITION = dict(asset_class="listed_equity", outstanding_amount=100, data_quality_score=2,
                attribution_denominator=1000, investee_scope1_tco2e=10, currency="EUR",
                investee_scope2_tco2e=5, as_of_date="2025-06-30")


@pytest.mark.parametrize("held", [0, 2])
def test_what_is_screened_or_financed_after_a_run_is_said_and_leaves_its_stamp(api, held):
    """The Scope 3 screen edited after a run, and a financed position recorded after it,
    each added a blocker to section 7 and moved the stamp of the run already filed. Section
    7 is the run's own statement; the header and current_state say what came after."""
    o = api.org("Later")
    period = o.period()
    uploaded(o, RIGHT)
    for n in range(held):
        o.ok(o.post("/finance/positions", investee_name=f"Held {n}", **POSITION))
    o.screen(period)
    filed = o.run(period)
    was = pack(o, filed)
    own = was["sections"]["7_completeness_controls"]["scope3_completeness"]["blockers"]
    assert "scope3_blockers_since" not in was["current_state"]
    assert any("holds financed positions" in b for b in own) is bool(held)     # at run time

    def later(change, *said):
        o.ok(change)
        now = pack(o, filed)
        assert now["pack"]["content_hash"] == was["pack"]["content_hash"]
        assert now["pack"]["current_state_hash"] != was["pack"]["current_state_hash"]
        assert now["sections"]["7_completeness_controls"] == \
            was["sections"]["7_completeness_controls"]
        since = now["current_state"]["scope3_blockers_since"]
        assert now["pack"]["changed_since_this_run"] == since and len(since) == len(said)
        for text, blocker in zip(said, since):
            assert text in blocker
        # The run's own reports go on refusing over them, as they did.
        s = o.ok(o.get("/results/summary", run_id=filed))["scope3_ghgp"]["completeness"]
        assert set(since) <= set(s["blockers"])

    financed = (["positions feeding this run's Cat 15 changed"] if held else
                ["declared NOT APPLICABLE while the org holds", "1 financed position(s) exist"])
    later(o.post("/finance/positions", investee_name="New", **POSITION), *financed)
    later(o.post("/scope3/declarations", {"justification": JUSTIFY}, category=3,
                 reporting_period_id=period, status="not_applicable"),
          "screen has been EDITED since this run", *financed)


def test_freezing_the_period_is_the_one_later_act_the_stamp_states(api):
    """Section 2 says whether the period is frozen, and packs of runs whose period was
    frozen carry that in their stamp, so it stays there and the pack's note says so."""
    o = api.org("Frozen")
    period = o.period()
    uploaded(o, RIGHT)
    filed = o.run(period)
    was = pack(o, filed)
    o.ok(o.post(f"/reporting_periods/{period}/freeze"))
    now = pack(o, filed)
    assert now["pack"]["content_hash"] != was["pack"]["content_hash"]
    assert now["sections"]["2_reporting_period"] == dict(
        was["sections"]["2_reporting_period"], frozen=True)
    assert "but for one act, the freezing of its reporting period" in now["pack"]["hash_note"]
    assert now["pack"]["content_hash"] == pack(o, filed)["pack"]["content_hash"]


# --- erasing one ------------------------------------------------------------------------------------

def test_erasing_a_voided_row_clears_the_reason_and_keeps_that_it_was_voided(api):
    """A void's reason is free text a person typed, so it may name one. Redacted with the
    rest; that the row was voided, when and by whom, stays."""
    o = api.org("Erased")
    (wrong,) = uploaded(o, WRONG)
    o.run()
    void(o, wrong, reason="J. Smith misread the meter")
    out = o.ok(o.c.delete(f"/activities/{wrong}", headers=o.h, params={"mode": "redact"}))
    assert "void_reason" in out["fields_cleared"], out
    assert "note" not in out or "Later runs still count" not in out["note"]
    row = rows_of(o)[wrong]
    assert "Smith" not in json.dumps(row) and row["void_reason"].startswith("[redacted ")
    assert row["voided_at"] and row["voided_actor"] == "org_key"


def test_a_reason_given_after_the_row_was_redacted_can_be_erased_too(api):
    """The row was redacted already, and a second redaction was a no-op: a name typed in
    the void that came between could be erased by no request and no retention sweep."""
    o = api.org("Later")
    (wrong,) = uploaded(o, WRONG)
    o.run()
    first = o.ok(o.c.delete(f"/activities/{wrong}", headers=o.h, params={"mode": "redact"}))
    void(o, wrong, reason="J. Smith misread the meter")
    due = o.ok(o.post("/retention/preview", retention_days=1, as_of="2030-01-01"))
    assert "Smith" not in json.dumps(due)
    assert due["would_redact"] == [wrong], due
    again = o.ok(o.c.delete(f"/activities/{wrong}", headers=o.h, params={"mode": "redact"}))
    assert again["fields_cleared"] == ["void_reason"], again
    row = rows_of(o)[wrong]
    assert "Smith" not in json.dumps(row)
    assert row["redacted_at"] == first["redacted_at"]          # when the first text went
    third = o.ok(o.c.delete(f"/activities/{wrong}", headers=o.h, params={"mode": "redact"}))
    assert third["action"] == "already_redacted", third

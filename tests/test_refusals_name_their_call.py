"""A refusal names the call that clears it, and the filed run's stamp does not notice.

Measured on 5033bb75: of the texts a run's gates give, "recompute", "assert the missing
fact", "fix the activity attribution" and "set activities.ghgp_category" named no call; the
screening gate said to erase a row (DELETE /activities/{id}) and upload it corrected, which
over a row a run froze erases its text only, so the next run counted both; and a computation
that was named was refused with 400 when the run's period was frozen, as a filed run's is.

All but five of those texts are inside the evidence pack's content_hash (sections 7, 9 and
11), so none could simply be reworded. Each case below reads a refusal over HTTP, does what
it says, ids and parameters taken from the text itself, and sees it gone from the new run;
and holds the filed run's pack to the words, and the stamp, it had before. Each runs on
SQLite and on PostgreSQL.
"""
import pytest

from app.models import ActivityRecord, CalculationRun
from tests.refusal_cases_util import (CASES, FACTS, ODD, POSITION, calls, categorise,
                                       compute, edit, holding, legacy, names_only_routes,
                                       of_a_joint_venture, org, pack, refusal, uncategorised)
from tests.report_gates_util import JUSTIFY, seeded  # noqa: F401
from tests.test_activity_void_races import live  # noqa: F401  (fixture, both databases)

HASHED = ("7_completeness_controls", "9_methodology", "11_screening_register")


def filed_texts(body):
    s7, s9, s11 = (body["sections"][k] for k in HASHED)
    return [t for g in (s7["scope3_completeness"] or {}, s9["consolidation"], s11)
            for k in ("blockers", "warnings") for t in g.get(k) or []]


@pytest.mark.parametrize("case", CASES)
def test_the_call_a_refusal_prints_clears_it_and_the_stamp_stays(live, case):  # noqa: F811
    setup, words, filed, act = CASES[case]
    o, run = setup(live)
    text = refusal(o, run, words)
    names_only_routes(text)
    assert "DELETE" not in text and not text.endswith(filed)

    # The pack hashes the words the run was filed in, and states the call beside them.
    was = pack(o, run)
    (said,) = [t for t in filed_texts(was) if words in t]
    assert said.endswith(filed)
    (beside,) = [r for r in was["current_state"]["remedies"] if r["says"] == said]
    assert beside["section"] in HASHED and text.endswith(f". {beside['remedy']}")

    # Once done, a step is not asked for again: the computation is all that is left.
    act(o, text)
    left = refusal(o, run, words)
    assert calls(left) == [("POST", "/calculate/run")], left
    again = compute(o, left)
    assert refusal(o, again, words) is None, refusal(o, again, words)

    # The filed run goes on refusing, and now names the run that does not: unless that one
    # leaves an activity out, as one that accepted a row of -5 kWh does.
    partial = o.ok(o.get("/results/summary", run_id=again))["partial"]
    assert partial is (case == "a blocking finding, accepted")
    assert (f"Run #{again} is a sound, current" in refusal(o, run, words)) is not partial
    now = pack(o, run)
    assert now["pack"]["content_hash"] == was["pack"]["content_hash"]
    assert [t for t in filed_texts(now) if words in t] == [said]


@pytest.mark.parametrize("words, change", [
    ("boundary has been EDITED", lambda o: o.post(
        "/entities", name="New", accounting_category="subsidiary", **FACTS)),
    ("screen has been EDITED", lambda o: o.post(
        "/scope3/declarations", {"justification": JUSTIFY}, category=3,
        reporting_period_id=o.p, status="not_applicable")),
    ("positions feeding this run's Cat 15 changed", lambda o: o.post(
        "/finance/positions", as_of_date="2025-07-30", **POSITION)),
])
def test_what_changed_since_a_run_names_its_call_too(live, words, change):  # noqa: F811
    """These three compare the run with the data now, so they were never in the stamp."""
    o, run = holding("2025-06-30")(live)
    was = pack(o, run)["pack"]["content_hash"]
    earlier = o.run(o.p)                    # computed before the change: refused for it too
    o.ok(change(o))
    text = refusal(o, run, words)
    names_only_routes(text)
    assert f"#{earlier}" not in text, text
    again = compute(o, text)
    assert refusal(o, again, words) is None
    assert f"Run #{again} is a sound, current" in refusal(o, run, words)
    now = pack(o, run)
    assert now["pack"]["content_hash"] == was
    assert not any(words in t for t in filed_texts(now))
    assert any(words in t for t in now["pack"]["changed_since_this_run"])


def test_an_entity_withdrawn_since_is_not_to_be_corrected(live):  # noqa: F811
    """It takes no correction (409) and is in no run from now on: the run is all that is left."""
    o, run = of_a_joint_venture("equity_share")(live)
    words = ("have an UNRESOLVED share", "no financial-statement consolidation status")
    (jv,) = [e["id"] for e in o.ok(o.get("/entities"))["items"]]
    assert all(f"/entities/{jv}/correct" in refusal(o, run, w) for w in words)
    o.ok(o.post("/activities/entity", from_entity_id=jv, to_organisation=True))
    o.ok(o.post(f"/entities/{jv}/withdraw", {"reason": "Never a venture."}))
    said = [refusal(o, run, w) for w in words]
    assert not any("/entities/" in t or "/activities/entity" in t for t in said), said
    again = compute(o, said[0])
    assert [refusal(o, again, w) for w in words] == [None, None]


def test_a_run_older_than_a_gate_names_its_call(live):  # noqa: F811
    o, run = legacy(live)
    inventory = o.report("scope3_inventory", run_id=run)["blockers"]
    for words in ("15-category dimension", "organisational-boundary dimension"):
        (text,) = [b for b in inventory if words in b]
        names_only_routes(text)
    assert pack(o, run)["sections"]["9_methodology"]["consolidation"]["assessable"] is False
    note = o.report("esrs_e1", run_id=run)["e1_6_scope3_screening"]["note"]
    assert "POST /calculate/run with reporting_period_id" in note
    again = compute(o, note)
    assert refusal(o, again, "predates the GHGP") is None
    assert f"pass run_id={again}" in o.report("esrs_e1", run_id=run)[
        "e1_6_scope3_screening"]["note"]


def test_a_run_in_no_period_is_sent_to_one(live):  # noqa: F811
    o = org(live)
    run = o.run()
    text = refusal(o, run, "not scoped to a reporting period")
    names_only_routes(text)
    assert refusal(o, compute(o, text, reporting_period_id=o.p), "not scoped") is None


def test_a_recomputation_that_keeps_the_refusal_is_not_offered(live):  # noqa: F811
    """Sound and current is not enough: computed again before the fact is stated, the second
    run is refused for the same thing, so it is no way out of the first."""
    o, run = uncategorised(live)
    # The inventory's own note on those lines sends its reader to that refusal.
    body = o.report("scope3_inventory", run_id=run)["scope3"]
    assert "blocker in `completeness` names the calls" in body["unassigned"]["note"]
    assert any("carry no GHGP category" in b for b in body["completeness"]["blockers"])
    same = o.run(o.p)
    for r in (run, same):
        assert "is a sound, current" not in refusal(o, r, "carry no GHGP category")
    # Asked of what it does answer, the same run is offered.
    o.ok(o.post("/organisations/profile", sector="manufacturing"))
    third = o.run(o.p)
    assert f"Run #{third} is a sound" in refusal(o, run, "no sector prior")
    assert "is a sound, current" not in refusal(o, run, "carry no GHGP category")


# --- a filed run's period is frozen -------------------------------------------------------

def test_over_a_frozen_period_the_call_named_is_one_the_api_takes(live):  # noqa: F811
    """POST /calculate/run for the run's own period is a 400 once it is frozen, and nothing
    unfreezes one: a period over the same dates takes the new run."""
    o, run = uncategorised(live)
    o.ok(o.post(f"/reporting_periods/{o.p}/freeze"))
    refused = o.post("/calculate/run", reporting_period_id=o.p)
    assert refused.status_code == 400 and "frozen" in refused.text
    text = refusal(o, run, "carry no GHGP category")
    names_only_routes(text)
    assert f"period {o.p}, which is frozen" in text and "reporting_period_id=" not in text
    categorise(o, text)
    fresh = o.period(label="FY25 restated")
    o.screen(fresh, included=(5,))
    again = compute(o, text, reporting_period_id=fresh)
    assert refusal(o, again, "carry no GHGP category") is None
    # Nor does any other text send a reader to compute in the frozen one: stale, base year.
    o.upload([ODD], name="late.csv")
    stale = o.ok(o.get("/results/summary", run_id=run))["coverage"]["warning"]
    from app.services.boundary import base_year_recalculation
    from app.services.sbti_criteria import _base_run_currency
    with live.Session() as db:
        base = db.get(CalculationRun, run)
        for said in (stale, base_year_recalculation(db, base), _base_run_currency(db, base)):
            assert f"period {o.p}, which is frozen" in said, said
            assert f"reporting_period_id={o.p}" not in said, said


# --- the vintage a report needs -----------------------------------------------------------

def test_ifrs_s2_names_the_ar6_run_to_compute_and_then_to_pass(live):  # noqa: F811
    o = org(live)
    run = o.ok(o.post("/calculate/run", reporting_period_id=o.p, gwp_set="AR5"))["run"]["id"]

    def asks(run_id):
        return [b for b in o.report("issb_s2", run_id=run_id)["blockers"]
                if "latest IPCC GWP values" in b]
    (text,) = asks(run)
    names_only_routes(text)
    assert "document the jurisdictional requirement permitting AR5" in text
    again = compute(o, text)
    assert asks(again) == []
    assert f"run of the same period under AR6 — pass run_id={again}" in asks(run)[0]


def test_a_missing_unit_says_how_the_row_is_put_right(live):  # noqa: F811
    o = org(live)
    edit(live, lambda db: db.query(ActivityRecord).filter_by(
        organisation_id=o.id).update({"unit": ""}))
    o.ok(o.post("/activities/screen"))
    (f,) = [f for f in o.ok(o.get("/activities/findings"))["findings"]
            if f["check_code"] == "missing_unit"]
    names_only_routes(f["observed"])
    assert f"POST /activities/{f['activity_id']}/void" in f["observed"]

"""The seven relevance criteria of a Scope 3 declaration are a JSON object, or a 400.

POST /scope3/declarations parsed `criteria_json` and read it with `.get`. Valid JSON that is
not an object was measured doing two things, by status:
- not_material: `"size"`, `3`, `null`, `true` and a list of the seven names were each a 500;
- included (and the other statuses): each was stored, 200, as the criteria of the screen.
`null` is the one exception: it says what leaving the field out says, that none was given.

A row stored before the refusal is read back as holding no criteria, by `frozen.parse_detail`.
One reader was not safe: `{"sector_guidance": {"note": 5}}` on an excluded category that
dominates the organisation's sector reached `5.strip()`, so POST /calculate/run answered
500 having frozen the run, and so did every later report of it.
"""
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import main as main_mod
from app.services.ghgp import SEVEN_CRITERIA
from tests.finite_util import (  # noqa: F401  (fixtures)
    detail, fenv, fenv_both, finite_migrated, period, stored)
from tests.postgres_util import postgres_engine, postgres_templates  # noqa: F401
from tests.report_gates_util import JUSTIFY, api, seeded  # noqa: F401  (fixtures)

STATUSES = ("included", "not_applicable", "not_material", "not_measured")
EVIDENCE = {"justification": JUSTIFY,
            "method_description": "spend-based EEIO over the year's supplier invoices"}
NOT_OBJECTS = [('"size"', "a string"), ("3", "a number"), ("0.5", "a number"),
               ("true", "a boolean"), ("false", "a boolean"), ("[]", "a list"),
               (json.dumps(SEVEN_CRITERIA), "a list")]


def _declare(e, pid, status, criteria):
    params = {"reporting_period_id": pid, "category": 1, "status": status}
    if status == "not_material":
        params.update(screening_estimate_tco2e=5, materiality_threshold_pct=1)
    if criteria is not None:
        params["criteria_json"] = criteria
    return e.c.post("/scope3/declarations", headers=e.hdr, params=params, json=EVIDENCE)


@pytest.mark.parametrize("status", STATUSES)
def test_criteria_that_are_not_an_object_are_refused_naming_what_was_sent(fenv_both, status):
    pid = period(fenv_both)
    for sent, kind in NOT_OBJECTS:
        r = _declare(fenv_both, pid, status, sent)
        assert r.status_code == 400, (sent, r.status_code, r.text)
        assert detail(r).startswith(
            f"criteria_json must be a JSON object, and {kind} was sent: {sent[:80]}"), r.text
    assert stored(fenv_both, "select count(*) from scope3_category_declarations") == [(0,)]


@pytest.mark.parametrize("sent", [None, "", "null"])
def test_no_criteria_is_none_given_and_only_an_immaterial_screen_needs_them(fenv, sent):
    pid = period(fenv)
    for status in ("included", "not_applicable", "not_measured"):
        r = _declare(fenv, pid, status, sent)
        assert r.status_code == 200, (status, r.text)
        assert stored(fenv, "select status, criteria from scope3_category_declarations"
                      ) == [(status, None)]
    r = _declare(fenv, pid, "not_material", sent)
    assert (r.status_code, detail(r)) == (
        400, "NOT MATERIAL must be screened against all seven relevance criteria; "
             f"missing/null: {list(SEVEN_CRITERIA)}")


def test_criteria_nested_too_deeply_to_read_are_refused(fenv):
    r = _declare(fenv, period(fenv), "included", "[" * 5000)
    assert (r.status_code, detail(r)) == (
        400, "criteria_json must be valid JSON: it is nested too deeply to read")


@pytest.mark.parametrize("criteria", [
    '"size"', "3", "true", "[1, 2]", json.dumps(SEVEN_CRITERIA), '{"sector_guidance": 7}',
    '{"sector_guidance": {"note": 5}}', '{"sector_guidance": {"note": ["a", "b"]}}'])
def test_a_row_stored_before_the_refusal_is_read_as_no_evidence(api, criteria):
    """Written past the route, as the route used to write it. Category 15 dominates in
    financial services, so its exclusion must carry a sector note; none of these is one."""
    o = api.org("Stored")
    o.c = TestClient(main_mod.app, raise_server_exceptions=False)    # a 500 is a status
    o.consolidate()
    with api.Session() as db:
        db.execute(text("update organisations set sector = 'financial_services'"))
        db.commit()
    pid = o.period()
    o.upload([("2025-02-15", "electricity", "", "b", 1000, "kWh", "GB")])
    o.screen(pid, not_material=())
    with api.Session() as db:
        db.execute(text("update scope3_category_declarations set criteria = :c"),
                   {"c": criteria})
        db.commit()
    run = o.run(pid)
    blockers = o.report("scope3_inventory", run_id=run)["blockers"]
    assert [b for b in blockers if b.startswith("category 15 ") and "sector_guidance" in b]
    for path in ("/results/summary", "/reports/esrs_e1", "/assurance/evidence_pack",
                 "/scope3/declarations", "/organisations/export"):
        o.ok(o.get(path, run_id=run))

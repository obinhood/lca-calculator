"""The Reports page sends no narrative in a URL: measured by running the page's own code.

tests/test_report_narrative_bodies.py holds the API to one rule, and holds the SPA's
`narrative` flags in frameworks.ts to the keys the API refuses in a URL. Nothing ran the
code that USES those flags. With every input put back in the query string, or the report
sent as a GET, the whole suite still passed, and only a harness outside the repository
saw the page return to putting the assurance provider in the URL, where the API refuses
it after the access log has kept it.

So this runs the page's own request code under node, compiled by the project's own
TypeScript (tests/spa_report_requests.mjs): `reportRequests` in frameworks.ts decides
where each input goes, and `api.report`, `api.compliance` and `api.exportReport` send
it. What they send is judged against the API's own map of narrative keys, and then sent
to the real app, whose answers are the second judge.
"""
import json
import os
import pathlib
import shutil
import subprocess
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod
from app.models import ActivityRecord, EmissionFactor, Organisation
from app.services.calc import compute_co2e
from app.services.report_narrative import REPORT_NARRATIVE_BODIES, narrative_keys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DRIVER = ROOT / "tests" / "spa_report_requests.mjs"
TYPESCRIPT = ROOT / "frontend" / "node_modules" / "typescript" / "package.json"
BASE = "http://testserver"
PROVIDER = "Jane Roe, Acme Assurance LLP"
JUSTIFICATION = "Per J. Roe's memo: the pre-retrofit boiler's metered use, degree-day adjusted."
PROJECT = "Roe farm boiler retrofit"


def _record(plan):
    """What the page's code sends for each case in `plan` (see the driver's header)."""
    node = shutil.which("node")
    if not (node and TYPESCRIPT.exists()):
        why = "needs node, and the SPA's toolchain installed (npm ci in frontend/)"
        if os.environ.get("CI"):
            # CI installs both (.github/workflows/ci.yml). A pin that skips there is none.
            pytest.fail(f"{why}: a skipped pin is no pin")
        pytest.skip(why)
    done = subprocess.run([node, str(DRIVER), json.dumps(plan)], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout)


def _sole_request(key, call):
    assert call["error"] is None, f"{key} {call['action']}: {call['error']}"
    assert len(call["requests"]) == 1, f"{key} {call['action']}: {call['requests']}"
    return call["requests"][0]


def test_no_report_puts_its_narrative_in_a_url():
    """Every report in the registry with every input filled. An input the API refuses in
    a URL travels in the JSON body of a POST and nowhere else; every other input travels
    in the query string as before; a report with no narrative input keeps its GETs."""
    cases = _record({"baseUrl": BASE, "apiKey": "k", "runId": 7, "assessmentId": "A-1",
                     "cases": "*"})
    assert len(cases) > 30, "the driver found too few reports to judge"
    seen = set()
    for case in cases:
        key, vals, params = case["key"], case["vals"], set(case["params"])
        narrative = set(narrative_keys(key))
        assert narrative <= params, f"{key}: the form cannot send {narrative - params}"
        seen |= {(key, n) for n in narrative}
        assert case["calls"], key
        for call in case["calls"]:
            req = _sole_request(key, call)
            where = f"{key} {call['action']}: {req['method']} {unquote(req['url'])}"
            query = dict(parse_qsl(urlsplit(req["url"]).query, keep_blank_values=True))
            assert not narrative & set(query), where
            assert not any(vals[n] in unquote(req["url"]) for n in narrative), where
            for p in params - narrative:
                assert query.get(p) == vals[p], f"{where}: {p} is not in the query"
            if narrative:
                assert req["method"] == "POST", where
                assert req["headers"].get("content-type") == "application/json", where
                assert json.loads(req["body"]) == {n: vals[n] for n in narrative}, where
            else:
                assert (req["method"], req["body"]) == ("GET", None), where
    assert seen == {(k, n) for k in REPORT_NARRATIVE_BODIES for n in narrative_keys(k)}


@pytest.fixture
def env():
    """The real app over one in-memory database, with a baseline and a project run."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    org = Organisation(name="Alpha", api_key_hash=main_mod._hash_key("ka"))
    db.add(org); db.commit(); db.refresh(org)
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh", gwp_set="AR6",
                       value=0.2)
    db.add(f); db.commit(); db.refresh(f)
    a = ActivityRecord(organisation_id=org.id, date="2025-03-01", category="electricity",
                       subcategory="", description="", quantity=1000.0, unit="kWh",
                       geo="GB", factor_id=f.id, mapping_status="approved")
    db.add(a); db.commit()
    base = compute_co2e(db, org.id)
    a.quantity = 400.0
    db.commit()
    proj = compute_co2e(db, org.id)
    try:
        yield TestClient(main_mod.app), base.id, proj.id
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def test_the_pages_own_requests_are_answered_and_carry_the_narrative(env):
    """The requests the page would send, sent to the real app as recorded: each answers
    200, and the narrative typed into the form is in the report and in the CSV. SECR,
    which takes none, is the control that keeps its GETs."""
    client, base, proj = env
    narrative = {
        "sb253": {"assurance_level": "limited", "assurance_provider": PROVIDER},
        "iso_14064_2": {"baseline_run_id": str(base), "project_run_id": str(proj),
                        "leakage_tco2e": "0", "baseline_justification": JUSTIFICATION,
                        "project_name": PROJECT},
        "secr": {},
    }
    cases = _record({"baseUrl": BASE, "apiKey": "ka", "runId": proj, "cases": [
        {"key": k, "vals": v} for k, v in narrative.items()]})
    assert [c["key"] for c in cases] == list(narrative)
    for case in cases:
        typed = [v for k, v in narrative[case["key"]].items()
                 if k in narrative_keys(case["key"])]
        assert len(typed) == len(narrative_keys(case["key"])), "a narrative input untyped"
        actions = [c["action"] for c in case["calls"]]
        assert actions == ["report", "compliance", "export.csv", "export.pdf"], actions
        for call in case["calls"]:
            req = _sole_request(case["key"], call)
            url = urlsplit(req["url"])
            r = client.request(req["method"], f"{url.path}?{url.query}",
                               headers=req["headers"], content=req["body"])
            assert r.status_code == 200, (case["key"], call["action"], r.text[:300])
            assert req["method"] == ("POST" if typed else "GET")
            if call["action"] in ("report", "export.csv"):
                missing = [t for t in typed if t not in r.text]
                assert not missing, f"{case['key']} {call['action']} dropped {missing}"

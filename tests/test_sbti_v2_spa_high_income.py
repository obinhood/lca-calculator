"""The Reports page sends high_income_country only when a person has answered it.

frameworks.ts gave the input a default of 'false', so every SBTi V2 report the page
generated declared "the group is not in a high-income country" on the user's behalf.
The API refuses to categorise a company when that flag is unstated and decisive, and
documents that passing False is a declaration; the page's default turned an unanswered
question into that declaration, and a company meeting two of the three high-income size
tests came back Category B.

Measured by running the page's own request code (tests/spa_report_requests.mjs, via
`_record`), then sending what it sends to the real app.
"""
from urllib.parse import parse_qsl, urlsplit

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
from tests.test_spa_report_requests import BASE, _record, _sole_request

# EUR 100m turnover >= 50m and 300 FTE >= 250: two of the three A.1 high-income size
# tests, and neither reaches the general Category A thresholds (450m, 1,000 FTE). So the
# country alone decides A or B.
SIZE = {"turnover_eur": "100000000", "fte": "300"}


@pytest.fixture
def env():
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
    org = Organisation(name="HighIncome", api_key_hash=main_mod._hash_key("kh"))
    db.add(org); db.commit(); db.refresh(org)
    f = EmissionFactor(source="T", version="1", geography="GB", year=2024,
                       category="electricity", subcategory="", unit="kWh", gwp_set="AR6",
                       value=0.2)
    db.add(f); db.commit(); db.refresh(f)
    db.add(ActivityRecord(organisation_id=org.id, date="2025-03-01", category="electricity",
                          subcategory="", description="", quantity=1000.0, unit="kWh",
                          geo="GB", factor_id=f.id))
    db.commit()
    run = compute_co2e(db, org.id)
    try:
        yield TestClient(main_mod.app), run.id
    finally:
        main_mod.app.dependency_overrides.clear()
        db.close()


def _send(env, vals):
    """What the page sends for the SBTi V2 report with `vals` typed in, and the answer."""
    client, run = env
    [case] = _record({"baseUrl": BASE, "apiKey": "kh", "runId": run,
                      "cases": [{"key": "sbti_v2", "vals": vals}]})
    [call] = case["calls"]
    req = _sole_request("sbti_v2", call)
    url = urlsplit(req["url"])
    r = client.request(req["method"], f"{url.path}?{url.query}", headers=req["headers"],
                       content=req["body"])
    assert r.status_code == 200, r.text[:300]
    return dict(parse_qsl(url.query)), r.json()["company_category"]


def test_an_unanswered_high_income_question_is_not_sent_as_no(env):
    query, cat = _send(env, SIZE)
    assert "high_income_country" not in query, (
        f"the page declared the country for the user: {query}")
    assert cat["determinable"] is False and cat["category"] is None, cat
    assert "high-income country was not supplied" in cat["reason"]


@pytest.mark.parametrize("answer,category", [("false", "B"), ("true", "A")])
def test_an_answered_high_income_question_is_sent(env, answer, category):
    """Control: the user's own answer still reaches the API and decides the category."""
    query, cat = _send(env, {**SIZE, "high_income_country": answer})
    assert query["high_income_country"] == answer
    assert cat["determinable"] is True and cat["category"] == category, cat

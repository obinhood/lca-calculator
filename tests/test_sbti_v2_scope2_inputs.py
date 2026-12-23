"""POST /sbti_v2/scope2_conformance certifies nothing over an input nobody gave.

The route defaulted `coverage_pct` to 100.0, so a caller who never said how much of
Scope 2 the targets cover was told they cover all of it, and C12.2's 100% test passed
over an absent figure. C12.4 (a Category A company whose electricity use is projected
to grow by more than 20% a year must use an absolute reduction target) was skipped
unless BOTH the category and the growth were given, so leaving either one out read as
"C12.4 does not apply". NaN and out-of-range values went straight through: NaN < 100
is False, so a NaN coverage passed the 100% test too.

An unknown input that can change the verdict makes the verdict undeterminable. A
definite failure stands whatever else is unknown, and an unknown that cannot change
the verdict (C12.4 when an absolute reduction target is already held) is not asked.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
import app.models  # noqa: F401  (registers tables on Base.metadata)
from app import main as main_mod

ROUTE = "/sbti_v2/scope2_conformance"


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    main_mod.app.dependency_overrides[main_mod.get_db] = override
    c = TestClient(main_mod.app)
    key = c.post("/organisations", params={"name": "Scope2Inputs"}).json()["api_key"]
    try:
        yield c, {"X-API-Key": key}
    finally:
        main_mod.app.dependency_overrides.clear()


def _post(client, **params):
    c, hdr = client
    return c.post(ROUTE, headers=hdr, params={"target_types": "LCE_ALIGNMENT", **params})


def test_unstated_coverage_is_not_full_coverage(client):
    """The route's own default was the fail-open: no coverage_pct meant 100%."""
    r = _post(client, company_category="B")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["conformant"] is None, f"conformance certified over an unstated coverage: {j}"
    assert j["determinable"] is False
    assert j["missing_inputs"] == ["coverage_pct"]
    assert "C12.2" in j["reason"]
    # Control: the same request with coverage stated is answered both ways.
    full = _post(client, company_category="B", coverage_pct=100).json()
    assert full["determinable"] is True and full["conformant"] is True, full
    part = _post(client, company_category="B", coverage_pct=99.9).json()
    assert part["determinable"] is True and part["conformant"] is False, part


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "150", "100.0001", "-1"])
def test_coverage_outside_zero_to_one_hundred_is_refused(client, bad):
    """NaN < 100 is False, so NaN passed the 100% test; 150% was 'more than covered'."""
    r = _post(client, company_category="B", coverage_pct=bad)
    assert r.status_code == 400, (bad, r.status_code, r.text[:200])
    assert "coverage_pct" in r.json()["detail"]


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "-1.5"])
def test_non_finite_or_impossible_growth_is_refused(client, bad):
    """Growth is a fraction a year (0.35 = 35%); below -1.0 is less than no electricity."""
    r = _post(client, company_category="A", coverage_pct=100,
              projected_electricity_growth=bad)
    assert r.status_code == 400, (bad, r.status_code, r.text[:200])
    assert "projected_electricity_growth" in r.json()["detail"]


def test_high_growth_with_an_unstated_category_cannot_pass_c12_4(client):
    """35% > 20%: C12.4 binds if the company is Category A, and nobody said it is not."""
    j = _post(client, coverage_pct=100, projected_electricity_growth=0.35).json()
    assert j["conformant"] is None, j
    assert j["determinable"] is False
    assert j["missing_inputs"] == ["company_category"]
    assert "C12.4" in j["reason"]
    assert j["absolute_reduction_forced_by_growth"] is None
    # Controls: each value the missing input could take is answered.
    a = _post(client, coverage_pct=100, projected_electricity_growth=0.35,
              company_category="A").json()
    assert a["determinable"] is True and a["conformant"] is False, a
    assert a["absolute_reduction_forced_by_growth"] is True
    assert any("C12.4" in p for p in a["problems"])
    b = _post(client, coverage_pct=100, projected_electricity_growth=0.35,
              company_category="B").json()
    assert b["determinable"] is True and b["conformant"] is True, b
    assert b["absolute_reduction_forced_by_growth"] is False


def test_category_a_with_unstated_growth_cannot_pass_c12_4(client):
    j = _post(client, coverage_pct=100, company_category="A").json()
    assert j["conformant"] is None, j
    assert j["determinable"] is False
    assert j["missing_inputs"] == ["projected_electricity_growth"]
    assert j["absolute_reduction_forced_by_growth"] is None
    # Growth at or below 20% settles it: C12.4 does not bind.
    low = _post(client, coverage_pct=100, company_category="A",
                projected_electricity_growth=0.20).json()
    assert low["determinable"] is True and low["conformant"] is True, low
    assert low["absolute_reduction_forced_by_growth"] is False


def test_neither_category_nor_growth_leaves_c12_4_open(client):
    """Nothing rules out a Category A company growing faster than 20%."""
    j = _post(client, coverage_pct=100).json()
    assert j["conformant"] is None, j
    assert j["determinable"] is False
    assert j["missing_inputs"] == ["company_category", "projected_electricity_growth"]


def test_growth_at_or_below_the_threshold_settles_c12_4_without_a_category(client):
    """The category is not decisive when growth cannot trigger C12.4 for anyone."""
    j = _post(client, coverage_pct=100, projected_electricity_growth=0.10).json()
    assert j.get("determinable") is True and j["conformant"] is True, j
    assert j["missing_inputs"] == []


def test_an_absolute_target_makes_c12_4_inputs_irrelevant(client):
    """C12.4 only demands ABSOLUTE_EMISSIONS_REDUCTION; holding one already satisfies it,
    so refusing for want of the category or growth would withhold a settled answer."""
    c, hdr = client
    j = c.post(ROUTE, headers=hdr, params={"target_types": "ABSOLUTE_EMISSIONS_REDUCTION",
                                           "coverage_pct": 100}).json()
    assert j.get("determinable") is True and j["conformant"] is True, j
    assert j["missing_inputs"] == []


def test_a_definite_failure_stands_whatever_else_is_unknown(client):
    """90% coverage fails C12.2 for every value of the inputs not given."""
    j = _post(client, coverage_pct=90).json()
    assert j.get("determinable") is True, j
    assert j["conformant"] is False
    assert any("100%" in p for p in j["problems"])
    # The open inputs are still named, so fixing coverage does not reveal a second gap.
    assert j["missing_inputs"] == ["company_category", "projected_electricity_growth"]

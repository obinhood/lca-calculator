"""A received PACT footprint's own data-quality ratings and primary share reach the line.

The supplier's dqi ratings (1 best, 5 worst) bound the line's pedigree, an absent one
scores 5, and the primary-data share counts a footprint at its primaryDataShare. Each test
drives the real app over a migrated SQLite file, with the fixtures and the journey of
tests/test_pact_footprint_as_specified.py.
"""
import pytest

from app.models import EmissionFactor
from tests.test_pact_footprint_as_specified import (  # noqa: F401  (fixtures)
    _bind, _doc, _factor, _org, _org_id, _priced, _run, _sigma, _upload, env, migrated)


# --- pact-numbers-06: declared data quality ----------------------------------------------------

@pytest.mark.parametrize("dqi,share,indicators,overall,sigma,primary", [
    # best ratings: reliability 1 (supplier_specific), completeness 2 (no gas breakdown),
    # temporal 1 (2025 against 2024), geography 1 (DE = DE), technology 1 (bound exactly).
    ({"technologicalDQR": "1", "geographicalDQR": "1", "temporalDQR": "1"}, "100",
     {"reliability": 1, "completeness": 2, "temporal": 1, "geographical": 1,
      "technological": 1}, 1.2, _sigma(1.00, 1.02, 1.00, 1.00, 1.00, 1.05), 100.0),
    # worst ratings bound technology, geography and time at 5: (1+2+5+5+5)/5 = 3.6.
    ({"technologicalDQR": "5", "geographicalDQR": "5", "temporalDQR": "5"}, "0",
     {"reliability": 1, "completeness": 2, "temporal": 5, "geographical": 5,
      "technological": 5}, 3.6, _sigma(1.00, 1.02, 1.50, 1.10, 2.00, 1.05), 0.0),
    # no dqi: scored as the worst, as the import warning promises.
    (None, "0",
     {"reliability": 1, "completeness": 2, "temporal": 5, "geographical": 5,
      "technological": 5}, 3.6, _sigma(1.00, 1.02, 1.50, 1.10, 2.00, 1.05), 0.0),
    # fractional ratings round UP to a whole pedigree score: 2.0 -> 2, 1.5 -> 2, 2.5 -> 3.
    ({"technologicalDQR": "2.0", "geographicalDQR": "1.5", "temporalDQR": "2.5"}, "62.5",
     {"reliability": 1, "completeness": 2, "temporal": 3, "geographical": 2,
      "technological": 2}, 2.0, _sigma(1.00, 1.02, 1.10, 1.01, 1.05, 1.05), 62.5),
], ids=["best", "worst", "absent", "fractional"])
def test_the_declared_dqi_bounds_the_line_pedigree(env, dqi, share, indicators, overall,
                                                   sigma, primary):
    hdr = _org(env)
    doc = _doc({"primaryDataShare": share, **({"dqi": dqi} if dqi else {})},
               drop=() if dqi else ("dqi",))
    _, run, (_, detail) = _priced(env, hdr, doc)
    dq = detail["data_quality"]
    assert dq["indicators"] == indicators, dq
    assert dq["overall"] == overall and dq["sigma_log"] == sigma, dq
    assert run["method_split"]["primary_data_share_pct"] == pytest.approx(primary)


def test_the_primary_data_share_counts_a_footprint_at_its_declared_share(env):
    """Two 100 kg purchases at 2.0 kg/kg: one on the footprint (primaryDataShare 62.5), one
    on an industry average. Primary data: 0.625 x 200 = 125 of 400 kg = 31.25%."""
    hdr = _org(env)
    on_pact, on_average = _upload(env, hdr, *[
        ("2025-06-15", "polymer", "", f"purchased polymer {i}", 100, "kg", "DE")
        for i in (1, 2)])
    m = _factor(env, hdr, _doc({"primaryDataShare": "62.5"}))
    assert _bind(env, hdr, m["factor_id"], on_pact).status_code == 200
    with env.Session() as s:
        average = EmissionFactor(source="INDUSTRY", version="1", geography="DE", year=2024,
                                 category="polymer", subcategory="", unit="kg",
                                 gwp_set="AR6", value=2.0, method_type="average_data",
                                 organisation_id=_org_id(env, hdr))
        s.add(average)
        s.commit()
        average_id = average.id
    assert env.client.post(f"/mappings/{on_average}/override", headers=hdr,
                           params={"factor_id": average_id}).status_code == 200
    assert env.client.post("/activities/ghgp-categories", headers=hdr,
                           params={"category": "polymer", "ghgp_category": 1}
                           ).status_code == 200
    run = _run(env, hdr)
    assert run["total_co2e"] == pytest.approx(400.0)
    assert run["method_split"]["primary_data_share_pct"] == pytest.approx(31.25)
    assert run["scope3_ghgp"]["categories"]["1"]["primary_data_pct"] == pytest.approx(31.25)
    shown = [f for f in run["derivations"]["figures"] if f["figure"] == "Primary-data share"]
    assert [t["value"] for t in shown[0]["terms"]] == [pytest.approx(125.0),
                                                       pytest.approx(400.0)], shown

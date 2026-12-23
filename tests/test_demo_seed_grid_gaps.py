"""How an hour that the sample's grid rates may not price is disclosed.

The sample's rates (source DEMO, GB, 15 June 2025) price only the sample's own load
(services/demo_sample.py). Another organisation's load in those hours is unpriced, and
when only the sample's rate is stored for the hour, its gap says that. But an hour can
also hold a rate that is not the sample's and has no residual: it is unpriced because
that rate has no residual, and its gap said 'only the sample data's rate' all the same.
"""
import os

from tests.test_demo_seed import _org, migrated_db, shared  # noqa: F401  (fixtures)
from tests.test_demo_seed_own_data import _DAY, _june_15, _own_load, _report

_SAMPLE_ONLY = "GB (only the sample data's rate, which prices only the sample's own load)"


def test_an_hour_with_a_rate_but_no_residual_says_so_beside_the_samples_rate(
        shared, monkeypatch):
    client, _path = shared
    assert client.post("/demo/seed", headers=_org(client, "Alpha")[1]).status_code == 200
    _bravo_id, bravo = _org(client, "Bravo")
    assert _own_load(client, bravo).status_code == 200
    period = _june_15(client, bravo)
    # The control: only the sample's rate is stored for Bravo's hours, and the gap says so.
    em = _report(client, bravo, period)["emissions"]
    assert (em["residual_gaps"], em["unpriced_kwh"]) == ([_SAMPLE_ONLY], 240.0)

    # An operator's rate for each of those hours, an average with no residual.
    monkeypatch.setitem(os.environ, "ADMIN_API_KEY", "operator-test-key")
    for hour in _DAY:
        made = client.post("/reference/hourly_grid_intensity", headers={
            "X-Admin-Key": "operator-test-key"}, params={
            "grid_region": "GB", "hour_start": hour, "kg_co2e_per_kwh_average": 0.2,
            "source": "OPERATOR", "version": "1"})
        assert made.status_code == 200, made.text
    em = _report(client, bravo, period)["emissions"]
    assert (em["residual_gaps"], em["unpriced_kwh"]) == (["GB (no residual rate)"], 240.0)
    assert em["hourly_market_based_kg_co2e"] is None
